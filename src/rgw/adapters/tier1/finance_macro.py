"""Tier 1 ($0) Financial Regulators, Global Macro, Spot Crypto & Read-Only Market Data adapters.

Adapters (4):
  - macro.global        (World Bank v2, IMF DataMapper, ECB SDMX, BIS SDMX, OECD SDMX, Frankfurter FX — $0 no-key)
  - finance.regulators  (FDIC BankFind, CFPB Complaints, CFTC COT, FINRA OTC, Bloomberg OpenFIGI — $0 no-key)
  - crypto.coingecko    (CoinGecko spot prices, 24h metrics & coin search — $0 no-key / optional COINGECKO_API_KEY)
  - market.quotes       (Read-only quotes, OHLCV history, fundamentals & options via Schwab Market Data OAuth,
                         Finnhub, or Financial Modeling Prep — $0 with user credentials)
"""
from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import pathlib
import re
import secrets as pysecrets
import stat
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text

_UA = {"User-Agent": "rgw-research/0.1 (read-only research adapter)", "Accept": "application/json"}
_COUNTRY_RE = re.compile(r"^[A-Za-z0-9;]{2,20}$")
_IND_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_SDMX_KEY_RE = re.compile(r"^[A-Za-z0-9._+/,@-]{1,140}$")
_SYM_RE = re.compile(r"^[A-Za-z0-9.$^/-]{1,16}$")
_CURR_RE = re.compile(r"^[A-Za-z]{3}$")
_CERT_RE = re.compile(r"^[0-9]{1,8}$")
_STATE_RE = re.compile(r"^[A-Za-z]{2}$")

_WB_PRESETS: dict[str, tuple[str, str]] = {
    "gdp": ("NY.GDP.MKTP.CD", "GDP (current US$)"),
    "gdp_growth": ("NY.GDP.MKTP.KD.ZG", "GDP growth (annual %)"),
    "gdp_per_capita": ("NY.GDP.PCAP.CD", "GDP per capita (current US$)"),
    "inflation": ("FP.CPI.TOTL.ZG", "Inflation, consumer prices (annual %)"),
    "unemployment": ("SL.UEM.TOTL.ZS", "Unemployment, total (% of labor force)"),
    "population": ("SP.POP.TOTL", "Population, total"),
    "debt_gdp": ("GC.DOD.TOTL.GD.ZS", "Central government debt (% of GDP)"),
    "exports_gdp": ("NE.EXP.GNFS.ZS", "Exports of goods and services (% of GDP)"),
}

_IMF_PRESETS: dict[str, tuple[str, str]] = {
    "gdp_growth": ("NGDP_RPCH", "Real GDP growth (annual % change)"),
    "inflation": ("PCPIPCH", "Inflation rate, average consumer prices (%)"),
    "unemployment": ("LUR", "Unemployment rate (%)"),
    "debt_gdp": ("GGXWDG_NGDP", "General government gross debt (% of GDP)"),
    "current_account": ("BCA_NGDPD", "Current account balance (% of GDP)"),
}

_ECB_PRESETS: dict[str, tuple[str, str]] = {
    "usd_eur": ("EXR/D.USD.EUR.SP00.A", "ECB Daily USD/EUR Reference Exchange Rate"),
    "gbp_eur": ("EXR/D.GBP.EUR.SP00.A", "ECB Daily GBP/EUR Reference Exchange Rate"),
    "jpy_eur": ("EXR/D.JPY.EUR.SP00.A", "ECB Daily JPY/EUR Reference Exchange Rate"),
    "deposit_rate": ("FM/D.U2.EUR.4F.KR.DFR.LEV", "ECB Deposit Facility Rate (%)"),
    "mro_rate": ("FM/D.U2.EUR.4F.KR.MRR_FR.LEV", "ECB Main Refinancing Operations Rate (%)"),
}

_BIS_PRESETS: dict[str, tuple[str, str]] = {
    "policy_rate_us": ("WS_CBPOL/1.0/D.US", "BIS Central Bank Policy Rate (US)"),
    "policy_rate_eu": ("WS_CBPOL/1.0/D.XM", "BIS Central Bank Policy Rate (Euro Area)"),
    "policy_rate_uk": ("WS_CBPOL/1.0/D.GB", "BIS Central Bank Policy Rate (UK)"),
    "policy_rate_jp": ("WS_CBPOL/1.0/D.JP", "BIS Central Bank Policy Rate (Japan)"),
}

_OECD_PRESETS: dict[str, tuple[str, str]] = {
    "cli_us": ("OECD.SDD.STES,DSD_STES@DF_CLI/USA.M.LI...AA...H", "OECD Composite Leading Indicator (US)"),
    "cli_oecd": ("OECD.SDD.STES,DSD_STES@DF_CLI/OECD.M.LI...AA...H", "OECD Composite Leading Indicator (OECD Total)"),
    "cli_eu": ("OECD.SDD.STES,DSD_STES@DF_CLI/EA19.M.LI...AA...H", "OECD Composite Leading Indicator (Euro Area)"),
}

# Exact-match GET-only market data allowlist for Schwab: zero trader/account/order routes.
_SCHWAB_READONLY_ROUTES: frozenset[str] = frozenset({
    "/marketdata/v1/quotes",
    "/marketdata/v1/pricehistory",
    "/marketdata/v1/instruments",
    "/marketdata/v1/chains",
})
_SCHWAB_TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
_SCHWAB_ACCESS_MARGIN = timedelta(minutes=5)
_SCHWAB_REFRESH_LIFETIME = timedelta(days=7)


def _clean(val: Any) -> str:
    return " ".join(sanitize_text(str(val or ""))[0].split())


def _redact_secret(text: str, *secrets: str | None) -> str:
    out = re.sub(r"([?&](?:token|apikey|api_key|key)=)[^&\s\"'<>]+", r"\1***", text, flags=re.I)
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***").replace(urllib.parse.quote(sec, safe=""), "***")
    return out


class _HttpxQuerySecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact_secret(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _redact_secret(str(a)) if isinstance(a, (str, httpx.URL)) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (_redact_secret(str(v)) if isinstance(v, (str, httpx.URL)) else v)
                    for k, v in record.args.items()
                }
        return True


def _install_httpx_log_redactor() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _HttpxQuerySecretFilter) for f in logger.filters):
        logger.addFilter(_HttpxQuerySecretFilter())


_install_httpx_log_redactor()


