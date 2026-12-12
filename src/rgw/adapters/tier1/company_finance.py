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
import re
import time
from typing import Any

import httpx

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_markdown, sanitize_text

SEC_IDENTITY = os.environ.get("RGW_SEC_IDENTITY", "ResearchGateway/0.1 research-gateway@example.org")
SEC_HEADERS = {"User-Agent": SEC_IDENTITY, "Accept": "application/json"}
_SEC_TICKERS_CACHE: dict[str, Any] = {"fetched_at": 0.0, "rows": []}


def _is_html_response(resp: httpx.Response) -> bool:
    """HTTP-200 HTML trap: error/consent pages served where JSON/CSV/XML was expected (shared by tier-1 adapters)."""
    ctype = (resp.headers.get("content-type") or "").lower()
    head = (resp.text or "").lstrip()[:200].lower()
    return "html" in ctype or head.startswith("<!doctype html") or head.startswith("<html")


def _sanitize_nested(val: Any) -> Any:
    """Sanitize every string (keys included) in nested JSON-like data (shared by tier-1 adapters)."""
    if isinstance(val, str):
        return sanitize_text(val)[0]
    if isinstance(val, list):
        return [_sanitize_nested(v) for v in val]
    if isinstance(val, dict):
        return {sanitize_text(str(k))[0]: _sanitize_nested(v) for k, v in val.items()}
    return val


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
        # Full statement text; the router's compact spill saves oversize output to an artifact.
        errors: dict[str, str] = {}
        summary: dict[str, Any] = {"name": comp.name, "cik": str(comp.cik), "statement_errors": errors}
        md_lines = [f"# SEC XBRL Facts: {comp.name} (CIK {comp.cik})", ""]
        # edgartools 6.x names it cash_flow_statement; older releases used cashflow_statement.
        for label, attrs in (("Income Statement", ("income_statement",)), ("Balance Sheet", ("balance_sheet",)),
                             ("Cash Flow", ("cash_flow_statement", "cashflow_statement"))):
            attr = next((a for a in attrs if callable(getattr(facts, a, None))), attrs[0])
            fn = getattr(facts, attr, None)
            try:
                if not callable(fn):
                    raise AttributeError(f"edgartools has no {attr}()")
                stmt = fn()
                if stmt is None:
                    raise ValueError("no statement returned")
                txt = sanitize_text(str(stmt))[0]
                summary[attr] = txt
                md_lines.append(f"## {label}\n{txt}\n")
            except Exception as exc:
                errors[attr] = sanitize_text(str(exc) or type(exc).__name__)[0]
                md_lines.append(f"## {label} (unavailable: {errors[attr]})\n")
        if len(errors) == 3:
            # Fallback raw facts summary
            raw_str = sanitize_text(str(facts))[0]
            summary["raw_summary"] = raw_str
            md_lines.append(raw_str)
        md = "\n".join(md_lines)
        url = f"https://www.sec.gov/edgar/browse/?CIK={str(comp.cik).zfill(10)}"
        return Envelope(
            ok=True,
            source="sec.xbrl_facts",
            fetched_at=now,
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


_SEC_SUBMISSION_MAX_BYTES = 12 * 1024 * 1024


def _fetch_sec_submission_spans(submission_url: str, needle: str, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch complete SEC submission .txt and verify exact needle occurrences + character spans."""
    import hashlib
    import urllib.parse
    q_clean = needle.strip().strip('"').strip("'")
    parsed_u = urllib.parse.urlparse(submission_url)
    if parsed_u.scheme != "https" or (parsed_u.hostname or "").lower() not in ("www.sec.gov", "sec.gov"):
        return {"fetched": False, "complete": False, "reason": "host_not_allowed"}
    try:
        r = httpx.get(
            submission_url,
            headers={"User-Agent": SEC_IDENTITY, "Accept": "text/plain, */*"},
            timeout=timeout,
            follow_redirects=True,
        )
        if r.status_code != 200:
            return {"fetched": False, "complete": False, "status_code": r.status_code, "reason": f"http_{r.status_code}"}
        raw = r.content
        truncated = len(raw) > _SEC_SUBMISSION_MAX_BYTES
        body_bytes = raw[:_SEC_SUBMISSION_MAX_BYTES]
        text = body_bytes.decode("utf-8", errors="replace")
        spans: list[dict[str, Any]] = []
        match_count = 0
        if q_clean:
            pat = re.compile(re.escape(q_clean), re.IGNORECASE)
            for m in pat.finditer(text):
                match_count += 1
                if len(spans) < 5:
                    start = max(0, m.start() - 120)
                    end = min(len(text), m.end() + 180)
                    excerpt = sanitize_text(" ".join(text[start:end].split()))[0]
                    spans.append({"offset": m.start(), "end": m.end(), "excerpt": excerpt})
        return {
            "fetched": True,
            "complete": not truncated,
            "bytes_read": len(body_bytes),
            "total_bytes": len(raw),
            "sha256": hashlib.sha256(body_bytes).hexdigest(),
            "match_count": match_count,
            "needle": q_clean,
            "matching_spans": spans,
            "completeness_note": "complete_submission" if not truncated else "truncated_at_12mb_cap_absence_unproven",
        }
    except Exception as exc:
        return {"fetched": False, "complete": False, "reason": sanitize_text(str(exc))[0][:200]}


def sec_full_text_search(
    query: str,
    forms: str | None = None,
    limit: int = 10,
    fetch_full_text: bool = False,
    max_fetch: int = 3,
) -> Envelope:
    t0 = time.monotonic()
    params: dict[str, Any] = {"q": f'"{query}"' if " " in query and '"' not in query else query, "from": 0, "size": limit}
    if forms:
        params["forms"] = forms
    try:
        r = httpx.get("https://efts.sec.gov/LATEST/search-index", params=params, headers=SEC_HEADERS, timeout=15.0)
        r.raise_for_status()
        raw = r.json()
        hits = ((raw.get("hits") or {}).get("hits") or [])[:limit]
        total_raw = (raw.get("hits") or {}).get("total") or {}
        total = total_raw.get("value", len(hits))
        relation = total_raw.get("relation") or "eq"  # Elasticsearch: "gte" means a lower bound (capped at 10,000)
        total_lbl = f"≥{total:,}" if relation == "gte" and isinstance(total, int) else str(total)
        now = utc_now_iso()
        items, citations, md_lines = [], [], [f"# SEC EDGAR Full-Text Search: {query}", f"Showing {len(hits)} of {total_lbl} matching filings.", ""]
        fetch_cap = max(0, min(int(max_fetch), 10)) if fetch_full_text else 0
        fetched_n = 0
        for h in hits:
            src = h.get("_source") or {}
            names = src.get("display_names") or []
            entity = sanitize_text(names[0] if names else "Unknown")[0]
            form = src.get("form") or ""
            fdate = src.get("file_date") or ""
            adsh = src.get("adsh") or ""
            ciks = src.get("ciks") or []
            cik = str(ciks[0]).lstrip("0") if ciks else ""
            cik_padded = cik.zfill(10) if cik.isdigit() else ""
            adsh_nodash = adsh.replace("-", "")
            index_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh_nodash}/{adsh}-index.htm" if cik and adsh else "https://www.sec.gov/edgar/search/"
            submission_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh_nodash}/{adsh}.txt" if cik and adsh else None
            rec: dict[str, Any] = {
                "entity": entity,
                "cik": cik or None,
                "cik_padded": cik_padded or None,
                "form": form,
                "file_date": fdate,
                "period_ending": src.get("period_ending") or None,
                "adsh": adsh,
                "url": index_url,
                "index_url": index_url,
                "submission_url": submission_url,
            }
            if fetch_full_text and submission_url and fetched_n < fetch_cap:
                rec["full_text_check"] = _fetch_sec_submission_spans(submission_url, query)
                rec["completeness_note"] = rec["full_text_check"].get("completeness_note", "fetch_failed")
                fetched_n += 1
            else:
                rec["completeness_note"] = "index_only_not_fetched"
            items.append(rec)
            citations.append(Citation(url=submission_url or index_url, title=f"{entity} — {form} ({fdate})", fetched_at=now))
            ft = rec.get("full_text_check")
            ft_note = f" | matches={ft.get('match_count')} ({ft.get('completeness_note')})" if isinstance(ft, dict) and ft.get("fetched") else ""
            md_lines.append(f"- {fdate} | {form} | {entity} (CIK {cik or 'n/a'}) | {index_url}{ft_note}")
        md = "\n".join(md_lines)
        ft_complete = bool(
            fetch_full_text
            and fetched_n > 0
            and all((it.get("full_text_check") or {}).get("complete") for it in items if isinstance(it.get("full_text_check"), dict))
        )
        return Envelope(
            ok=True,
            source="sec.full_text_search",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="sec_efts",
            citations=citations,
            data={
                "query": query,
                "total": total,
                "total_relation": relation,
                "count": len(items),
                "full_text_fetched": fetched_n,
                "full_text_complete": ft_complete,
                "completeness_note": "complete_fetched_submissions" if ft_complete else ("partial_or_failed_fetch" if fetch_full_text else "index_only_not_fetched"),
                "items": items,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="sec.full_text_search", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


_GLEIF_LEI_RE = re.compile(r"^[A-Z0-9]{20}$")
_GLEIF_HEADERS = {"Accept": "application/vnd.api+json", "User-Agent": "ResearchGateway/0.1"}


def _parse_gleif_address(addr: Any) -> dict[str, Any]:
    a = addr if isinstance(addr, dict) else {}
    return {
        "lines": [sanitize_text(str(x))[0] for x in (a.get("addressLines") or []) if x],
        "city": sanitize_text(str(a.get("city") or ""))[0],
        "region": sanitize_text(str(a.get("region") or ""))[0],
        "country": sanitize_text(str(a.get("country") or ""))[0],
        "postal_code": sanitize_text(str(a.get("postalCode") or ""))[0],
    }


def _fmt_gleif_addr(addr: dict[str, Any]) -> str:
    parts = [p for p in (addr.get("city"), addr.get("region"), addr.get("country")) if p]
    return ", ".join(parts) or "n/a"


def _parse_gleif_record(rec: dict[str, Any]) -> dict[str, Any]:
    lei = sanitize_text(str(rec.get("id") or ""))[0]
    attr_raw = rec.get("attributes")
    attr: dict[str, Any] = attr_raw if isinstance(attr_raw, dict) else {}
    ent_raw = attr.get("entity")
    ent: dict[str, Any] = ent_raw if isinstance(ent_raw, dict) else {}
    reg_raw = attr.get("registration")
    reg: dict[str, Any] = reg_raw if isinstance(reg_raw, dict) else {}
    ln_raw = ent.get("legalName")
    name = sanitize_text(str((ln_raw if isinstance(ln_raw, dict) else {}).get("name") or ""))[0]
    other_names = [
        {"name": sanitize_text(str(o.get("name") or ""))[0], "type": sanitize_text(str(o.get("type") or ""))[0]}
        for o in (ent.get("otherNames") or [])
        if isinstance(o, dict) and o.get("name")
    ]
    legal_addr = _parse_gleif_address(ent.get("legalAddress"))
    hq_addr = _parse_gleif_address(ent.get("headquartersAddress"))
    ra_raw = ent.get("registeredAt")
    reg_at: dict[str, Any] = ra_raw if isinstance(ra_raw, dict) else {}
    lf_raw = ent.get("legalForm")
    legal_form: dict[str, Any] = lf_raw if isinstance(lf_raw, dict) else {}
    crosswalks: dict[str, Any] = {}
    for k in ("ocid", "bic", "mic", "spglobal", "qcc"):
        if attr.get(k):
            crosswalks[k] = _sanitize_nested(attr.get(k))
    url = f"https://search.gleif.org/#/record/{lei}"
    return {
        "lei": lei,
        "legal_name": name,
        "other_names": other_names,
        "status": sanitize_text(str(ent.get("status") or ""))[0],
        "reg_status": sanitize_text(str(reg.get("status") or ""))[0] if reg.get("status") else None,
        "registration_initial_date": sanitize_text(str(reg.get("initialRegistrationDate") or ""))[0] or None,
        "registration_last_update": sanitize_text(str(reg.get("lastUpdateDate") or ""))[0] or None,
        "registration_next_renewal": sanitize_text(str(reg.get("nextRenewalDate") or ""))[0] or None,
        "jurisdiction": sanitize_text(str(ent.get("jurisdiction") or ""))[0],
        "registration_authority_id": sanitize_text(str(reg_at.get("id") or ""))[0],
        "registration_number": sanitize_text(str(ent.get("registeredAs") or ""))[0],
        "legal_form_id": sanitize_text(str(legal_form.get("id") or ""))[0],
        "legal_address": legal_addr,
        "headquarters_address": hq_addr,
        "crosswalks": crosswalks,
        "url": url,
    }


def _parse_gleif_relationship_rec(rec: dict[str, Any]) -> dict[str, Any]:
    attr_raw = rec.get("attributes")
    attr: dict[str, Any] = attr_raw if isinstance(attr_raw, dict) else {}
    rel_raw = attr.get("relationship")
    rel: dict[str, Any] = rel_raw if isinstance(rel_raw, dict) else {}
    reg_raw = attr.get("registration")
    reg: dict[str, Any] = reg_raw if isinstance(reg_raw, dict) else {}
    sn_raw = rel.get("startNode")
    start_node: dict[str, Any] = sn_raw if isinstance(sn_raw, dict) else {}
    en_raw = rel.get("endNode")
    end_node: dict[str, Any] = en_raw if isinstance(en_raw, dict) else {}
    periods = [
        {
            "type": sanitize_text(str(p.get("type") or ""))[0],
            "start_date": _sanitize_nested(p.get("startDate")),
            "end_date": _sanitize_nested(p.get("endDate")),
        }
        for p in (rel.get("periods") or [])
        if isinstance(p, dict)
    ]
    return {
        "child_lei": sanitize_text(str(start_node.get("id") or ""))[0],
        "parent_lei": sanitize_text(str(end_node.get("id") or ""))[0],
        "relationship_type": sanitize_text(str(rel.get("type") or ""))[0],
        "relationship_status": sanitize_text(str(rel.get("status") or ""))[0],
        "registration_status": sanitize_text(str(reg.get("status") or ""))[0] if reg.get("status") else None,
        "corroboration_level": sanitize_text(str(reg.get("corroborationLevel") or ""))[0] if reg.get("corroborationLevel") else None,
        "periods": periods,
    }


def _fetch_gleif_parent(lei: str, which: str, timeout: float) -> dict[str, Any]:
    rel_url = f"https://api.gleif.org/api/v1/lei-records/{lei}/{which}-parent-relationship"
    r = httpx.get(rel_url, headers=_GLEIF_HEADERS, timeout=timeout)
    if r.status_code == 200:
        raw = r.json()
        data = raw.get("data") if isinstance(raw, dict) else None
        if isinstance(data, dict):
            parsed = _parse_gleif_relationship_rec(data)
            parsed["kind"] = "relationship"
            return parsed
    if r.status_code == 404:
        exc_url = f"https://api.gleif.org/api/v1/lei-records/{lei}/{which}-parent-reporting-exception"
        rexc = httpx.get(exc_url, headers=_GLEIF_HEADERS, timeout=timeout)
        if rexc.status_code == 200:
            raw_e = rexc.json()
            edata = raw_e.get("data") if isinstance(raw_e, dict) else None
            eattr = edata.get("attributes") if isinstance(edata, dict) and isinstance(edata.get("attributes"), dict) else {}
            return {
                "kind": "reporting_exception",
                "category": sanitize_text(str(eattr.get("category") or ""))[0],
                "reason": sanitize_text(str(eattr.get("reason") or ""))[0],
                "reference": sanitize_text(str(eattr.get("reference") or ""))[0] if eattr.get("reference") else None,
            }
        return {"kind": "unavailable", "status_code": rexc.status_code}
    return {"kind": "unavailable", "status_code": r.status_code}


def kyb_gleif_lei(
    query: str = "",
    limit: int = 5,
    lei: str | None = None,
    include_relationships: bool = False,
    timeout: float = 15.0,
) -> Envelope:
    """Search GLEIF LEI records by legal name or inspect an exact 20-char LEI (with optional Level 2 accounting-consolidation relationships)."""
    t0 = time.monotonic()
    try:
        lim = max(1, min(int(limit), 25))
        now = utc_now_iso()
        if lei is not None and str(lei).strip():
            if not isinstance(lei, str):
                raise ValueError("lei must be a 20-character string")
            lei_up = lei.strip().upper()
            if not _GLEIF_LEI_RE.fullmatch(lei_up):
                raise ValueError(f"Invalid LEI format (expected 20 alphanumeric chars): {lei!r}")
            url = f"https://api.gleif.org/api/v1/lei-records/{lei_up}"
            r = httpx.get(url, headers=_GLEIF_HEADERS, timeout=timeout)
            r.raise_for_status()
            raw = r.json()
            rec = raw.get("data") if isinstance(raw, dict) else None
            if not isinstance(rec, dict) or str(rec.get("id") or "").upper() != lei_up:
                raise ValueError(f"GLEIF response missing or mismatched LEI {lei_up}")
            item = _parse_gleif_record(rec)
            rels_out: dict[str, Any] | None = None
            md_lines = [
                f"# GLEIF LEI Record: {item['legal_name']} ({lei_up})",
                f"- Status: {item['status']} | Registration: {item['reg_status'] or 'n/a'} | Jurisdiction: {item['jurisdiction'] or 'n/a'}",
                f"- Registry: {item['registration_authority_id'] or 'n/a'} / {item['registration_number'] or 'n/a'} | Legal Form: {item['legal_form_id'] or 'n/a'}",
                f"- Headquarters: {_fmt_gleif_addr(item['headquarters_address'])}",
                f"- Legal Address: {_fmt_gleif_addr(item['legal_address'])}",
                f"- URL: {item['url']}",
            ]
            if item["crosswalks"]:
                md_lines.append(f"- Crosswalk IDs: {item['crosswalks']} (identifiers only; not redistribution/scraping permission)")
            if include_relationships:
                if not isinstance(include_relationships, bool):
                    raise ValueError(f"include_relationships must be a boolean, got {include_relationships!r}")
                direct_parent = _fetch_gleif_parent(lei_up, "direct", timeout)
                ultimate_parent = _fetch_gleif_parent(lei_up, "ultimate", timeout)
                ch_url = f"https://api.gleif.org/api/v1/lei-records/{lei_up}/direct-child-relationships"
                rc = httpx.get(ch_url, params={"page[size]": lim}, headers=_GLEIF_HEADERS, timeout=timeout)
                children_items: list[dict[str, Any]] = []
                ch_total: int | None = None
                ch_has_more: bool | None = None
                direct_children: dict[str, Any]
                if rc.status_code == 200:
                    raw_c = rc.json()
                    if isinstance(raw_c, dict) and isinstance(raw_c.get("data"), list):
                        pg = (raw_c.get("meta") or {}).get("pagination") or {}
                        if isinstance(pg.get("total"), int):
                            ch_total = pg["total"]
                        cur_p = pg.get("currentPage")
                        last_p = pg.get("lastPage")
                        if isinstance(cur_p, int) and isinstance(last_p, int):
                            ch_has_more = cur_p < last_p
                        for cre in (raw_c.get("data") or [])[:lim]:
                            if isinstance(cre, dict):
                                children_items.append(_parse_gleif_relationship_rec(cre))
                        direct_children = {
                            "kind": "relationships",
                            "total": ch_total,
                            "fetched": len(children_items),
                            "has_more": ch_has_more,
                            "items": children_items,
                        }
                    else:
                        direct_children = {
                            "kind": "unavailable",
                            "status_code": rc.status_code,
                            "total": None,
                            "fetched": 0,
                            "has_more": None,
                            "items": [],
                        }
                else:
                    direct_children = {
                        "kind": "unavailable",
                        "status_code": rc.status_code,
                        "total": None,
                        "fetched": 0,
                        "has_more": None,
                        "items": [],
                    }
                rels_out = {
                    "relationship_scope": "accounting_consolidation_not_beneficial_ownership",
                    "direct_parent": direct_parent,
                    "ultimate_parent": ultimate_parent,
                    "direct_children": direct_children,
                }
                if direct_children["kind"] == "unavailable":
                    ch_line = f"- Direct children: unavailable (HTTP {direct_children['status_code']}); count unknown."
                else:
                    total_lbl = str(ch_total) if ch_total is not None else "unknown"
                    ch_line = f"- Direct children: fetched {len(children_items)} of {total_lbl} (has_more={ch_has_more})"
                md_lines.extend([
                    "",
                    "## Level 2 Relationships (Accounting Consolidation — NOT Beneficial Ownership)",
                    f"- Direct parent: {direct_parent}",
                    f"- Ultimate parent: {ultimate_parent}",
                    ch_line,
                ])
                for ch in children_items:
                    md_lines.append(
                        f"  - Child {ch['child_lei']} ({ch['relationship_type']}) | rel_status={ch['relationship_status']} | reg_status={ch['registration_status']}"
                    )
            md, stats = sanitize_markdown("\n".join(md_lines))
            data_out: dict[str, Any] = {"entity": item}
            if rels_out is not None:
                data_out["relationships"] = rels_out
            return Envelope(
                ok=True,
                source="kyb.gleif_lei",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="gleif_v1_detail",
                sanitizer_stats=stats,
                citations=[Citation(url=item["url"], title=f"{item['legal_name']} (LEI {lei_up})", fetched_at=now)],
                data=data_out,
                markdown=md,
            ).finalize()

        if not isinstance(query, str) or not query.strip():
            raise ValueError("Provide query (legal name) or exact 20-char lei")
        q = query.strip()
        r = httpx.get(
            "https://api.gleif.org/api/v1/lei-records",
            params={"filter[entity.legalName]": q, "page[size]": lim},
            headers=_GLEIF_HEADERS,
            timeout=timeout,
        )
        r.raise_for_status()
        raw = r.json()
        if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
            raise ValueError("GLEIF search returned an invalid response")
        pg = (raw.get("meta") or {}).get("pagination") or {}
        total = pg.get("total") if isinstance(pg.get("total"), int) else None
        cur_p = pg.get("currentPage")
        last_p = pg.get("lastPage")
        has_more = bool(isinstance(cur_p, int) and isinstance(last_p, int) and cur_p < last_p)
        items, citations = [], []
        md_lines = [
            f"# GLEIF LEI Search: {q}",
            "Note: name search only; verify LEI and registry ID before joining across sources.",
        ]
        if total is not None:
            md_lines.append(f"Pagination: total={total}, has_more={has_more}")
        md_lines.append("")
        for rec in (raw.get("data") or [])[:lim]:
            if not isinstance(rec, dict):
                continue
            item = _parse_gleif_record(rec)
            items.append(item)
            citations.append(Citation(url=item["url"], title=f"{item['legal_name']} (LEI {item['lei']})", fetched_at=now))
            md_lines.append(
                f"- {item['legal_name']} | LEI: {item['lei']} | {item['status']} (Reg: {item['reg_status'] or 'n/a'}) | "
                f"HQ: {_fmt_gleif_addr(item['headquarters_address'])} | Legal addr: {_fmt_gleif_addr(item['legal_address'])} | "
                f"Registry: {item['registration_authority_id'] or 'n/a'}/{item['registration_number'] or 'n/a'} ({item['jurisdiction'] or 'n/a'}) | {item['url']}"
            )
        md, stats = sanitize_markdown("\n".join(md_lines))
        return Envelope(
            ok=True,
            source="kyb.gleif_lei",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="gleif_v1",
            sanitizer_stats=stats,
            citations=citations,
            data={"query": q, "count": len(items), "total": total, "has_more": has_more, "items": items},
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

# Title | units, seasonal adjustment | frequency, as published on fred.stlouisfed.org/series/<id> (checked 2026-12-09).
_FRED_PRESET_TITLES: dict[str, str] = {
    "DGS10": "Market Yield on U.S. Treasury Securities at 10-Year Constant Maturity | Percent, Not Seasonally Adjusted | Daily",
    "DGS2": "Market Yield on U.S. Treasury Securities at 2-Year Constant Maturity | Percent, Not Seasonally Adjusted | Daily",
    "VIXCLS": "CBOE Volatility Index: VIX | Index, Not Seasonally Adjusted | Daily, Close",
    "SP500": "S&P 500 | Index, Not Seasonally Adjusted | Daily, Close",
    "CPIAUCSL": "Consumer Price Index for All Urban Consumers: All Items in U.S. City Average | Index 1982-1984=100, Seasonally Adjusted | Monthly",
    "UNRATE": "Unemployment Rate | Percent, Seasonally Adjusted | Monthly",
    "FEDFUNDS": "Federal Funds Effective Rate | Percent, Not Seasonally Adjusted | Monthly",
    "GASDESW": "US Diesel Sales Price | Dollars per Gallon, Not Seasonally Adjusted | Weekly, Ending Monday",
    "CSUSHPISA": "S&P Cotality Case-Shiller U.S. National Home Price Index | Index Jan 2000=100, Seasonally Adjusted | Monthly",
    "MORTGAGE30US": "30-Year Fixed Rate Mortgage Average in the United States | Percent, Not Seasonally Adjusted | Weekly, Ending Thursday",
}


def macro_fred(
    series_id: str,
    limit: int = 24,
    start_date: str | None = None,
    end_date: str | None = None,
) -> Envelope:
    """Fetch FRED macroeconomic series directly via public CSV (zero API key, supports presets & date filters)."""
    t0 = time.monotonic()
    try:
        if not isinstance(series_id, str) or not series_id.strip():
            raise ValueError("series_id is required")
        raw_sid = series_id.strip().upper()
        sid = FRED_PRESETS.get(raw_sid, raw_sid)
        params: dict[str, str] = {"id": sid}
        s_date = start_date.strip() if isinstance(start_date, str) and start_date.strip() else None
        e_date = end_date.strip() if isinstance(end_date, str) and end_date.strip() else None
        if s_date:
            params["cosd"] = s_date
        if e_date:
            params["coed"] = e_date
        r = httpx.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params=params, timeout=15.0, follow_redirects=True)
        r.raise_for_status()
        if _is_html_response(r):
            raise ValueError(f"FRED returned HTML instead of CSV for {sid}")
        reader = list(csv.reader(io.StringIO(r.text)))
        if len(reader) < 2 or len(reader[0]) < 2:
            raise ValueError(f"No observations returned for FRED series {sid}")
        all_rows = [row for row in reader[1:] if len(row) >= 2 and row[0].strip()]
        missing_dates = [row[0].strip() for row in all_rows if row[1].strip() in ("", ".")]
        obs = [{"date": row[0].strip(), "value": row[1].strip()} for row in all_rows if row[1].strip() not in ("", ".")]
        if not obs:
            raise ValueError(f"No numeric observations returned for FRED series {sid}")
        lim = max(1, int(limit))
        tail = obs[-lim:]
        now = utc_now_iso()
        latest = tail[-1] if tail else {}
        first_date = obs[0]["date"]
        last_date = obs[-1]["date"]
        truncated = len(obs) > len(tail)
        title = _FRED_PRESET_TITLES.get(sid)
        md_lines = [
            f"# FRED Series: {sid}" + (f" — {title}" if title else ""),
            f"Latest: {latest.get('date')} = {latest.get('value')} (numeric obs: {len(obs)}, span: {first_date} to {last_date})",
        ]
        if truncated:
            md_lines.append(f"Showing latest {len(tail)} of {len(obs)} numeric observations.")
        if missing_dates:
            preview = ", ".join(missing_dates[:10])
            suffix = f" (+{len(missing_dates) - 10} more)" if len(missing_dates) > 10 else ""
            md_lines.append(f"Missing/empty upstream observations in range ({len(missing_dates)}): {preview}{suffix}.")
        md_lines.append("")
        for o in tail[-12:]:
            md_lines.append(f"- {o['date']}: {o['value']}")
        md = "\n".join(md_lines)
        page_url = f"https://fred.stlouisfed.org/series/{sid}"
        return Envelope(
            ok=True,
            source="macro.fred",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="fred_csv",
            citations=[Citation(url=page_url, title=f"FRED {sid}", fetched_at=now, snippet=f"Latest {latest.get('date')}: {latest.get('value')}")],
            data={
                "series_id": sid,
                "title": title,
                "requested_start_date": s_date,
                "requested_end_date": e_date,
                "first_observation_date": first_date,
                "last_observation_date": last_date,
                "total_observations": len(obs),
                "returned_observations": len(tail),
                "truncated_by_limit": truncated,
                "missing_count": len(missing_dates),
                "missing_dates": missing_dates[-24:],
                "latest": latest,
                "recent": tail,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="macro.fred", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def jobs_ats_board(
    ats: str,
    board_slug: str,
    query: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> Envelope:
    """Fetch live public ATS job openings from Greenhouse, Lever (US/EU), Ashby, or SmartRecruiters."""
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        if not isinstance(ats, str) or not ats.strip():
            raise ValueError("ats is required")
        if not isinstance(board_slug, str) or not board_slug.strip():
            raise ValueError("board_slug is required")
        if isinstance(offset, bool) or int(offset) < 0:
            raise ValueError(f"offset must be a non-negative integer, got {offset!r}")
        off = int(offset)
        lim = max(1, int(limit))
        provider = ats.strip().lower()
        slug = board_slug.strip()
        postings: list[dict[str, Any]] = []
        board_url = ""
        upstream_total: int | None = None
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
            upstream_total = len(postings)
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
            upstream_total = len(postings)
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
            upstream_total = len(postings)
        elif provider == "smartrecruiters":
            board_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            r = httpx.get(board_url, params={"limit": 100, "offset": off}, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            if not isinstance(raw, dict) or not isinstance(raw.get("content"), list):
                raise ValueError("SmartRecruiters returned an invalid postings response")
            if isinstance(raw.get("totalFound"), int):
                upstream_total = raw["totalFound"]
            for j in raw.get("content") or []:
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

        fetched_count = len(postings)
        total_open = upstream_total
        filtered_indices = list(range(fetched_count))
        if query:
            ql = query.lower()
            filtered_indices = [i for i, p in enumerate(postings) if ql in p["title"].lower() or ql in (p.get("department") or "").lower() or ql in p["location"].lower()]
        filtered = [postings[i] for i in filtered_indices]
        if provider == "smartrecruiters":
            is_partial = upstream_total is None or off > 0 or fetched_count < upstream_total
            shown = filtered[:lim]
            # Resume after the last displayed match, not after undisplayed matches.
            consumed = filtered_indices[lim - 1] + 1 if len(filtered) > lim else fetched_count
            has_more = (True if consumed < fetched_count else
                        (off + consumed < upstream_total if upstream_total is not None else None))
            next_offset = off + consumed if has_more is not False and consumed else None
        else:
            is_partial = off > 0
            shown = filtered[off : off + lim]
            has_more = off + len(shown) < len(filtered)
            next_offset = off + len(shown) if has_more else None

        total_label = str(total_open) if total_open is not None else "unknown"
        filter_scope = "fetched_page_only" if (query and provider == "smartrecruiters" and is_partial) else "full_board"
        if provider == "smartrecruiters" and is_partial:
            md_lines = [
                f"# ATS Jobs ({provider}/{slug}): {total_label} total open (fetched {fetched_count} from offset {off}; {len(filtered)} matching in fetched page)",
                f"Coverage: partial page (offset {off}, fetched {fetched_count} of {total_label}; has_more={has_more}, next_offset={next_offset}).",
            ]
            if query:
                md_lines.append(f"Note: query filter {query!r} applied only to this fetched page, not the entire board.")
            md_lines.append("")
        else:
            md_lines = [f"# ATS Jobs ({provider}/{slug}): {total_label} open ({len(filtered)} matching)", ""]
        citations = [Citation(url=board_url, title=f"{provider} board: {slug} ({total_label} jobs)", fetched_at=now)]
        for p in shown:
            comp_str = f" | {p['compensation']}" if p.get("compensation") else ""
            md_lines.append(f"- {p['title']} ({p['location']}){comp_str} — {p['url']}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="jobs.ats_board",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"ats_{provider}",
            citations=citations,
            data={
                "ats": provider,
                "slug": slug,
                "total_open": total_open,
                "upstream_total": upstream_total,
                "fetched_count": fetched_count,
                "offset": off,
                "matched": len(filtered),
                "is_partial": is_partial,
                "has_more": has_more,
                "next_offset": next_offset,
                "filter_scope": filter_scope,
                "items": shown,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="jobs.ats_board", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
