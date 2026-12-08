"""Tier 1 ($0) Company, Finance & ATS Jobs adapters.

Adapters (7):
  - sec.company_filings   (edgartools / SEC EDGAR submissions)
  - sec.xbrl_facts        (edgartools / SEC EDGAR XBRL financials)
  - sec.form4_insiders    (edgartools Form 4 insider filings)
  - sec.full_text_search  (SEC EDGAR EFTS full-text search)
  - kyb.gleif_lei         (GLEIF v1 LEI corporate registry)
  - macro.fred            (FRED public CSV time series, zero API key)
  - jobs.ats_board        (Greenhouse, Lever US/EU, Ashby public JSON)
"""
from __future__ import annotations

import csv
import io
import os
import time
from typing import Any

import httpx

from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import sanitize_text

SEC_IDENTITY = os.environ.get("RGW_SEC_IDENTITY", "ResearchGateway/0.1 research-gateway@example.org")
SEC_HEADERS = {"User-Agent": SEC_IDENTITY, "Accept": "application/json"}
_SEC_TICKERS_CACHE: dict[str, Any] = {"fetched_at": 0.0, "rows": []}


def _init_edgar():
    import edgar
    edgar.set_identity(SEC_IDENTITY)
    return edgar


def _sec_ticker_exchange_lookup(query: str, limit: int = 10, timeout: float = 15.0) -> Envelope:
    t0 = time.monotonic()
    q = query.strip()
    if not q:
        return Envelope(ok=False, source="sec.company_filings", error="ticker_or_cik is required").finalize()
    try:
        now_ts = time.monotonic()
        rows = _SEC_TICKERS_CACHE["rows"]
        if not rows or (now_ts - float(_SEC_TICKERS_CACHE["fetched_at"])) > 3600:
            r = httpx.get("https://www.sec.gov/files/company_tickers_exchange.json", headers=SEC_HEADERS, timeout=timeout)
            r.raise_for_status()
            raw = r.json()
            fields = [str(f).lower() for f in (raw.get("fields") or ["cik", "name", "ticker", "exchange"])]
            idx = {name: i for i, name in enumerate(fields)}
            parsed = []
            for entry in raw.get("data") or []:
                if not isinstance(entry, list):
                    continue
                cik_val = str(entry[idx.get("cik", 0)]).zfill(10) if len(entry) > idx.get("cik", 0) else ""
                name_val = str(entry[idx.get("name", 1)] or "") if len(entry) > idx.get("name", 1) else ""
                ticker_val = str(entry[idx.get("ticker", 2)] or "") if len(entry) > idx.get("ticker", 2) else ""
                exch_val = str(entry[idx.get("exchange", 3)] or "") if len(entry) > idx.get("exchange", 3) else ""
                parsed.append({"cik": cik_val, "name": name_val, "ticker": ticker_val, "exchange": exch_val})
            _SEC_TICKERS_CACHE["rows"] = parsed
            _SEC_TICKERS_CACHE["fetched_at"] = now_ts
            rows = parsed

        q_up = q.upper()
        q_cik = q.lstrip("0") if q.isdigit() else ""
        exact, partial = [], []
        for row in rows:
            t_up = row["ticker"].upper()
            n_up = row["name"].upper()
            if t_up == q_up or (q_cik and row["cik"].lstrip("0") == q_cik):
                exact.append(row)
            elif q_up in t_up or q_up in n_up:
                partial.append(row)
        hits = (exact + partial)[: max(1, min(limit, 50))]
        now = utc_now_iso()
        items, citations, md_lines = [], [], [f"# SEC Ticker/Exchange Lookup: {q}", ""]
        for h in hits:
            clean_name = sanitize_text(h["name"])[0]
            url = f"https://www.sec.gov/edgar/browse/?CIK={h['cik']}"
            item = {"cik": h["cik"], "ticker": h["ticker"], "name": clean_name, "exchange": h["exchange"], "url": url}
            items.append(item)
            citations.append(Citation(url=url, title=f"{h['ticker']} — {clean_name} ({h['exchange']})", fetched_at=now))
            md_lines.append(f"- {h['ticker']} | {clean_name} | CIK {h['cik']} | {h['exchange']} | {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="sec.company_filings",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="sec_tickers_exchange",
            citations=citations,
            data={"query": q, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="sec.company_filings", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def sec_company_filings(ticker_or_cik: str, form: str | None = None, limit: int = 10, mode: str = "filings") -> Envelope:
    if (mode or "filings").strip().lower() == "lookup":
        return _sec_ticker_exchange_lookup(ticker_or_cik, limit=limit)
    t0 = time.monotonic()
    try:
        edgar = _init_edgar()
        comp = edgar.Company(ticker_or_cik.strip())
        filings = comp.get_filings(form=form) if form else comp.get_filings()
        rows = []
        citations = []
        now = utc_now_iso()
        md_lines = [f"# SEC Filings: {comp.name} (CIK {comp.cik})", ""]
        for i, f in enumerate(filings):
            if i >= limit:
                break
            f_form = str(getattr(f, "form", ""))
            f_date = str(getattr(f, "filing_date", ""))
            acc = str(getattr(f, "accession_no", ""))
            url = str(getattr(f, "homepage_url", "") or getattr(f, "url", ""))
            desc = sanitize_text(str(getattr(f, "primary_doc_description", "") or ""))[0]
            rows.append({"form": f_form, "filing_date": f_date, "accession_no": acc, "description": desc, "url": url})
            if url:
                citations.append(Citation(url=url, title=f"{comp.name} {f_form} ({f_date})", fetched_at=now, snippet=desc))
            md_lines.append(f"- {f_date} | {f_form} | {acc} | {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="sec.company_filings",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="edgartools",
            citations=citations,
            data={"name": comp.name, "cik": str(comp.cik), "tickers": list(getattr(comp, "tickers", []) or []), "filings": rows},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="sec.company_filings", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def sec_xbrl_facts(ticker_or_cik: str) -> Envelope:
    t0 = time.monotonic()
    try:
        edgar = _init_edgar()
        comp = edgar.Company(ticker_or_cik.strip())
        facts = comp.get_facts()
        now = utc_now_iso()
        # Extract compact summary of key financial statements if available
        summary: dict[str, Any] = {"name": comp.name, "cik": str(comp.cik)}
        md_lines = [f"# SEC XBRL Facts: {comp.name} (CIK {comp.cik})", ""]
        for label, attr in (("Income Statement", "income_statement"), ("Balance Sheet", "balance_sheet"), ("Cash Flow", "cashflow_statement")):
            fn = getattr(facts, attr, None)
            if callable(fn):
                try:
                    stmt = fn()
                    if stmt is not None:
                        txt = sanitize_text(str(stmt))[0][:2200]
                        summary[attr] = txt
                        md_lines.append(f"## {label}\n{txt}\n")
                except Exception:
                    pass
        if len(md_lines) == 2:
            # Fallback raw facts summary
            raw_str = sanitize_text(str(facts))[0][:4000]
            summary["raw_summary"] = raw_str
            md_lines.append(raw_str)
        md = "\n".join(md_lines)
        url = f"https://www.sec.gov/edgar/browse/?CIK={str(comp.cik).zfill(10)}"
        return Envelope(
            ok=True,
            source="sec.xbrl_facts",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="edgartools",
            citations=[Citation(url=url, title=f"SEC EDGAR XBRL: {comp.name}", fetched_at=now)],
            data=summary,
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="sec.xbrl_facts", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def sec_form4_insiders(ticker_or_cik: str, limit: int = 10) -> Envelope:
    return sec_company_filings(ticker_or_cik, form="4", limit=limit).model_copy(update={"source": "sec.form4_insiders"})


def sec_full_text_search(query: str, forms: str | None = None, limit: int = 10) -> Envelope:
    t0 = time.monotonic()
    params: dict[str, Any] = {"q": f'"{query}"' if " " in query and '"' not in query else query, "from": 0, "size": limit}
    if forms:
        params["forms"] = forms
    try:
        r = httpx.get("https://efts.sec.gov/LATEST/search-index", params=params, headers=SEC_HEADERS, timeout=15.0)
        r.raise_for_status()
        raw = r.json()
        hits = ((raw.get("hits") or {}).get("hits") or [])[:limit]
        now = utc_now_iso()
        items, citations, md_lines = [], [], [f"# SEC EDGAR Full-Text Search: {query}", ""]
        for h in hits:
            src = h.get("_source") or {}
            names = src.get("display_names") or []
            entity = sanitize_text(names[0] if names else "Unknown")[0]
            form = src.get("form") or ""
            fdate = src.get("file_date") or ""
            adsh = src.get("adsh") or ""
            ciks = src.get("ciks") or []
            cik = str(ciks[0]).lstrip("0") if ciks else ""
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{adsh}-index.htm" if cik and adsh else "https://www.sec.gov/edgar/search/"
            items.append({"entity": entity, "form": form, "file_date": fdate, "adsh": adsh, "url": url})
            citations.append(Citation(url=url, title=f"{entity} — {form} ({fdate})", fetched_at=now))
            md_lines.append(f"- {fdate} | {form} | {entity} | {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="sec.full_text_search",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="sec_efts",
            citations=citations,
            data={"query": query, "total": (raw.get("hits") or {}).get("total", {}).get("value", len(items)), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="sec.full_text_search", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def kyb_gleif_lei(query: str, limit: int = 5) -> Envelope:
    t0 = time.monotonic()
    try:
        r = httpx.get(
            "https://api.gleif.org/api/v1/lei-records",
            params={"filter[entity.legalName]": query, "page[size]": limit},
            headers={"Accept": "application/vnd.api+json"},
            timeout=15.0,
        )
        r.raise_for_status()
        raw = r.json()
        now = utc_now_iso()
        items, citations, md_lines = [], [], [f"# GLEIF LEI Search: {query}", ""]
        for rec in (raw.get("data") or [])[:limit]:
            lei = rec.get("id", "")
            attr = rec.get("attributes") or {}
            ent = attr.get("entity") or {}
            reg = attr.get("registration") or {}
            name = sanitize_text((ent.get("legalName") or {}).get("name") or "")[0]
            addr = ent.get("legalAddress") or {}
            country = addr.get("country") or ""
            city = addr.get("city") or ""
            status = ent.get("status") or ""
            url = f"https://search.gleif.org/#/record/{lei}"
            items.append({"lei": lei, "legal_name": name, "status": status, "city": city, "country": country, "reg_status": reg.get("status"), "url": url})
            citations.append(Citation(url=url, title=f"{name} (LEI {lei})", fetched_at=now))
            md_lines.append(f"- {name} | LEI: {lei} | {status} | {city}, {country} | {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="kyb.gleif_lei",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="gleif_v1",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="kyb.gleif_lei", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


FRED_PRESETS: dict[str, str] = {
    "10Y": "DGS10",
    "2Y": "DGS2",
    "VIX": "VIXCLS",
    "SP500": "SP500",
    "CPI": "CPIAUCSL",
    "UNEMPLOYMENT": "UNRATE",
    "FEDFUNDS": "FEDFUNDS",
    "DIESEL": "GASDESW",
    "HOUSING": "CSUSHPISA",
    "MORTGAGE30": "MORTGAGE30US",
}


def macro_fred(
    series_id: str,
    limit: int = 24,
    start_date: str | None = None,
    end_date: str | None = None,
) -> Envelope:
    """Fetch FRED macroeconomic series directly via public CSV (zero API key, supports presets & date filters)."""
    t0 = time.monotonic()
    raw_sid = series_id.strip().upper()
    sid = FRED_PRESETS.get(raw_sid, raw_sid)
    params: dict[str, str] = {"id": sid}
    if start_date:
        params["cosd"] = start_date.strip()
    if end_date:
        params["coed"] = end_date.strip()
    try:
        r = httpx.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params=params, timeout=15.0, follow_redirects=True)
        r.raise_for_status()
        reader = list(csv.reader(io.StringIO(r.text)))
        if len(reader) < 2:
            raise ValueError(f"No observations returned for FRED series {sid}")
        obs = [{"date": row[0], "value": row[1]} for row in reader[1:] if len(row) >= 2 and row[1] not in ("", ".")]
        tail = obs[-limit:]
        now = utc_now_iso()
        latest = tail[-1] if tail else {}
        md_lines = [f"# FRED Series: {sid}", f"Latest: {latest.get('date')} = {latest.get('value')} (total obs: {len(obs)})", ""]
        for o in tail[-12:]:
            md_lines.append(f"- {o['date']}: {o['value']}")
        md = "\n".join(md_lines)
        page_url = f"https://fred.stlouisfed.org/series/{sid}"
        return Envelope(
            ok=True,
            source="macro.fred",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="fred_csv",
            citations=[Citation(url=page_url, title=f"FRED {sid}", fetched_at=now, snippet=f"Latest {latest.get('date')}: {latest.get('value')}")],
            data={"series_id": sid, "total_observations": len(obs), "latest": latest, "recent": tail},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="macro.fred", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def jobs_ats_board(ats: str, board_slug: str, query: str | None = None, limit: int = 25) -> Envelope:
    """Fetch live public ATS job openings from Greenhouse, Lever (US/EU), or Ashby."""
    t0 = time.monotonic()
    provider = ats.strip().lower()
    slug = board_slug.strip()
    now = utc_now_iso()
    try:
        postings: list[dict[str, Any]] = []
        board_url = ""
        if provider == "greenhouse":
            board_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
            r = httpx.get(board_url, timeout=15.0)
            r.raise_for_status()
            for j in r.json().get("jobs") or []:
                postings.append({
                    "title": sanitize_text(j.get("title") or "")[0],
                    "location": sanitize_text(((j.get("location") or {}).get("name") or ""))[0],
                    "updated_at": j.get("updated_at") or j.get("first_published") or "",
                    "url": j.get("absolute_url") or "",
                    "compensation": None,
                })
        elif provider == "lever":
            raw_list = None
            for host in ("api.lever.co", "api.eu.lever.co"):
                board_url = f"https://{host}/v0/postings/{slug}?mode=json"
                r = httpx.get(board_url, timeout=15.0)
                if r.status_code == 200 and isinstance(r.json(), list):
                    raw_list = r.json()
                    break
            if raw_list is None:
                raise RuntimeError(f"Lever board not found for slug {slug!r}")
            for j in raw_list:
                cats = j.get("categories") or {}
                postings.append({
                    "title": sanitize_text(j.get("text") or "")[0],
                    "location": sanitize_text(cats.get("location") or "")[0],
                    "department": sanitize_text(cats.get("department") or cats.get("team") or "")[0],
                    "workplace": j.get("workplaceType") or "",
                    "url": j.get("hostedUrl") or "",
                    "compensation": j.get("salaryRange"),
                })
        elif provider == "ashby":
            board_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
            r = httpx.get(board_url, timeout=15.0)
            r.raise_for_status()
            for j in r.json().get("jobs") or []:
                if j.get("isListed") is False:
                    continue
                comp = (j.get("compensation") or {}).get("compensationTierSummary")
                postings.append({
                    "title": sanitize_text(j.get("title") or "")[0],
                    "location": sanitize_text(j.get("location") or "")[0],
                    "department": sanitize_text(j.get("department") or "")[0],
                    "workplace": j.get("workplaceType") or ("remote" if j.get("isRemote") else ""),
                    "published_at": j.get("publishedAt") or "",
                    "url": j.get("jobUrl") or "",
                    "compensation": comp,
                })
        elif provider == "smartrecruiters":
            board_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            r = httpx.get(board_url, params={"limit": 100}, timeout=15.0)
            r.raise_for_status()
            for j in r.json().get("content") or []:
                loc = j.get("location") or {}
                loc_parts = [x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x]
                dept = (j.get("department") or {}).get("label") or ""
                jid = j.get("id") or ""
                postings.append({
                    "title": sanitize_text(j.get("name") or "")[0],
                    "location": sanitize_text(", ".join(loc_parts))[0],
                    "department": sanitize_text(dept)[0],
                    "workplace": "remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else ""),
                    "published_at": j.get("releasedDate") or "",
                    "url": f"https://jobs.smartrecruiters.com/{slug}/{jid}" if jid else board_url,
                    "compensation": None,
                })
        else:
            raise ValueError(f"Unsupported ATS: {ats!r} (use greenhouse | lever | ashby | smartrecruiters)")

        total_open = len(postings)
        if query:
            ql = query.lower()
            postings = [p for p in postings if ql in p["title"].lower() or ql in (p.get("department") or "").lower() or ql in p["location"].lower()]
        shown = postings[:limit]
        md_lines = [f"# ATS Jobs ({provider}/{slug}): {total_open} open ({len(postings)} matching)", ""]
        citations = [Citation(url=board_url, title=f"{provider} board: {slug} ({total_open} jobs)", fetched_at=now)]
        for p in shown:
            comp_str = f" | {p['compensation']}" if p.get("compensation") else ""
            md_lines.append(f"- {p['title']} ({p['location']}){comp_str} — {p['url']}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="jobs.ats_board",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"ats_{provider}",
            citations=citations,
            data={"ats": provider, "slug": slug, "total_open": total_open, "matched": len(postings), "items": shown},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="jobs.ats_board", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