def _param_err(source: str, msg: str, t0: float) -> Envelope:
    return Envelope(
        ok=False,
        source=source,
        stage="param_error",
        latency_ms=int((time.monotonic() - t0) * 1000),
        error=msg,
    ).finalize()


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _parse_sdmx_json(
    raw: dict[str, Any],
    limit: int,
    *,
    start_year: int | None = None,
    end_year: int | None = None,
) -> list[dict[str, Any]]:
    """Extract (period, value) observations from SDMX-JSON v1 (ECB) or v2 (BIS/OECD)."""
    inner = raw.get("data")
    data_root: dict[str, Any] = inner if isinstance(inner, dict) else raw
    datasets = data_root.get("dataSets") or []
    structure = data_root.get("structure")
    if not isinstance(structure, dict):
        structs = data_root.get("structures") or []
        structure = structs[0] if structs and isinstance(structs[0], dict) else {}
    obs_dims = (structure.get("dimensions") or {}).get("observation") or []
    time_vals: list[str] = []
    if obs_dims and isinstance(obs_dims[0], dict):
        for v in obs_dims[0].get("values") or []:
            if isinstance(v, dict):
                time_vals.append(str(v.get("id") or v.get("name") or ""))
    if not datasets or not isinstance(datasets[0], dict):
        return []
    series_map = datasets[0].get("series") or {}
    out: list[dict[str, Any]] = []
    for s_key, s_body in list(series_map.items())[:3]:
        if not isinstance(s_body, dict):
            continue
        obs_map = s_body.get("observations") or {}
        indexed = []
        for idx_s, vals in obs_map.items():
            try:
                idx = int(idx_s)
            except ValueError:
                continue
            val = vals[0] if isinstance(vals, list) and vals else vals
            period = _clean(time_vals[idx] if idx < len(time_vals) else str(idx))
            if start_year is not None or end_year is not None:
                m_yr = re.match(r"^(\d{4})", period)
                if not m_yr:
                    continue
                yr = int(m_yr.group(1))
                if start_year is not None and yr < start_year:
                    continue
                if end_year is not None and yr > end_year:
                    continue
            indexed.append((idx, period, val))
        indexed.sort(key=lambda x: x[0], reverse=True)
        for _, period, val in indexed[:limit]:
            out.append({"series_key": str(s_key), "period": period, "value": val})
    return out[:limit]


def macro_global(
    provider: str = "worldbank",
    indicator: str = "gdp",
    country: str = "USA",
    start_year: int | None = None,
    end_year: int | None = None,
    base: str = "USD",
    symbols: str = "",
    limit: int = 12,
) -> Envelope:
    """Global macroeconomic & FX primary data: World Bank, IMF, ECB, BIS, OECD, Frankfurter FX ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "macro.global"
    if not isinstance(provider, str) or not provider.strip():
        return _param_err(src, "provider must be one of: worldbank, imf, ecb, bis, oecd, fx", t0)
    if not isinstance(indicator, str):
        return _param_err(src, "indicator must be a string", t0)
    if not isinstance(country, str):
        return _param_err(src, "country must be a string", t0)
    if not isinstance(base, str) or not isinstance(symbols, str):
        return _param_err(src, "base and symbols must be strings", t0)
    if not _is_strict_int(limit) or limit < 1:
        return _param_err(src, f"limit={limit!r} must be a positive integer", t0)
    if start_year is not None and (not _is_strict_int(start_year) or start_year < 1900 or start_year > 2100):
        return _param_err(src, f"Invalid start_year={start_year!r}", t0)
    if end_year is not None and (not _is_strict_int(end_year) or end_year < 1900 or end_year > 2100):
        return _param_err(src, f"Invalid end_year={end_year!r}", t0)
    if start_year is not None and end_year is not None and start_year > end_year:
        return _param_err(src, f"start_year ({start_year}) cannot be greater than end_year ({end_year})", t0)

    prov = provider.strip().lower()
    clamped = min(50, limit)
    ind_raw = indicator.strip()
    ctry = country.strip().upper() or "USA"

    try:
        if prov == "fx":
            base_c = base.strip().upper() or "USD"
            if not _CURR_RE.match(base_c):
                return _param_err(src, f"Invalid 3-letter currency code base={base!r}", t0)
            sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
            for s in sym_list:
                if not _CURR_RE.match(s):
                    return _param_err(src, f"Invalid 3-letter currency symbol {s!r}", t0)
            if start_year is not None:
                end_str = f"{end_year}-12-31" if end_year else ""
                path = f"{start_year}-01-01..{end_str}"
            else:
                path = "latest"
            params: dict[str, Any] = {"base": base_c}
            if sym_list:
                params["symbols"] = ",".join(sym_list)
            url = f"https://api.frankfurter.dev/v1/{path}"
            r = httpx.get(url, params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            items: list[dict[str, Any]] = []
            md_lines = [f"# Official ECB FX Rates (Frankfurter): base={base_c}", ""]
            if isinstance(raw.get("rates"), dict) and "date" in raw:
                dt = str(raw.get("date") or "")
                md_lines.append(f"Date: {dt}")
                for cur, rate in list(raw["rates"].items())[:clamped]:
                    items.append({"date": dt, "currency": cur, "rate": rate})
                    md_lines.append(f"- 1 {base_c} = {rate} {cur}")
            elif isinstance(raw.get("rates"), dict):
                dates = sorted(raw["rates"].keys(), reverse=True)[:clamped]
                for dt in dates:
                    row = raw["rates"][dt]
                    items.append({"date": dt, "rates": row})
                    pairs = ", ".join(f"{k}:{v}" for k, v in list(row.items())[:6])
                    md_lines.append(f"- {dt}: {pairs}")
            cit_url = str(r.url)
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="frankfurter_fx",
                citations=[Citation(url=cit_url, title=f"Frankfurter ECB FX ({base_c})", fetched_at=now)],
                data={"provider": "fx", "base": base_c, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if prov == "worldbank":
            if not _COUNTRY_RE.match(ctry):
                return _param_err(src, f"Invalid World Bank country code: {country!r} (e.g. USA, GBR, DEU, WLD)", t0)
            preset = _WB_PRESETS.get(ind_raw.lower())
            ind_id = preset[0] if preset else ind_raw
            ind_label = preset[1] if preset else ind_raw
            if not _IND_RE.match(ind_id):
                return _param_err(src, f"Invalid World Bank indicator: {indicator!r}", t0)
            params = {"format": "json", "per_page": clamped}
            if start_year is not None and end_year is not None:
                params["date"] = f"{start_year}:{end_year}"
            elif start_year is not None:
                params["date"] = f"{start_year}:2030"
            url = f"https://api.worldbank.org/v2/country/{ctry}/indicator/{ind_id}"
            r = httpx.get(url, params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            if not isinstance(raw, list) or len(raw) < 2 or not isinstance(raw[1], list):
                return Envelope(ok=False, source=src, stage="worldbank_error", error="World Bank returned no series data").finalize()
            rows = [x for x in raw[1] if isinstance(x, dict) and x.get("value") is not None][:clamped]
            items = []
            md_lines = [f"# World Bank: {ind_label} ({ind_id}) — {ctry}", ""]
            for row in rows:
                rec = {
                    "country": _clean((row.get("country") or {}).get("value") or ctry),
                    "iso3": _clean(row.get("countryiso3code") or ctry),
                    "indicator": ind_id,
                    "indicator_name": _clean((row.get("indicator") or {}).get("value") or ind_label),
                    "year": _clean(row.get("date")),
                    "value": row.get("value"),
                }
                items.append(rec)
                md_lines.append(f"- {rec['year']} ({rec['iso3']}): {rec['value']}")
            cit_url = f"https://data.worldbank.org/indicator/{ind_id}?locations={ctry.split(';')[0]}"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="worldbank_v2",
                citations=[Citation(url=cit_url, title=f"World Bank {ind_id} ({ctry})", fetched_at=now)],
                data={"provider": "worldbank", "indicator": ind_id, "country": ctry, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if prov == "imf":
            if not _COUNTRY_RE.match(ctry):
                return _param_err(src, f"Invalid IMF country code: {country!r} (e.g. USA, CHN, DEU)", t0)
            preset = _IMF_PRESETS.get(ind_raw.lower())
            ind_id = preset[0] if preset else ind_raw.upper()
            ind_label = preset[1] if preset else ind_id
            if not _IND_RE.match(ind_id):
                return _param_err(src, f"Invalid IMF DataMapper indicator: {indicator!r}", t0)
            url = f"https://www.imf.org/external/datamapper/api/v1/{ind_id}/{ctry}"
            r = httpx.get(url, headers={"User-Agent": "curl/8.7.1", "Accept": "application/json"}, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            series = ((raw.get("values") or {}).get(ind_id) or {}).get(ctry) or {}
            years = sorted(
                (
                    (y, v) for y, v in series.items()
                    if y.isdigit()
                    and (start_year is None or int(y) >= start_year)
                    and (end_year is None or int(y) <= end_year)
                ),
                key=lambda x: int(x[0]),
                reverse=True,
            )[:clamped]
            items = [{"country": ctry, "indicator": ind_id, "year": y, "value": v} for y, v in years]
            md_lines = [f"# IMF DataMapper: {ind_label} ({ind_id}) — {ctry}", ""]
            for it in items:
                md_lines.append(f"- {it['year']}: {it['value']}")
            cit_url = f"https://www.imf.org/external/datamapper/{ind_id}@WEO/{ctry}"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="imf_datamapper",
                citations=[Citation(url=cit_url, title=f"IMF WEO {ind_id} ({ctry})", fetched_at=now)],
                data={"provider": "imf", "indicator": ind_id, "country": ctry, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if prov in ("ecb", "bis", "oecd"):
            presets = {"ecb": _ECB_PRESETS, "bis": _BIS_PRESETS, "oecd": _OECD_PRESETS}[prov]
            default_key = {"ecb": "usd_eur", "bis": "policy_rate_us", "oecd": "cli_us"}[prov]
            lookup = ind_raw.lower() if ind_raw else default_key
            preset = presets.get(lookup)
            series_path = preset[0] if preset else ind_raw
            label = preset[1] if preset else series_path
            if (
                not series_path
                or series_path.startswith("/")
                or "../" in series_path
                or "/.." in series_path
                or not _SDMX_KEY_RE.match(series_path)
            ):
                return _param_err(src, f"Invalid {prov.upper()} series/preset: {indicator!r}", t0)
            params: dict[str, Any]
            if prov == "ecb":
                url = f"https://data-api.ecb.europa.eu/service/data/{series_path}"
                params = {"format": "jsondata"}
                cit_url = f"https://data.ecb.europa.eu/data/datasets/{series_path.split('/')[0]}"
            elif prov == "bis":
                url = f"https://stats.bis.org/api/v2/data/dataflow/BIS/{series_path}"
                params = {"format": "sdmx-json"}
                cit_url = "https://data.bis.org/"
            else:
                url = f"https://sdmx.oecd.org/public/rest/data/{series_path}"
                params = {"format": "jsondata"}
                cit_url = "https://data-explorer.oecd.org/"
            if start_year is not None:
                params["startPeriod"] = str(start_year)
            if end_year is not None:
                params["endPeriod"] = str(end_year)
            if start_year is None and end_year is None:
                params["lastNObservations"] = clamped
            r = httpx.get(url, params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            items = _parse_sdmx_json(raw, clamped, start_year=start_year, end_year=end_year)
            md_lines = [f"# {prov.upper()} SDMX: {label}", ""]
            for it in items:
                md_lines.append(f"- {it['period']}: {it['value']}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage=f"{prov}_sdmx",
                citations=[Citation(url=cit_url, title=f"{prov.upper()} {label}", fetched_at=now)],
                data={"provider": prov, "series": series_path, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        return _param_err(src, f"Unsupported provider {provider!r}; expected worldbank, imf, ecb, bis, oecd, or fx", t0)
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()


def finance_regulators(
    dataset: str = "fdic_institutions",
    query: str = "",
    cert: str = "",
    symbol: str = "",
    state: str = "",
    limit: int = 10,
) -> Envelope:
    """U.S. financial & market regulator data: FDIC, CFPB, CFTC COT, FINRA OTC, OpenFIGI ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "finance.regulators"
    if not isinstance(dataset, str) or not dataset.strip():
        return _param_err(src, "dataset must be one of: fdic_institutions, fdic_financials, cfpb_complaints, cftc_cot, finra_otc, openfigi", t0)
    if not all(isinstance(v, str) for v in (query, cert, symbol, state)):
        return _param_err(src, "query, cert, symbol, and state must be strings", t0)
    if not _is_strict_int(limit) or limit < 1:
        return _param_err(src, f"limit={limit!r} must be a positive integer", t0)

    ds = dataset.strip().lower()
    q_clean = query.strip()
    cert_clean = cert.strip()
    sym_clean = symbol.strip().upper()
    st_clean = state.strip().upper()
    clamped = min(30, limit)
    if st_clean and not _STATE_RE.match(st_clean):
        return _param_err(src, f"Invalid 2-letter US state code: {state!r}", t0)
    if cert_clean and not _CERT_RE.match(cert_clean):
        return _param_err(src, f"Invalid FDIC CERT number: {cert!r}", t0)
    if sym_clean and not _SYM_RE.match(sym_clean):
        return _param_err(src, f"Invalid ticker/symbol: {symbol!r}", t0)

    try:
        if ds == "fdic_institutions":
            params: dict[str, Any] = {
                "fields": "NAME,CERT,ASSET,DEP,STALP,CITY,ACTIVE,WEBADDR,REPDTE",
                "sort_by": "ASSET",
                "sort_order": "DESC",
                "limit": clamped,
            }
            filters = []
            if st_clean:
                filters.append(f"STALP:{st_clean}")
            if cert_clean:
                filters.append(f"CERT:{cert_clean}")
            if filters:
                params["filters"] = " AND ".join(filters)
            if q_clean:
                safe_q = q_clean.replace('"', "")
                params["search"] = f'NAME:"{safe_q}"'
            r = httpx.get("https://api.fdic.gov/banks/institutions", params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            items, citations, md_lines = [], [], [f"# FDIC BankFind Institutions{f': {q_clean}' if q_clean else ''}", ""]
            for entry in (raw.get("data") or [])[:clamped]:
                row = entry.get("data") if isinstance(entry, dict) else {}
                if not isinstance(row, dict) or not row:
                    continue
                name = _clean(row.get("NAME"))
                cnum = row.get("CERT")
                asset_k = row.get("ASSET")
                dep_k = row.get("DEP")
                loc = f"{_clean(row.get('CITY'))}, {_clean(row.get('STALP'))}".strip(", ")
                rec = {
                    "name": name,
                    "cert": cnum,
                    "city": _clean(row.get("CITY")),
                    "state": _clean(row.get("STALP")),
                    "active": bool(row.get("ACTIVE")),
                    "assets_thousands_usd": asset_k,
                    "deposits_thousands_usd": dep_k,
                    "website": _clean(row.get("WEBADDR")),
                    "report_date": _clean(row.get("REPDTE")),
                }
                items.append(rec)
                url = f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cnum}" if cnum else "https://banks.data.fdic.gov/"
                citations.append(Citation(url=url, title=f"FDIC CERT {cnum}: {name}", fetched_at=now))
                md_lines.append(f"- {name} (CERT {cnum}, {loc}, assets=${asset_k}k, deposits=${dep_k}k) — {url}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="fdic_institutions",
                citations=citations,
                data={"dataset": ds, "total": (raw.get("meta") or {}).get("total"), "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "fdic_financials":
            if not cert_clean:
                return _param_err(src, "fdic_financials requires `cert` (FDIC certificate number, e.g. cert='628' for JPMorgan Chase)", t0)
            params = {
                "filters": f"CERT:{cert_clean}",
                "fields": "CERT,NAME,REPDTE,ASSET,DEP,EQ,NETINC,ROA,ROE,LNLSNET",
                "sort_by": "REPDTE",
                "sort_order": "DESC",
                "limit": clamped,
            }
            r = httpx.get("https://api.fdic.gov/banks/financials", params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            items, md_lines = [], [f"# FDIC Call Report Financials: CERT {cert_clean}", ""]
            for entry in (raw.get("data") or [])[:clamped]:
                row = entry.get("data") if isinstance(entry, dict) else {}
                if not isinstance(row, dict) or not row:
                    continue
                rec = {
                    "cert": row.get("CERT"),
                    "name": _clean(row.get("NAME")),
                    "report_date": _clean(row.get("REPDTE")),
                    "assets_thousands_usd": row.get("ASSET"),
                    "deposits_thousands_usd": row.get("DEP"),
                    "equity_thousands_usd": row.get("EQ"),
                    "net_income_thousands_usd": row.get("NETINC"),
                    "roa_pct": row.get("ROA"),
                    "roe_pct": row.get("ROE"),
                }
                items.append(rec)
                md_lines.append(
                    f"- {rec['report_date']}: assets=${rec['assets_thousands_usd']}k, dep=${rec['deposits_thousands_usd']}k, "
                    f"net_inc=${rec['net_income_thousands_usd']}k, ROA={rec['roa_pct']}%, ROE={rec['roe_pct']}%"
                )
            url = f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert_clean}"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="fdic_financials",
                citations=[Citation(url=url, title=f"FDIC Financials CERT {cert_clean}", fetched_at=now)],
                data={"dataset": ds, "cert": cert_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "cfpb_complaints":
            params = {"size": clamped, "sort": "created_date_desc"}
            if q_clean:
                params["search_term"] = q_clean
            if st_clean:
                params["state"] = st_clean
            r = httpx.get(
                "https://www.consumerfinance.gov/data-research/consumer-complaints/search/api/v1/",
                params=params,
                headers=_UA,
                timeout=15.0,
            )
            r.raise_for_status()
            raw = r.json()
            hits = (raw.get("hits") or {}).get("hits") or []
            total_obj = (raw.get("hits") or {}).get("total")
            total = total_obj.get("value") if isinstance(total_obj, dict) else total_obj
            items, citations, md_lines = [], [], [f"# CFPB Consumer Complaints{f': {q_clean}' if q_clean else ''}", f"Total matching complaints: {total}", ""]
            for h in hits[:clamped]:
                s = h.get("_source") if isinstance(h, dict) else {}
                if not isinstance(s, dict):
                    continue
                cid = _clean(s.get("complaint_id"))
                comp = _clean(s.get("company"))
                prod = _clean(s.get("product"))
                issue = _clean(s.get("issue"))
                dt = _clean(s.get("date_received"))[:10]
                resp_str = _clean(s.get("company_response"))
                url = f"https://www.consumerfinance.gov/data-research/consumer-complaints/search/detail/{cid}" if cid else "https://www.consumerfinance.gov/data-research/consumer-complaints/"
                rec = {
                    "complaint_id": cid,
                    "date_received": dt,
                    "company": comp,
                    "product": prod,
                    "issue": issue,
                    "state": _clean(s.get("state")),
                    "company_response": resp_str,
                    "timely": _clean(s.get("timely")),
                    "url": url,
                }
                items.append(rec)
                citations.append(Citation(url=url, title=f"CFPB #{cid}: {comp} — {issue}", fetched_at=now))
                md_lines.append(f"- [{dt}] {comp} | {prod} — {issue} ({resp_str}) | {url}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="cfpb_complaints",
                citations=citations,
                data={"dataset": ds, "query": q_clean, "total": total, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "cftc_cot":
            params = {"$limit": clamped, "$order": "report_date_as_yyyy_mm_dd DESC"}
            if q_clean:
                safe_q = q_clean.replace("'", "''").upper()
                params["$where"] = f"upper(market_and_exchange_names) like '%{safe_q}%'"
            r = httpx.get("https://publicreporting.cftc.gov/resource/6dca-aqww.json", params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list):
                rows = []
            items, md_lines = [], [f"# CFTC Commitments of Traders (Legacy Futures){f': {q_clean}' if q_clean else ''}", ""]
            for row in rows[:clamped]:
                if not isinstance(row, dict):
                    continue
                rec = {
                    "report_date": _clean(row.get("report_date_as_yyyy_mm_dd"))[:10],
                    "market": _clean(row.get("market_and_exchange_names")),
                    "open_interest": row.get("open_interest_all"),
                    "noncomm_long": row.get("noncomm_positions_long_all"),
                    "noncomm_short": row.get("noncomm_positions_short_all"),
                    "comm_long": row.get("comm_positions_long_all"),
                    "comm_short": row.get("comm_positions_short_all"),
                }
                items.append(rec)
                md_lines.append(
                    f"- [{rec['report_date']}] {rec['market']}: OI={rec['open_interest']}, "
                    f"NonComm L/S={rec['noncomm_long']}/{rec['noncomm_short']}, Comm L/S={rec['comm_long']}/{rec['comm_short']}"
                )
            url = "https://publicreporting.cftc.gov/stories/s/Commitments-of-Traders/r4w3-av2u/"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="cftc_cot",
                citations=[Citation(url=url, title="CFTC Commitments of Traders", fetched_at=now)],
                data={"dataset": ds, "query": q_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "finra_otc":
            body: dict[str, Any] = {"limit": clamped}
            if sym_clean:
                body["compareFilters"] = [
                    {"fieldName": "issueSymbolIdentifier", "fieldValue": sym_clean, "compareType": "EQUAL"}
                ]
            r = httpx.post(
                "https://api.finra.org/data/group/otcMarket/name/weeklySummary",
                json=body,
                headers={**_UA, "Content-Type": "application/json"},
                timeout=15.0,
            )
            r.raise_for_status()
            rows = r.json() if r.text.strip() else []
            if not isinstance(rows, list):
                rows = []
            items, md_lines = [], [f"# FINRA OTC Weekly Summary{f': {sym_clean}' if sym_clean else ''}", ""]
            for row in rows[:clamped]:
                if not isinstance(row, dict):
                    continue
                rec = {
                    "symbol": _clean(row.get("issueSymbolIdentifier")),
                    "issue_name": _clean(row.get("issueName")),
                    "week_start": _clean(row.get("summaryStartDate")),
                    "tier": _clean(row.get("tierDescription")),
                    "shares": row.get("totalWeeklyShareQuantity"),
                    "trades": row.get("totalWeeklyTradeCount"),
                    "market_participant": _clean(row.get("marketParticipantName") or row.get("MPID")),
                }
                items.append(rec)
                md_lines.append(
                    f"- [{rec['week_start']}] {rec['symbol']} ({rec['tier']}): {rec['shares']} shares / {rec['trades']} trades"
                    + (f" ({rec['market_participant']})" if rec["market_participant"] else "")
                )
            url = "https://otctransparency.finra.org/otctransparency/"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="finra_otc",
                citations=[Citation(url=url, title=f"FINRA OTC Transparency {sym_clean or 'Summary'}", fetched_at=now)],
                data={"dataset": ds, "symbol": sym_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "openfigi":
            target = sym_clean or q_clean.upper()
            if not target:
                return _param_err(src, "openfigi requires `symbol` or `query` (e.g. symbol='AAPL' or ISIN)", t0)
            id_type = "ID_ISIN" if len(target) == 12 and target[:2].isalpha() and target[2:].isalnum() else "TICKER"
            payload = [{"idType": id_type, "idValue": target}] if id_type == "ID_ISIN" else [{"idType": "TICKER", "idValue": target, "exchCode": "US"}]
            headers = {**_UA, "Content-Type": "application/json"}
            figi_key = load_env_key("OPENFIGI_API_KEY")
            if figi_key:
                headers["X-OPENFIGI-APIKEY"] = figi_key
            r = httpx.post("https://api.openfigi.com/v3/mapping", json=payload, headers=headers, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            matches = (raw[0].get("data") if isinstance(raw, list) and raw and isinstance(raw[0], dict) else []) or []
            items, md_lines = [], [f"# OpenFIGI Symbology Mapping: {target} ({id_type})", ""]
            for m in matches[:clamped]:
                if not isinstance(m, dict):
                    continue
                rec = {
                    "figi": _clean(m.get("figi")),
                    "composite_figi": _clean(m.get("compositeFIGI")),
                    "ticker": _clean(m.get("ticker")),
                    "name": _clean(m.get("name")),
                    "exch_code": _clean(m.get("exchCode")),
                    "security_type": _clean(m.get("securityType")),
                    "market_sector": _clean(m.get("marketSector")),
                }
                items.append(rec)
                md_lines.append(
                    f"- {rec['ticker']} | {rec['name']} | FIGI={rec['figi']} | {rec['security_type']} ({rec['exch_code']}, {rec['market_sector']})"
                )
            url = "https://www.openfigi.com/"
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="openfigi_v3",
                citations=[Citation(url=url, title=f"OpenFIGI Mapping: {target}", fetched_at=now)],
                data={"dataset": ds, "query": target, "id_type": id_type, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        return _param_err(
            src,
            f"Unsupported dataset {dataset!r}; expected fdic_institutions, fdic_financials, cfpb_complaints, cftc_cot, finra_otc, or openfigi",
            t0,
        )
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()


def crypto_coingecko(
    query: str = "bitcoin,ethereum",
    mode: str = "markets",
    vs_currency: str = "usd",
    limit: int = 10,
) -> Envelope:
    """CoinGecko spot crypto prices, 24h metrics, market cap, and coin search ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "crypto.coingecko"
    if not isinstance(query, str) or not isinstance(mode, str) or not isinstance(vs_currency, str):
        return _param_err(src, "query, mode, and vs_currency must be strings", t0)
    if not _is_strict_int(limit) or limit < 1:
        return _param_err(src, f"limit={limit!r} must be a positive integer", t0)
    m = mode.strip().lower()
    if m not in ("markets", "search"):
        return _param_err(src, f"Unsupported mode {mode!r}; expected 'markets' or 'search'", t0)
    vs = vs_currency.strip().lower() or "usd"
    if not _CURR_RE.match(vs):
        return _param_err(src, f"Invalid vs_currency {vs_currency!r}", t0)
    clamped = min(25, limit)
    api_key = load_env_key("COINGECKO_API_KEY")
    headers = dict(_UA)
    if api_key:
        headers["x-cg-demo-api-key"] = api_key

    try:
        if m == "search":
            q_clean = query.strip()
            if not q_clean:
                return _param_err(src, "search mode requires a non-empty query", t0)
            r = httpx.get("https://api.coingecko.com/api/v3/search", params={"query": q_clean}, headers=headers, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            items, citations, md_lines = [], [], [f"# CoinGecko Coin Search: {q_clean}", ""]
            for c in (raw.get("coins") or [])[:clamped]:
                cid = _clean(c.get("id"))
                name = _clean(c.get("name"))
                sym = _clean(c.get("symbol")).upper()
                rank = c.get("market_cap_rank")
                url = f"https://www.coingecko.com/en/coins/{urllib.parse.quote(cid, safe='')}"
                rec = {"id": cid, "symbol": sym, "name": name, "market_cap_rank": rank, "url": url}
                items.append(rec)
                citations.append(Citation(url=url, title=f"{name} ({sym})", fetched_at=now))
                md_lines.append(f"- {name} ({sym}, id={cid}, rank=#{rank}) — {url}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="coingecko_search",
                citations=citations,
                data={"mode": m, "query": q_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        params: dict[str, Any] = {"vs_currency": vs, "order": "market_cap_desc", "per_page": clamped, "page": 1}
        ids_clean = ",".join(x.strip().lower() for x in query.split(",") if x.strip())
        if ids_clean and ids_clean != "top":
            params["ids"] = ids_clean
        r = httpx.get("https://api.coingecko.com/api/v3/coins/markets", params=params, headers=headers, timeout=15.0)
        r.raise_for_status()
        rows = r.json()
        if not isinstance(rows, list):
            rows = []
        items, citations, md_lines = [], [], [f"# CoinGecko Spot Markets ({vs.upper()})", ""]
        for row in rows[:clamped]:
            cid = _clean(row.get("id"))
            sym = _clean(row.get("symbol")).upper()
            name = _clean(row.get("name"))
            price = row.get("current_price")
            chg24 = row.get("price_change_percentage_24h")
            mcap = row.get("market_cap")
            vol = row.get("total_volume")
            url = f"https://www.coingecko.com/en/coins/{urllib.parse.quote(cid, safe='')}"
            rec = {
                "id": cid,
                "symbol": sym,
                "name": name,
                "price": price,
                "change_24h_pct": chg24,
                "market_cap": mcap,
                "volume_24h": vol,
                "vs_currency": vs,
                "url": url,
            }
            items.append(rec)
            citations.append(Citation(url=url, title=f"{name} ({sym}): {price} {vs.upper()}", fetched_at=now))
            chg_s = f"{chg24:+.2f}%" if isinstance(chg24, (int, float)) else "n/a"
            md_lines.append(f"- {name} ({sym}): {price} {vs.upper()} ({chg_s} 24h, mcap={mcap}, vol={vol}) — {url}")
        return Envelope(
            ok=True,
            source=src,
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="coingecko_markets",
            citations=citations,
            data={"mode": m, "vs_currency": vs, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source=src,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact_secret(_clean(exc), api_key),
        ).finalize()


# --- Read-only Schwab OAuth Market Data token handling (lock-compatible with letf.schwab_auth) ---

def _read_private_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Credential file not found: {path.name}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f"Credential file {path.name} must be owner-only (chmod 600)")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Credential file must contain a JSON object")
    return data


def _write_private_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{pysecrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _parse_iso_utc(raw: Any) -> datetime:
    dt = datetime.fromisoformat(str(raw))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _schwab_access_token(token_file: pathlib.Path, app_file: pathlib.Path | None) -> str:
    """Return a valid Schwab Bearer access token, refreshing under an exclusive lock if app_file is present."""
    now = datetime.now(timezone.utc)
    rec = _read_private_json(token_file)
    exp = _parse_iso_utc(rec["expires_at"])
    if exp - _SCHWAB_ACCESS_MARGIN > now and rec.get("access_token"):
        return str(rec["access_token"])
    if app_file is None or not app_file.is_file():
        raise RuntimeError("Schwab access token expired and SCHWAB_APP_FILE is not configured for refresh")

    lock_path = token_file.with_name(f".{token_file.name}.lock")
    with open(lock_path, "a", encoding="utf-8") as lock_fp:
        fcntl.flock(lock_fp, fcntl.LOCK_EX)
        rec = _read_private_json(token_file)
        now = datetime.now(timezone.utc)
        exp = _parse_iso_utc(rec["expires_at"])
        if exp - _SCHWAB_ACCESS_MARGIN > now and rec.get("access_token"):
            return str(rec["access_token"])
        rexp_raw = rec.get("refresh_expires_at")
        if rexp_raw and _parse_iso_utc(rexp_raw) <= now:
            raise RuntimeError("Schwab 7-day refresh window ended; re-authorize interactively")
        app = _read_private_json(app_file)
        app_key = str(app.get("app_key") or "").strip()
        app_secret = str(app.get("app_secret") or "").strip()
        refresh_tok = str(rec.get("refresh_token") or "").strip()
        if not app_key or not app_secret or not refresh_tok:
            raise RuntimeError("Schwab app/token files missing required refresh fields")
        basic = "Basic " + base64.b64encode(f"{app_key}:{app_secret}".encode()).decode()
        r = httpx.post(
            _SCHWAB_TOKEN_URL,
            headers={"Authorization": basic, "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "refresh_token", "refresh_token": refresh_tok},
            timeout=15.0,
            follow_redirects=False,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Schwab token refresh failed (HTTP {r.status_code})")
        body = r.json()
        if not body.get("access_token") or not isinstance(body.get("expires_in"), (int, float)):
            raise RuntimeError("Schwab token refresh response missing required fields")
        new_rec = {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or refresh_tok,
            "token_type": body.get("token_type", "Bearer"),
            "scope": body.get("scope", rec.get("scope")),
            "expires_at": (now + timedelta(seconds=float(body["expires_in"]))).isoformat(),
            "refresh_expires_at": rec.get("refresh_expires_at") or (now + _SCHWAB_REFRESH_LIFETIME).isoformat(),
            "issued_at": rec.get("issued_at", now.isoformat()),
            "refresh_count": int(rec.get("refresh_count", 0)) + 1,
            "last_refreshed_at": now.isoformat(),
        }
        _write_private_json(token_file, new_rec)
        return str(new_rec["access_token"])


def _schwab_get(path: str, params: dict[str, Any], token_file: pathlib.Path, app_file: pathlib.Path | None) -> Any:
    if path not in _SCHWAB_READONLY_ROUTES:
        raise ValueError(f"Refused non-allowlisted Schwab route: {path!r}")
    tok = _schwab_access_token(token_file, app_file)
    r = httpx.get(
        f"https://api.schwabapi.com{path}",
        params=params,
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
        timeout=15.0,
        follow_redirects=False,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Schwab Market Data HTTP {r.status_code}")
    return r.json()


def market_quotes(
    symbols: str,
    mode: str = "quote",
    provider: str = "auto",
    period_type: str = "month",
    period: int = 1,
    frequency_type: str = "daily",
    frequency: int = 1,
    limit: int = 20,
) -> Envelope:
    """Read-only stock/ETF quotes, OHLCV history, fundamentals & options via Schwab Market Data, Finnhub, or FMP."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "market.quotes"
    if not isinstance(symbols, str) or not symbols.strip():
        return _param_err(src, "symbols must be a non-empty ticker or comma-separated tickers (e.g. 'SPY,QQQ,TECL')", t0)
    if not isinstance(mode, str) or not isinstance(provider, str):
        return _param_err(src, "mode and provider must be strings", t0)
    if not _is_strict_int(limit) or limit < 1:
        return _param_err(src, f"limit={limit!r} must be a positive integer", t0)
    if not _is_strict_int(period) or period < 1 or not _is_strict_int(frequency) or frequency < 1:
        return _param_err(src, "period and frequency must be positive integers", t0)

    m = mode.strip().lower()
    if m not in ("quote", "history", "fundamentals", "options"):
        return _param_err(src, f"Unsupported mode {mode!r}; expected quote, history, fundamentals, or options", t0)
    prov = provider.strip().lower()
    if prov not in ("auto", "schwab", "finnhub", "fmp"):
        return _param_err(src, f"Unsupported provider {provider!r}; expected auto, schwab, finnhub, or fmp", t0)

    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list or any(not _SYM_RE.match(s) for s in sym_list):
        return _param_err(src, f"Invalid ticker symbol list: {symbols!r}", t0)
    if m != "quote" and len(sym_list) > 1:
        return _param_err(src, f"mode={m!r} accepts a single symbol; got {len(sym_list)} ({', '.join(sym_list[:5])})", t0)
    if len(sym_list) > 20:
        return _param_err(src, f"Too many symbols ({len(sym_list)}); maximum is 20 per call", t0)
    clamped = min(200, limit)

    schwab_tok_env = load_env_key("SCHWAB_TOKEN_FILE")
    schwab_app_env = load_env_key("SCHWAB_APP_FILE")
    finnhub_key = load_env_key("FINNHUB_API_KEY")
    fmp_key = load_env_key("FMP_API_KEY")

    schwab_tok_path = pathlib.Path(schwab_tok_env).expanduser() if schwab_tok_env else None
    schwab_app_path = pathlib.Path(schwab_app_env).expanduser() if schwab_app_env else (
        schwab_tok_path.with_name("schwab-app.json") if schwab_tok_path else None
    )
    has_schwab = bool(schwab_tok_path and schwab_tok_path.is_file())

    if prov == "auto":
        if has_schwab:
            prov = "schwab"
        elif finnhub_key:
            prov = "finnhub"
        elif fmp_key:
            prov = "fmp"
        else:
            return Envelope(
                ok=False,
                source=src,
                stage="not_configured",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error=(
                    "No market-data provider configured. Set SCHWAB_TOKEN_FILE (+ optional SCHWAB_APP_FILE) "
                    "for read-only Schwab Market Data, or set FINNHUB_API_KEY / FMP_API_KEY in env or RGW_ENV_FILE."
                ),
            ).finalize()

    try:
        if prov == "schwab":
            if not schwab_tok_path or not schwab_tok_path.is_file():
                return Envelope(
                    ok=False,
                    source=src,
                    stage="not_configured",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error="SCHWAB_TOKEN_FILE is not configured or missing",
                ).finalize()
            if m == "quote":
                raw = _schwab_get(
                    "/marketdata/v1/quotes",
                    {"symbols": ",".join(sym_list), "fields": "quote,fundamental", "indicative": "false"},
                    schwab_tok_path,
                    schwab_app_path,
                )
                items, md_lines = [], [f"# Schwab Market Quotes ({', '.join(sym_list)})", ""]
                for sym in sym_list:
                    entry = raw.get(sym) if isinstance(raw, dict) else None
                    if not isinstance(entry, dict):
                        continue
                    q = entry.get("quote") or {}
                    fnd = entry.get("fundamental") or {}
                    rec = {
                        "symbol": sym,
                        "last": q.get("lastPrice") or q.get("mark"),
                        "bid": q.get("bidPrice"),
                        "ask": q.get("askPrice"),
                        "net_change": q.get("netChange"),
                        "net_pct_change": q.get("netPercentChange"),
                        "volume": q.get("totalVolume"),
                        "high_52w": q.get("52WeekHigh"),
                        "low_52w": q.get("52WeekLow"),
                        "pe_ratio": fnd.get("peRatio"),
                        "div_yield": fnd.get("divYield"),
                    }
                    items.append(rec)
                    md_lines.append(
                        f"- {sym}: last={rec['last']} (bid={rec['bid']} / ask={rec['ask']}, chg={rec['net_pct_change']}%, vol={rec['volume']})"
                    )
                return Envelope(
                    ok=True,
                    source=src,
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="schwab_quotes",
                    citations=[Citation(url="https://developer.schwab.com/", title=f"Schwab Market Data Quotes: {', '.join(sym_list)}", fetched_at=now)],
                    data={"provider": "schwab", "mode": m, "count": len(items), "items": items},
                    markdown="\n".join(md_lines),
                ).finalize()

            primary = sym_list[0]
            if m == "history":
                raw = _schwab_get(
                    "/marketdata/v1/pricehistory",
                    {
                        "symbol": primary,
                        "periodType": period_type,
                        "period": period,
                        "frequencyType": frequency_type,
                        "frequency": frequency,
                    },
                    schwab_tok_path,
                    schwab_app_path,
                )
                candles = (raw.get("candles") if isinstance(raw, dict) else []) or []
                tail = candles[-clamped:]
                items, md_lines = [], [f"# Schwab Price History: {primary} ({period} {period_type}, {frequency} {frequency_type})", ""]
                for c in tail:
                    ts = c.get("datetime")
                    dt_s = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d") if isinstance(ts, (int, float)) else ""
                    rec = {
                        "date": dt_s,
                        "open": c.get("open"),
                        "high": c.get("high"),
                        "low": c.get("low"),
                        "close": c.get("close"),
                        "volume": c.get("volume"),
                    }
                    items.append(rec)
                    md_lines.append(f"- {dt_s}: O={rec['open']} H={rec['high']} L={rec['low']} C={rec['close']} V={rec['volume']}")
                return Envelope(
                    ok=True,
                    source=src,
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="schwab_pricehistory",
                    citations=[Citation(url="https://developer.schwab.com/", title=f"Schwab Price History: {primary}", fetched_at=now)],
                    data={"provider": "schwab", "mode": m, "symbol": primary, "count": len(items), "items": items},
                    markdown="\n".join(md_lines),
                ).finalize()

            if m == "fundamentals":
                raw = _schwab_get(
                    "/marketdata/v1/instruments",
                    {"symbol": primary, "projection": "fundamental"},
                    schwab_tok_path,
                    schwab_app_path,
                )
                insts = (raw.get("instruments") if isinstance(raw, dict) else []) or []
                items, md_lines = [], [f"# Schwab Fundamentals: {primary}", ""]
                for inst in insts[:5]:
                    fnd = inst.get("fundamental") or {}
                    rec = {
                        "symbol": _clean(inst.get("symbol") or primary),
                        "description": _clean(inst.get("description")),
                        "asset_type": _clean(inst.get("assetType")),
                        "exchange": _clean(inst.get("exchange")),
                        "market_cap": fnd.get("marketCap"),
                        "pe_ratio": fnd.get("peRatio"),
                        "eps": fnd.get("eps"),
                        "div_yield": fnd.get("divYield"),
                        "beta": fnd.get("beta"),
                        "high_52w": fnd.get("high52"),
                        "low_52w": fnd.get("low52"),
                    }
                    items.append(rec)
                    md_lines.append(
                        f"- {rec['symbol']} ({rec['description']}): mcap={rec['market_cap']}, P/E={rec['pe_ratio']}, "
                        f"EPS={rec['eps']}, div={rec['div_yield']}%, beta={rec['beta']}"
                    )
                return Envelope(
                    ok=True,
                    source=src,
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="schwab_fundamentals",
                    citations=[Citation(url="https://developer.schwab.com/", title=f"Schwab Fundamentals: {primary}", fetched_at=now)],
                    data={"provider": "schwab", "mode": m, "symbol": primary, "count": len(items), "items": items},
                    markdown="\n".join(md_lines),
                ).finalize()

            # mode == 'options'
            raw = _schwab_get(
                "/marketdata/v1/chains",
                {"symbol": primary, "strikeCount": min(10, clamped)},
                schwab_tok_path,
                schwab_app_path,
            )
            items: list[dict[str, Any]] = []
            md_lines = [f"# Schwab Options Chain Snapshot: {primary}", f"Underlying price: {raw.get('underlyingPrice')}", ""]
            for side, key in (("CALL", "callExpDateMap"), ("PUT", "putExpDateMap")):
                exp_map = raw.get(key) or {}
                for exp_date, strikes in list(exp_map.items())[:2]:
                    if not isinstance(strikes, dict):
                        continue
                    for strike_s, contracts in list(strikes.items())[:5]:
                        if not isinstance(contracts, list) or not contracts:
                            continue
                        c = contracts[0]
                        rec = {
                            "side": side,
                            "expiration": exp_date.split(":")[0],
                            "strike": c.get("strikePrice"),
                            "bid": c.get("bid"),
                            "ask": c.get("ask"),
                            "iv": c.get("volatility"),
                            "delta": c.get("delta"),
                            "open_interest": c.get("openInterest"),
                        }
                        items.append(rec)
                        md_lines.append(
                            f"- {side} {rec['expiration']} K={rec['strike']}: bid={rec['bid']} ask={rec['ask']} IV={rec['iv']} delta={rec['delta']} OI={rec['open_interest']}"
                        )
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="schwab_options",
                citations=[Citation(url="https://developer.schwab.com/", title=f"Schwab Options Chain: {primary}", fetched_at=now)],
                data={"provider": "schwab", "mode": m, "symbol": primary, "underlying_price": raw.get("underlyingPrice"), "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if prov == "finnhub":
            if not finnhub_key:
                return Envelope(ok=False, source=src, stage="not_configured", error="FINNHUB_API_KEY not configured").finalize()
            fh_headers = {**_UA, "X-Finnhub-Token": finnhub_key}
            if m == "quote":
                if len(sym_list) > 5:
                    return _param_err(src, f"Finnhub quote mode accepts up to 5 symbols per call; got {len(sym_list)}", t0)
                items, md_lines = [], [f"# Finnhub Market Quotes ({', '.join(sym_list)})", ""]
                for sym in sym_list:
                    r = httpx.get("https://finnhub.io/api/v1/quote", params={"symbol": sym}, headers=fh_headers, timeout=15.0)
                    r.raise_for_status()
                    q = r.json()
                    rec = {"symbol": sym, "last": q.get("c"), "change": q.get("d"), "pct_change": q.get("dp"), "high": q.get("h"), "low": q.get("l"), "prev_close": q.get("pc")}
                    items.append(rec)
                    md_lines.append(f"- {sym}: last={rec['last']} ({rec['pct_change']}%, H={rec['high']} L={rec['low']})")
                return Envelope(
                    ok=True,
                    source=src,
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="finnhub_quotes",
                    citations=[Citation(url="https://finnhub.io/", title=f"Finnhub Quotes: {', '.join(sym_list)}", fetched_at=now)],
                    data={"provider": "finnhub", "mode": m, "count": len(items), "items": items},
                    markdown="\n".join(md_lines),
                ).finalize()
            if m == "fundamentals":
                primary = sym_list[0]
                r = httpx.get("https://finnhub.io/api/v1/stock/metric", params={"symbol": primary, "metric": "all"}, headers=fh_headers, timeout=15.0)
                r.raise_for_status()
                metric = (r.json() or {}).get("metric") or {}
                rec = {
                    "symbol": primary,
                    "pe_ttm": metric.get("peTTM"),
                    "pb_annual": metric.get("pbAnnual"),
                    "ps_ttm": metric.get("psTTM"),
                    "high_52w": metric.get("52WeekHigh"),
                    "low_52w": metric.get("52WeekLow"),
                    "beta": metric.get("beta"),
                    "div_yield_pct": metric.get("dividendYieldIndicatedAnnual"),
                }
                md = f"# Finnhub Fundamentals: {primary}\n\n- P/E (TTM): {rec['pe_ttm']}, P/B: {rec['pb_annual']}, P/S: {rec['ps_ttm']}, Beta: {rec['beta']}, 52W: {rec['low_52w']}–{rec['high_52w']}"
                return Envelope(
                    ok=True,
                    source=src,
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="finnhub_fundamentals",
                    citations=[Citation(url="https://finnhub.io/", title=f"Finnhub Metrics: {primary}", fetched_at=now)],
                    data={"provider": "finnhub", "mode": m, "symbol": primary, "items": [rec]},
                    markdown=md,
                ).finalize()
            return _param_err(src, f"Finnhub free tier supports mode='quote' or 'fundamentals' (got {mode!r}); use Schwab for history/options", t0)

        # prov == 'fmp'
        if not fmp_key:
            return Envelope(ok=False, source=src, stage="not_configured", error="FMP_API_KEY not configured").finalize()
        if m == "quote":
            if len(sym_list) > 5:
                return _param_err(src, f"FMP quote mode accepts up to 5 symbols per call; got {len(sym_list)}", t0)
            items: list[dict[str, Any]] = []
            for sym in sym_list:
                r = httpx.get("https://financialmodelingprep.com/stable/quote", params={"symbol": sym, "apikey": fmp_key}, headers=_UA, timeout=15.0)
                r.raise_for_status()
                rows = r.json() if isinstance(r.json(), list) else []
                for x in rows:
                    if isinstance(x, dict):
                        items.append(x)
            items = items[:clamped]
            md_lines = [f"# FMP Quote: {', '.join(sym_list)}", ""] + [
                f"- {_clean(x.get('symbol'))}: price={x.get('price')}, chg={x.get('changePercentage')}%, mcap={x.get('marketCap')}"
                for x in items
            ]
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="fmp_quote",
                citations=[Citation(url="https://site.financialmodelingprep.com/", title=f"FMP Quote: {', '.join(sym_list)}", fetched_at=now)],
                data={"provider": "fmp", "mode": m, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()
        primary = sym_list[0]
        if m == "fundamentals":
            r = httpx.get("https://financialmodelingprep.com/stable/profile", params={"symbol": primary, "apikey": fmp_key}, headers=_UA, timeout=15.0)
            r.raise_for_status()
            rows = r.json() if isinstance(r.json(), list) else []
            items = rows[:5]
            md_lines = [f"# FMP Profile: {primary}", ""] + [
                f"- {_clean(x.get('companyName'))} ({_clean(x.get('sector'))}): price={x.get('price')}, mcap={x.get('marketCap')}, beta={x.get('beta')}"
                for x in items if isinstance(x, dict)
            ]
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="fmp_profile",
                citations=[Citation(url="https://site.financialmodelingprep.com/", title=f"FMP Profile: {primary}", fetched_at=now)],
                data={"provider": "fmp", "mode": m, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()
        return _param_err(src, f"FMP adapter supports mode='quote' or 'fundamentals' (got {mode!r})", t0)
    except Exception as exc:
        return Envelope(
            ok=False,
            source=src,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact_secret(_clean(exc), finnhub_key, fmp_key),
        ).finalize()
