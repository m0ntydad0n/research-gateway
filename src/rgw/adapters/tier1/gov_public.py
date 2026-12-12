"""Tier 1 ($0 no-key) Government, Regulatory, Nonprofit & Public Macro adapters (pack: gov).

Adapters (6):
  - gov.federal_register  (Federal Register API v1: rules, notices, executive orders)
  - gov.ecfr              (eCFR API v1: CFR titles, search, and current section XML read)
  - gov.usaspending       (USAspending API v2: federal contracts, grants, awards)
  - org.nonprofit_990     (ProPublica Nonprofit Explorer v2: IRS Form 990 search & filings)
  - macro.bls             (BLS Public Data API v1 keyless / v2 with optional BLS_API_KEY)
  - macro.treasury_fiscal (U.S. Treasury Fiscal Data API v2: debt, rates, TGA cash, auctions, MTS)
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx
from bs4 import BeautifulSoup

from rgw.adapters.search_providers import load_env_key
from rgw.adapters.tier1.company_finance import _is_html_response, _sanitize_nested
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text, sanitize_markdown

_GOV_UA = {"User-Agent": "ResearchGateway/0.1", "Accept": "application/json"}
_XML_MAX_BYTES = 4 * 1024 * 1024
_ECFR_TITLES_CACHE: dict[str, Any] = {"fetched_at": 0.0, "titles": []}
_TREASURY_PATH_RE = re.compile(r"^v[12]/[a-z0-9_/-]+$")

BLS_PRESETS: dict[str, tuple[str, str]] = {
    # CUUR = not seasonally adjusted (CUSR would be SA); FRED's CPI preset (CPIAUCSL) is the SA series.
    "CPI": ("CUUR0000SA0", "CPI-U All Items (US City Average), Index 1982-84=100, Not Seasonally Adjusted"),
    "CPI_CORE": ("CUUR0000SA0L1E", "CPI-U Less Food & Energy, Index 1982-84=100, Not Seasonally Adjusted"),
    "UNEMPLOYMENT": ("LNS14000000", "Unemployment Rate (Seasonally Adjusted)"),
    "PAYROLLS": ("CES0000000001", "Total Nonfarm Payrolls (Thousands)"),
    "HOURLY_EARNINGS": ("CES0500000003", "Private Average Hourly Earnings ($)"),
    "JOLTS_OPENINGS": ("JTS000000000000000JOL", "JOLTS Total Nonfarm Job Openings (Thousands)"),
    "TRUCK_DRIVERS_WAGE": ("OEUN000000000000053303204", "OEWS Heavy & Tractor-Trailer Truck Drivers Annual Mean Wage ($)"),
    "SOFTWARE_DEVS_WAGE": ("OEUN000000000000015125204", "OEWS Software Developers Annual Mean Wage ($)"),
}

_BLS_OEWS_DATATYPES: dict[str, tuple[str, str]] = {
    "employment": ("01", "Employment"),
    "hourly_mean": ("03", "Hourly Mean Wage ($)"),
    "annual_mean": ("04", "Annual Mean Wage ($)"),
    "hourly_median": ("08", "Hourly Median Wage ($)"),
    "annual_median": ("13", "Annual Median Wage ($)"),
}

TREASURY_DATASETS: dict[str, tuple[str, str, str, str]] = {
    "debt": ("v2/accounting/od/debt_to_penny", "-record_date", "record_date", "Debt to the Penny"),
    "rates": ("v2/accounting/od/avg_interest_rates", "-record_date", "record_date", "Average Interest Rates on U.S. Treasury Securities"),
    "tga": ("v1/accounting/dts/operating_cash_balance", "-record_date", "record_date", "Daily Treasury Statement Operating Cash Balance (TGA)"),
    "cash": ("v1/accounting/dts/operating_cash_balance", "-record_date", "record_date", "Daily Treasury Statement Operating Cash Balance (TGA)"),
    "auctions": ("v1/accounting/od/auctions_query", "-issue_date", "issue_date", "Treasury Securities Auctions"),
    "mts": ("v1/accounting/mts/mts_table_1", "-record_date", "record_date", "Monthly Treasury Statement Receipts & Outlays"),
    "deficit": ("v1/accounting/mts/mts_table_1", "-record_date", "record_date", "Monthly Treasury Statement Receipts & Outlays"),
}

_USASPENDING_AWARD_GROUPS: dict[str, list[str]] = {
    "contracts": ["A", "B", "C", "D"],
    "idvs": ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"],
    "grants": ["02", "03", "04", "05"],
    "loans": ["07", "08"],
    "direct_payments": ["06", "10"],
    "other": ["09", "11"],
}
_USASPENDING_AMOUNT_FIELD: dict[str, str] = {"loans": "Loan Value"}  # every other group uses "Award Amount"


def _finish(env: Envelope) -> Envelope:
    """Sanitize markdown/data/citations/error; finalize() then hashes the sanitized markdown."""
    if env.markdown is not None:
        env.markdown, env.sanitizer_stats = sanitize_markdown(env.markdown)
    env.data = _sanitize_nested(env.data)
    env.citations = [Citation(**_sanitize_nested(c.model_dump())) for c in env.citations]
    if env.error:
        env.error = sanitize_text(env.error)[0]
    return env.finalize()


def _strip_html(text: str) -> str:
    """Plain text from upstream snippets that embed highlight markup (e.g. eCFR <strong>)."""
    if "<" in text:
        text = BeautifulSoup(text, "html.parser").get_text()  # inline <strong> highlights: no separator, or "service ." appears
    return sanitize_text(" ".join(text.split()))[0]


def _parse_json_safe(resp: httpx.Response, label: str) -> Any:
    """Reject silent HTTP 200 HTML error/key-missing traps before returning JSON."""
    if _is_html_response(resp):
        raise ValueError(f"{label} returned HTML instead of JSON (HTTP {resp.status_code})")
    raw = resp.json()
    if not isinstance(raw, dict) or raw.get("error") or raw.get("errors"):
        raise ValueError(f"{label} returned an invalid response object")
    return raw


def _records(raw: dict, key: str, required: tuple[str, ...] = ()) -> list[dict]:
    rows = raw.get(key)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or any(row.get(k) in (None, "") for k in required)
        for row in rows
    ):
        raise ValueError(f"Invalid or missing {key} records")
    return rows


def gov_federal_register(
    query: str = "",
    agency: str | None = None,
    doc_type: str | None = None,
    document_number: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 10,
    timeout: float = 15.0,
) -> Envelope:
    """Search Federal Register v1 documents or inspect a specific document_number ($0 no-key)."""
    t0 = time.monotonic()
    try:
        doc_num = (document_number or "").strip()
        q = (query or "").strip()
        ag = (agency or "").strip()
        dt = (doc_type or "").strip().upper()

        if not doc_num and not q and not ag and not dt:
            return _finish(Envelope(
                ok=False,
                source="gov.federal_register",
                error="Provide query, agency, doc_type (RULE|PRORULE|NOTICE|PRESDOCU), or document_number",
            ))

        now = utc_now_iso()
        if doc_num:
            if not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", doc_num):
                return _finish(Envelope(ok=False, source="gov.federal_register", error=f"Invalid document_number: {doc_num!r}"))
            url = f"https://www.federalregister.gov/api/v1/documents/{urllib.parse.quote(doc_num, safe='')}.json"
            r = httpx.get(url, headers=_GOV_UA, timeout=timeout)
            r.raise_for_status()
            d = _parse_json_safe(r, "Federal Register")
            if d.get("document_number") != doc_num or not isinstance(d.get("title"), str) or not d["title"]:
                raise ValueError("Federal Register document identity missing or mismatched")
            title = sanitize_text(d["title"])[0]
            abstract = sanitize_text(str(d.get("abstract") or ""))[0][:1200]
            agencies = [sanitize_text(str(a.get("name") or a.get("slug") or ""))[0] for a in (d.get("agencies") or []) if isinstance(a, dict)]
            cfr_refs = [f"{c.get('title')} CFR {c.get('part')}" for c in (d.get("cfr_references") or []) if isinstance(c, dict)]
            html_url = str(d.get("html_url") or f"https://www.federalregister.gov/d/{doc_num}")
            data = {
                "document_number": d.get("document_number") or doc_num,
                "title": title,
                "type": d.get("type"),
                "citation": d.get("citation"),
                "publication_date": d.get("publication_date"),
                "effective_on": d.get("effective_on"),
                "comments_close_on": d.get("comments_close_on"),
                "action": sanitize_text(str(d.get("action") or ""))[0],
                "dates": sanitize_text(str(d.get("dates") or ""))[0],
                "agencies": agencies,
                "cfr_references": cfr_refs,
                "docket_ids": d.get("docket_ids") or [],
                "abstract": abstract,
                "html_url": html_url,
                "pdf_url": d.get("pdf_url"),
            }
            md_lines = [
                f"# Federal Register {data['document_number']}: {title}",
                f"- Type: {data['type']} | Citation: {data['citation']} | Published: {data['publication_date']}",
                f"- Agencies: {', '.join(agencies) or 'n/a'} | CFR: {', '.join(cfr_refs) or 'n/a'}",
                f"- Effective: {data['effective_on'] or 'n/a'} | Comments Close: {data['comments_close_on'] or 'n/a'}",
                f"- URL: {html_url}",
            ]
            if data["pdf_url"]:
                md_lines.append(f"- PDF: {data['pdf_url']}")
            if abstract:
                md_lines.extend(["", abstract])
            md = "\n".join(md_lines)
            return _finish(Envelope(
                ok=True,
                source="gov.federal_register",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="federal_register_doc",
                citations=[Citation(url=html_url, title=title, fetched_at=now)],
                data=data,
                markdown=md,
            ))

        params: dict[str, Any] = {"per_page": str(max(1, min(limit, 50)))}
        if q:
            params["conditions[term]"] = q
        if ag:
            slugs = [s.strip() for s in ag.split(",") if s.strip()]
            if slugs:
                params["conditions[agencies][]"] = slugs
        if dt:
            kinds = [k.strip().upper() for k in dt.split(",") if k.strip()]
            if kinds:
                params["conditions[type][]"] = kinds
        if start_date:
            params["conditions[publication_date][gte]"] = start_date.strip()
        if end_date:
            params["conditions[publication_date][lte]"] = end_date.strip()

        r = httpx.get("https://www.federalregister.gov/api/v1/documents.json", params=params, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "Federal Register")
        results = _records(raw, "results", ("document_number", "title"))
        shown = results[: max(1, min(limit, 50))]
        total = raw.get("count")
        # The API caps `count` at 10,000; report that as a lower bound.
        total_lbl = f"≥{total:,}" if isinstance(total, int) and total >= 10000 else str(total if total is not None else "unknown")
        items, citations, md_lines = [], [], [f"# Federal Register Search: {q or ag or dt}", f"Showing {len(shown)} of {total_lbl} documents.", ""]
        for doc in shown:
            title = sanitize_text(str(doc.get("title") or ""))[0]
            abstract = sanitize_text(str(doc.get("abstract") or ""))[0][:300]
            dnum = str(doc.get("document_number") or "")
            html_url = str(doc.get("html_url") or f"https://www.federalregister.gov/d/{dnum}")
            pub = str(doc.get("publication_date") or "")
            kind = str(doc.get("type") or "")
            agencies = [sanitize_text(str(a.get("name") or a.get("slug") or ""))[0] for a in (doc.get("agencies") or []) if isinstance(a, dict)]
            item = {
                "document_number": dnum,
                "title": title,
                "type": kind,
                "publication_date": pub,
                "agencies": agencies,
                "abstract": abstract,
                "html_url": html_url,
                "pdf_url": doc.get("pdf_url"),
            }
            items.append(item)
            citations.append(Citation(url=html_url, title=title or dnum, fetched_at=now))
            md_lines.append(f"- [{pub}] ({kind}) {dnum} — {title} | {', '.join(agencies[:2])} | {html_url}")
            if abstract:
                md_lines.append(f"  {abstract}")
        md = "\n".join(md_lines)
        return _finish(Envelope(
            ok=True,
            source="gov.federal_register",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="federal_register_search",
            citations=citations,
            data={"query": q, "total_count": total, "count": len(items), "items": items},
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="gov.federal_register", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))


def _load_ecfr_titles(timeout: float = 15.0) -> list[dict[str, Any]]:
    now_ts = time.monotonic()
    cached = _ECFR_TITLES_CACHE["titles"]
    if cached and (now_ts - float(_ECFR_TITLES_CACHE["fetched_at"])) < 3600:
        return cached
    r = httpx.get("https://www.ecfr.gov/api/versioner/v1/titles.json", headers=_GOV_UA, timeout=timeout)
    r.raise_for_status()
    raw = _parse_json_safe(r, "eCFR titles")
    titles = _records(raw, "titles", ("number", "name"))
    if not titles:
        raise ValueError("Empty eCFR title index")
    _ECFR_TITLES_CACHE["titles"] = titles
    _ECFR_TITLES_CACHE["fetched_at"] = now_ts
    return titles


def gov_ecfr(
    query: str = "",
    title: int | None = None,
    section: str | None = None,
    part: str | None = None,
    agency_slug: str | None = None,
    date: str | None = None,
    mode: str = "auto",
    limit: int = 10,
    timeout: float = 15.0,
) -> Envelope:
    """Search eCFR v1 regulations, list CFR titles, or read an exact CFR title/section XML ($0 no-key)."""
    t0 = time.monotonic()
    try:
        m = (mode or "auto").strip().lower()
        q = (query or "").strip()
        sec = (section or "").strip()
        prt = (part or "").strip()
        ag = (agency_slug or "").strip()

        if m == "auto":
            if title is not None and (sec or prt):
                m = "section"
            elif q or ag:
                m = "search"
            else:
                m = "titles"

        if date is not None and m != "section":
            raise ValueError("date is supported only for exact section or part lookup")

        now = utc_now_iso()
        if m == "titles":
            titles = _load_ecfr_titles(timeout=timeout)
            rows = []
            md_lines = ["# eCFR Titles Index", ""]
            for t in titles:
                if title is not None and int(t.get("number", -1)) != int(title):
                    continue
                row = {
                    "number": t.get("number"),
                    "name": sanitize_text(str(t.get("name") or ""))[0],
                    "latest_issue_date": t.get("latest_issue_date"),
                    "up_to_date_as_of": t.get("up_to_date_as_of"),
                    "reserved": bool(t.get("reserved")),
                }
                rows.append(row)
                md_lines.append(f"- Title {row['number']}: {row['name']} (up to date {row['up_to_date_as_of']})")
            url = "https://www.ecfr.gov/current"
            md = "\n".join(md_lines)
            return _finish(Envelope(
                ok=True,
                source="gov.ecfr",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="ecfr_titles",
                citations=[Citation(url=url, title="eCFR Titles", fetched_at=now)],
                data={"count": len(rows), "titles": rows},
                markdown=md,
            ))

        if m == "section":
            if title is None or (not sec and not prt):
                return _finish(Envelope(ok=False, source="gov.ecfr", error="mode='section' requires title and section (or part)"))
            t_int = int(title)
            if t_int < 1 or t_int > 50:
                return _finish(Envelope(ok=False, source="gov.ecfr", error=f"CFR title must be 1..50, got {t_int}"))
            issue_date = (date or "").strip()
            if not issue_date:
                titles = _load_ecfr_titles(timeout=timeout)
                match = next((t for t in titles if int(t.get("number", -1)) == t_int), None)
                if not match or not match.get("latest_issue_date"):
                    return _finish(Envelope(ok=False, source="gov.ecfr", error=f"Could not resolve latest_issue_date for CFR Title {t_int}"))
                issue_date = str(match["latest_issue_date"])
            _dt.date.fromisoformat(issue_date)
            target_id = sec or prt
            if len(target_id) > 32 or not re.fullmatch(r"[0-9]+[A-Za-z]?(?:-[0-9A-Za-z]+)?(?:\.[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*)?", target_id):
                raise ValueError("Invalid CFR section or part number")
            params_xml = {"section": sec} if sec else {"part": prt}
            xml_url = f"https://www.ecfr.gov/api/versioner/v1/full/{issue_date}/title-{t_int}.xml"
            r = httpx.get(xml_url, params=params_xml, headers={"User-Agent": "ResearchGateway/0.1", "Accept": "application/xml"}, timeout=timeout)
            r.raise_for_status()
            raw_bytes = r.content
            if len(raw_bytes) > _XML_MAX_BYTES or b"<!ENTITY" in raw_bytes.upper() or b"<!DOCTYPE" in raw_bytes.upper():
                raise ValueError("eCFR XML rejected by size or XXE guard")
            root = ET.fromstring(raw_bytes)
            expected_type, expected_n = ("SECTION", sec) if sec else ("PART", prt)
            matches = [e for e in root.iter() if e.attrib.get("TYPE") == expected_type and e.attrib.get("N") == expected_n]
            if not matches or any(e.tag.rsplit("}", 1)[-1].lower() == "html" for e in root.iter()):
                raise ValueError("eCFR response is not the requested regulation")
            root = matches[0]
            if not any(e.tag.rsplit("}", 1)[-1].upper() in ("P", "FP", "TABLE", "GPOTABLE") and "".join(e.itertext()).strip() for e in root.iter()):
                raise ValueError("eCFR response has no regulation body")
            lines: list[str] = []
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1].upper()
                if tag in ("HEAD", "P", "FP", "NOTE", "CITA"):
                    txt = " ".join("".join(elem.itertext()).split())
                    if txt:
                        lines.append(f"## {txt}" if tag == "HEAD" else txt)
            if not lines:
                lines = [" ".join("".join(root.itertext()).split())]
            body = sanitize_text("\n\n".join(lines))[0]
            label = f"{t_int} CFR {sec}" if sec else f"{t_int} CFR Part {prt}"
            cite_url = (
                f"https://www.ecfr.gov/on/{issue_date}/title-{t_int}/section-{urllib.parse.quote(sec, safe='.-')}"
                if sec
                else f"https://www.ecfr.gov/on/{issue_date}/title-{t_int}/part-{urllib.parse.quote(prt, safe='.-')}"
            )
            md = f"# {label} (as of {issue_date})\nSource: {cite_url}\n\n{body}"
            return _finish(Envelope(
                ok=True,
                source="gov.ecfr",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="ecfr_section",
                citations=[Citation(url=cite_url, title=label, fetched_at=now)],
                data={"title": t_int, "section": sec or None, "part": prt or None, "issue_date": issue_date, "url": cite_url, "text_chars": len(body)},
                markdown=md,
            ))

        # Search mode
        if not q and not ag:
            return _finish(Envelope(ok=False, source="gov.ecfr", error="query or agency_slug is required for eCFR search"))
        per_page = max(1, min(limit * (2 if title is not None else 1), 25))
        # date=current: only text in force today. Without it the API also returns superseded
        # versions (ends_on set), which would then be cited to /current/ URLs.
        params_s: dict[str, Any] = {"per_page": str(per_page), "date": "current"}
        if q:
            params_s["query"] = q
        if ag:
            slugs = [s.strip() for s in ag.split(",") if s.strip()]
            if slugs:
                params_s["agency_slugs[]"] = slugs
        r = httpx.get("https://www.ecfr.gov/api/search/v1/results", params=params_s, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "eCFR search")
        results = _records(raw, "results", ("hierarchy",))
        items, citations, md_lines = [], [], [f"# eCFR Search: {q or ag}", ""]
        # The API does not support title=; never imply a filtered page is exhaustive.
        coverage = "partial" if title is not None else "first_page"
        if title is not None:
            md_lines.append("Warning: incomplete coverage; title filter applies only to the first upstream page. Use agency_slug or an exact section lookup to narrow the request.")
        for rec in results:
            hier = rec.get("hierarchy") or {}
            t_val = str(hier.get("title") or "")
            if title is not None and t_val != str(title):
                continue
            s_val = str(hier.get("section") or "")
            p_val = str(hier.get("part") or "")
            headings = rec.get("headings") or {}
            heading_txt = _strip_html(str(headings.get("section") or headings.get("part") or headings.get("title") or ""))
            excerpt = _strip_html(str(rec.get("full_text_excerpt") or ""))[:300]
            ref = f"{t_val} CFR {s_val}" if (t_val and s_val) else (f"{t_val} CFR Part {p_val}" if (t_val and p_val) else f"Title {t_val}")
            if t_val and s_val:
                cite_url = f"https://www.ecfr.gov/current/title-{t_val}/section-{s_val}"
            elif t_val and p_val:
                cite_url = f"https://www.ecfr.gov/current/title-{t_val}/part-{p_val}"
            else:
                cite_url = f"https://www.ecfr.gov/current/title-{t_val}" if t_val else "https://www.ecfr.gov/current"
            item = {
                "cfr_ref": ref,
                "title": t_val,
                "part": p_val,
                "section": s_val,
                "heading": heading_txt,
                "excerpt": excerpt,
                "url": cite_url,
            }
            items.append(item)
            citations.append(Citation(url=cite_url, title=f"{ref} — {heading_txt}" if heading_txt else ref, fetched_at=now))
            md_lines.append(f"- {ref}: {heading_txt} | {cite_url}")
            if excerpt:
                md_lines.append(f"  {excerpt}")
            if len(items) >= max(1, min(limit, 25)):
                break
        total = (raw.get("meta") or {}).get("total_count")
        md_lines.insert(1, f"Showing {len(items)} of {total if total is not None else 'unknown'} matches in current text (superseded versions excluded).")
        md = "\n".join(md_lines)
        return _finish(Envelope(
            ok=True,
            source="gov.ecfr",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="ecfr_search",
            citations=citations,
            data={"query": q, "title_filter": title, "coverage": coverage, "upstream_rows_examined": len(results), "total_count": total, "count": len(items), "items": items},
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="gov.ecfr", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))


def gov_usaspending(
    query: str = "",
    recipient: str | None = None,
    agency: str | None = None,
    award_type: str = "contracts",
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 10,
    timeout: float = 20.0,
) -> Envelope:
    """Search USAspending v2 federal contracts, grants, loans, and direct payments ($0 no-key)."""
    t0 = time.monotonic()
    try:
        q = (query or "").strip()
        rec = (recipient or "").strip()
        ag = (agency or "").strip()
        at = (award_type or "contracts").strip().lower()

        if not q and not rec and not ag:
            return _finish(Envelope(ok=False, source="gov.usaspending", error="Provide query, recipient, or agency"))
        codes = _USASPENDING_AWARD_GROUPS.get(at)
        if not codes:
            return _finish(Envelope(
                ok=False,
                source="gov.usaspending",
                error=f"Unsupported award_type={award_type!r}; choose from {', '.join(sorted(_USASPENDING_AWARD_GROUPS))}",
            ))

        filters: dict[str, Any] = {"award_type_codes": codes}
        if q:
            filters["keywords"] = [q]
        if rec:
            filters["recipient_search_text"] = [rec]
        if ag:
            filters["agencies"] = [{"type": "awarding", "tier": "toptier", "name": ag}]
        if start_date or end_date:
            today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
            filters["time_period"] = [{"start_date": (start_date or "2015-01-01").strip(), "end_date": (end_date or today).strip()}]

        # Loan awards have no "Award Amount" (upstream 400s); their face value is "Loan Value".
        amount_field = _USASPENDING_AMOUNT_FIELD.get(at, "Award Amount")
        lim = max(1, min(limit, 50))
        payload = {
            "filters": filters,
            "fields": ["Award ID", "Recipient Name", "Recipient UEI", "Start Date", "End Date", amount_field, "Awarding Agency", "Description", "generated_internal_id"],
            "limit": lim,
            "page": 1,
            "sort": amount_field,
            "order": "desc",
        }
        r = httpx.post("https://api.usaspending.gov/api/v2/search/spending_by_award/", json=payload, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "USAspending")
        rows = _records(raw, "results", ("Award ID", "Recipient Name"))
        has_more = (raw.get("page_metadata") or {}).get("hasNext")
        now = utc_now_iso()
        items, citations, md_lines = [], [], [f"# USAspending ({at}): {q or rec or ag} — top {len(rows)} by {amount_field} (desc)"]
        if has_more:
            md_lines.append(f"Showing {len(rows)} awards; more results upstream (has_more=true). This is the largest-{amount_field} page, not the full set.")
        md_lines.append("")
        for row in rows:
            award_id = str(row.get("Award ID") or "")
            recip = sanitize_text(str(row.get("Recipient Name") or ""))[0]
            awarding = sanitize_text(str(row.get("Awarding Agency") or ""))[0]
            desc = sanitize_text(str(row.get("Description") or ""))[0][:240]
            amt = row.get(amount_field)
            gen_id = str(row.get("generated_internal_id") or "")
            uei_raw = str(row.get("Recipient UEI") or "").strip()
            uei = sanitize_text(uei_raw)[0] or None
            url = f"https://www.usaspending.gov/award/{urllib.parse.quote(gen_id, safe='')}" if gen_id else "https://www.usaspending.gov/search"
            item = {
                "award_id": award_id,
                "generated_internal_id": gen_id or None,
                "recipient": recip,
                "recipient_uei": uei,
                "recipient_uei_unavailable_reason": None if uei else "not_present_in_award_row",
                "awarding_agency": awarding,
                "amount": amt,
                "start_date": row.get("Start Date"),
                "end_date": row.get("End Date"),
                "description": desc,
                "url": url,
            }
            items.append(item)
            citations.append(Citation(url=url, title=f"{award_id} — {recip}", fetched_at=now))
            amt_str = f"${float(amt):,.0f}" if isinstance(amt, (int, float)) else str(amt or "n/a")
            md_lines.append(f"- {amt_str} | {recip} | {awarding} | {award_id} ({item['start_date']}..{item['end_date']}) | {url}")
            if desc:
                md_lines.append(f"  {desc}")
        md = "\n".join(md_lines)
        return _finish(Envelope(
            ok=True,
            source="gov.usaspending",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="usaspending_awards",
            citations=citations,
            data={"award_type": at, "amount_field": amount_field, "sort": f"{amount_field} desc", "has_more": has_more, "count": len(items), "items": items},
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="gov.usaspending", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))


def org_nonprofit_990(
    query: str = "",
    ein: str | None = None,
    state: str | None = None,
    ntee: int | None = None,
    limit: int = 10,
    timeout: float = 15.0,
) -> Envelope:
    """Search US tax-exempt nonprofits or fetch IRS Form 990 history via ProPublica v2 ($0 no-key)."""
    t0 = time.monotonic()
    try:
        q = (query or "").strip()
        ein_raw = (ein or "").strip()
        if not ein_raw and re.fullmatch(r"\d{2}-?\d{7}", q):
            ein_raw = q
        if ein_raw and not re.fullmatch(r"[0-9]{2}-?[0-9]{7}", ein_raw):
            raise ValueError("EIN must be 9 digits or NN-NNNNNNN")
        ein_digits = ein_raw.replace("-", "")

        if not ein_digits and not q:
            return _finish(Envelope(ok=False, source="org.nonprofit_990", error="Provide query or ein (9-digit EIN)"))

        now = utc_now_iso()
        if ein_digits:
            if len(ein_digits) != 9:
                return _finish(Envelope(ok=False, source="org.nonprofit_990", error=f"EIN must have 9 digits, got {ein_raw!r}"))
            url = f"https://projects.propublica.org/nonprofits/api/v2/organizations/{ein_digits}.json"
            r = httpx.get(url, headers=_GOV_UA, timeout=timeout)
            r.raise_for_status()
            raw = _parse_json_safe(r, "ProPublica Nonprofit Explorer")
            org = raw.get("organization")
            if not isinstance(org, dict) or str(org.get("ein", "")).zfill(9) != ein_digits or not org.get("name"):
                raise ValueError("Nonprofit organization identity missing or mismatched")
            _records(raw, "filings_with_data", ("tax_prd_yr",))
            org_name = sanitize_text(str(org.get("name") or ein_digits))[0]
            org_url = f"https://projects.propublica.org/nonprofits/organizations/{ein_digits}"
            filings = []
            citations = [Citation(url=org_url, title=f"{org_name} (EIN {ein_digits})", fetched_at=now)]
            md_lines = [
                f"# Nonprofit 990 Profile: {org_name} (EIN {ein_digits})",
                f"- Location: {org.get('city')}, {org.get('state')} | NTEE: {org.get('ntee_code')} | Subsection: 501(c)({org.get('subsection_code')})",
                f"- Profile: {org_url}",
                "",
                "## Form 990 Filings",
            ]
            for f in (raw.get("filings_with_data") or [])[: max(1, min(limit, 20))]:
                rec = {
                    "tax_year": f.get("tax_prd_yr"),
                    "tax_period": f.get("tax_prd"),
                    "total_revenue": f.get("totrevenue"),
                    "total_expenses": f.get("totfuncexpns"),
                    "total_assets": f.get("totassetsend"),
                    "total_liabilities": f.get("totliabend"),
                    "pct_officer_comp": f.get("pct_compnsatncurrofcr"),
                    "pdf_url": f.get("pdf_url"),
                }
                filings.append(rec)
                rev = f"${int(rec['total_revenue']):,}" if isinstance(rec["total_revenue"], (int, float)) else "n/a"
                exp = f"${int(rec['total_expenses']):,}" if isinstance(rec["total_expenses"], (int, float)) else "n/a"
                ast = f"${int(rec['total_assets']):,}" if isinstance(rec["total_assets"], (int, float)) else "n/a"
                md_lines.append(f"- FY{rec['tax_year']}: Revenue {rev} | Expenses {exp} | Assets {ast}")
                if rec["pdf_url"]:
                    citations.append(Citation(url=str(rec["pdf_url"]), title=f"{org_name} FY{rec['tax_year']} Form 990 PDF", fetched_at=now))
            md = "\n".join(md_lines)
            return _finish(Envelope(
                ok=True,
                source="org.nonprofit_990",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="propublica_990_org",
                citations=citations,
                data={
                    "ein": ein_digits,
                    "name": org_name,
                    "city": org.get("city"),
                    "state": org.get("state"),
                    "ntee_code": org.get("ntee_code"),
                    "subsection_code": org.get("subsection_code"),
                    "url": org_url,
                    "filings": filings,
                },
                markdown=md,
            ))

        params: dict[str, Any] = {"q": q}
        if state:
            params["state[id]"] = state.strip().upper()
        if ntee is not None:
            params["ntee[id]"] = int(ntee)
        r = httpx.get("https://projects.propublica.org/nonprofits/api/v2/search.json", params=params, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "ProPublica Nonprofit Explorer")
        orgs = _records(raw, "organizations", ("ein", "name"))
        items, citations, md_lines = [], [], [f"# Nonprofit 990 Search: {q}", ""]
        for o in orgs[: max(1, min(limit, 50))]:
            e = str(o.get("ein") or "").zfill(9)
            name = sanitize_text(str(o.get("name") or ""))[0]
            url = f"https://projects.propublica.org/nonprofits/organizations/{e}"
            item = {
                "ein": e,
                "strein": o.get("strein"),
                "name": name,
                "city": o.get("city"),
                "state": o.get("state"),
                "ntee_code": o.get("ntee_code"),
                "subsection_code": o.get("subseccd"),
                "url": url,
            }
            items.append(item)
            citations.append(Citation(url=url, title=f"{name} (EIN {e})", fetched_at=now))
            md_lines.append(f"- {name} | EIN {o.get('strein') or e} | {o.get('city')}, {o.get('state')} | NTEE {o.get('ntee_code')} | {url}")
        md = "\n".join(md_lines)
        return _finish(Envelope(
            ok=True,
            source="org.nonprofit_990",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="propublica_990_search",
            citations=citations,
            data={"query": q, "total_results": raw.get("total_results"), "count": len(items), "items": items},
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="org.nonprofit_990", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))


_QCEW_MAX_BYTES = 16 * 1024 * 1024
_QCEW_OWN_LABELS: dict[str, str] = {
    "0": "Total Covered",
    "1": "Federal Government",
    "2": "State Government",
    "3": "Local Government",
    "5": "Private",
    "8": "Total Government",
    "9": "Total U.I. Covered (Excl. Federal)",
}


def _parse_qcew_num(row: dict[str, str], field: str, cast: type, suppressed: bool) -> Any:
    if suppressed:
        return None
    val = (row.get(field) or "").strip()
    if not val:
        return None
    try:
        return cast(val)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"QCEW invalid numeric value for {field}: {val!r}") from exc


def _macro_bls_qcew(
    *,
    area_fips: str | None,
    industry_code: str | None,
    own_code: str | None,
    size_code: str | None,
    year: int | None,
    quarter: str | int | None,
    limit: int,
    timeout: float,
    t0: float,
) -> Envelope:
    cur_year = _dt.datetime.now(_dt.timezone.utc).year
    area = (area_fips.strip().upper() if isinstance(area_fips, str) else "") if area_fips is not None else ""
    ind = (industry_code.strip() if isinstance(industry_code, str) else "") if industry_code is not None else ""
    own = (str(own_code).strip() if own_code is not None else "")
    size = (str(size_code).strip() if size_code is not None else "")

    if area_fips is not None and not isinstance(area_fips, str):
        raise ValueError("area_fips must be a string (e.g. '06073')")
    if industry_code is not None and not isinstance(industry_code, str):
        raise ValueError("industry_code must be a string (e.g. '484')")
    if not area and not ind:
        raise ValueError("QCEW requires area_fips (e.g. '06073') or industry_code (e.g. '484')")
    if area and not re.fullmatch(r"[A-Z0-9]{2,10}", area):
        raise ValueError(f"Invalid area_fips: {area_fips!r}")
    if ind and not re.fullmatch(r"[0-9]{2,6}(?:-[0-9]{2,6})?", ind):
        raise ValueError(f"Invalid industry_code: {industry_code!r}")
    if own and not re.fullmatch(r"[0-9]", own):
        raise ValueError(f"Invalid own_code: {own_code!r} (expected single digit 0-9)")
    if size and not re.fullmatch(r"[0-9]", size):
        raise ValueError(f"Invalid size_code: {size_code!r} (expected single digit 0-9)")
    if size not in ("", "0"):
        raise ValueError("Nonzero size_code requires a separate QCEW size slice; this mode supports area/industry slices only")
    if year is None or isinstance(year, bool):
        raise ValueError("QCEW requires explicit integer year (e.g. 2025)")
    yr = int(year)
    if not 2014 <= yr <= cur_year:
        raise ValueError(f"QCEW year must be within 2014..{cur_year}, got {yr}")
    qtr = str(quarter if quarter is not None else "1").strip().lower()
    if qtr not in ("1", "2", "3", "4"):
        raise ValueError(f"QCEW quarter must be 1, 2, 3, or 4 (annual slices unsupported), got {quarter!r}")

    if area:
        slice_kind = "area"
        url = f"https://data.bls.gov/cew/data/api/{yr}/{qtr}/area/{urllib.parse.quote(area, safe='')}.csv"
    else:
        slice_kind = "industry"
        url = f"https://data.bls.gov/cew/data/api/{yr}/{qtr}/industry/{urllib.parse.quote(ind.replace('-', '_'), safe='')}.csv"

    r = httpx.get(url, headers={"User-Agent": "ResearchGateway/0.1", "Accept": "text/csv,*/*"}, timeout=timeout)
    r.raise_for_status()
    if len(r.content) > _QCEW_MAX_BYTES:
        raise ValueError(f"QCEW CSV exceeded {_QCEW_MAX_BYTES} byte safety cap")
    if _is_html_response(r):
        raise ValueError(f"BLS QCEW returned HTML instead of CSV (HTTP {r.status_code})")

    reader = csv.DictReader(io.StringIO(r.text))
    required_cols = {"area_fips", "own_code", "industry_code", "year", "qtr", "disclosure_code", "qtrly_estabs", "avg_wkly_wage"}
    if not reader.fieldnames or not required_cols.issubset(set(reader.fieldnames)):
        raise ValueError("BLS QCEW response is missing required CSV columns")

    matched: list[dict[str, Any]] = []
    total_scanned = 0
    for raw_row in reader:
        total_scanned += 1
        if area and (raw_row.get("area_fips") or "").strip().upper() != area:
            continue
        if ind and (raw_row.get("industry_code") or "").strip() != ind:
            continue
        if own and (raw_row.get("own_code") or "").strip() != own:
            continue
        if size and (raw_row.get("size_code") or "").strip() != size:
            continue
        disc = (raw_row.get("disclosure_code") or "").strip()
        suppressed = bool(disc)
        estabs_suppressed = disc == "-"
        lq_disc = (raw_row.get("lq_disclosure_code") or "").strip()
        oty_disc = (raw_row.get("oty_disclosure_code") or "").strip()
        oc = (raw_row.get("own_code") or "").strip()
        matched.append({
            "area_fips": (raw_row.get("area_fips") or "").strip(),
            "own_code": oc,
            "ownership_label": _QCEW_OWN_LABELS.get(oc, f"own_code={oc}"),
            "industry_code": (raw_row.get("industry_code") or "").strip(),
            "agglvl_code": (raw_row.get("agglvl_code") or "").strip(),
            "size_code": (raw_row.get("size_code") or "").strip(),
            "year": (raw_row.get("year") or "").strip(),
            "quarter": (raw_row.get("qtr") or "").strip(),
            "disclosure_code": disc,
            "suppressed": suppressed,
            "qtrly_estabs": _parse_qcew_num(raw_row, "qtrly_estabs", int, estabs_suppressed),
            "month1_emplvl": _parse_qcew_num(raw_row, "month1_emplvl", int, suppressed),
            "month2_emplvl": _parse_qcew_num(raw_row, "month2_emplvl", int, suppressed),
            "month3_emplvl": _parse_qcew_num(raw_row, "month3_emplvl", int, suppressed),
            "total_qtrly_wages": _parse_qcew_num(raw_row, "total_qtrly_wages", int, suppressed),
            "avg_wkly_wage": _parse_qcew_num(raw_row, "avg_wkly_wage", int, suppressed),
            "lq_disclosure_code": lq_disc,
            "lq_avg_wkly_wage": _parse_qcew_num(raw_row, "lq_avg_wkly_wage", float, suppressed or bool(lq_disc)),
            "oty_disclosure_code": oty_disc,
            "oty_month3_emplvl_pct_chg": _parse_qcew_num(raw_row, "oty_month3_emplvl_pct_chg", float, suppressed or bool(oty_disc)),
            "oty_avg_wkly_wage_pct_chg": _parse_qcew_num(raw_row, "oty_avg_wkly_wage_pct_chg", float, suppressed or bool(oty_disc)),
        })

    lim = max(1, min(int(limit), 100))
    shown = matched[:lim]
    if not matched:
        coverage = "covered_empty"
    elif len(matched) > lim:
        coverage = "truncated"
    else:
        coverage = "complete"

    basis = "QCEW industry aggregate (NAICS, not occupational pay offers)"
    now = utc_now_iso()
    qtr_label = f"Q{qtr}"
    md_lines = [
        f"# BLS QCEW ({yr} {qtr_label}, {slice_kind} slice)",
        f"Basis: {basis}",
        f"Units: avg_wkly_wage in USD/week; total_qtrly_wages in USD/quarter; employment in jobs; establishments in count.",
        f"Source CSV: {url} (scanned {total_scanned} rows; matched {len(matched)}; coverage={coverage})",
        "",
    ]
    if not shown:
        md_lines.append("No rows matched the requested QCEW tuple (covered_empty; no aggregate total substituted).")
    for row in shown:
        if row["suppressed"]:
            md_lines.append(
                f"- area={row['area_fips']} | industry={row['industry_code']} | {row['ownership_label']} (own={row['own_code']}) | "
                f"SUPPRESSED employment/wages (disclosure_code={row['disclosure_code']!r}; unavailable, not observed zero) | published estabs={row['qtrly_estabs']}"
            )
        else:
            oty_str = f" | YoY M3 emp: {row['oty_month3_emplvl_pct_chg']}%" if row["oty_month3_emplvl_pct_chg"] is not None else ""
            md_lines.append(
                f"- area={row['area_fips']} | industry={row['industry_code']} | {row['ownership_label']} (own={row['own_code']}) | "
                f"estabs={row['qtrly_estabs']} | M3 emp={row['month3_emplvl']} | avg_wkly_wage=${row['avg_wkly_wage']}/wk{oty_str}"
            )
    md = "\n".join(md_lines)
    return _finish(Envelope(
        ok=True,
        source="macro.bls",
        fetched_at=now,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="bls_qcew",
        citations=[Citation(url=url, title=f"BLS QCEW {yr} {qtr_label} ({area or ind})", fetched_at=now)],
        data={
            "dataset": "qcew",
            "basis": basis,
            "slice_kind": slice_kind,
            "year": yr,
            "quarter": qtr,
            "area_fips": area or None,
            "industry_code": ind or None,
            "own_code": own or None,
            "size_code": size or None,
            "coverage": coverage,
            "total_matched": len(matched),
            "count": len(shown),
            "units": {
                "avg_wkly_wage": "USD/week",
                "total_qtrly_wages": "USD/quarter",
                "month1_emplvl": "employees",
                "month2_emplvl": "employees",
                "month3_emplvl": "employees",
                "qtrly_estabs": "establishments",
            },
            "rows": shown,
        },
        markdown=md,
    ))


def _bls_value_md(pt: dict[str, Any]) -> str:
    """BLS observation for markdown: missing values say why (footnote), preliminary ones carry (P)."""
    if pt["missing"]:
        why = "; ".join(f"{n['code'] or ''}: {n['text'] or ''}".strip(": ") for n in pt["footnotes"])
        return f"n/a (missing{': ' + why if why else ''})"
    return f"{pt['value']}{' (P)' if pt['preliminary'] else ''}"


def macro_bls(
    series_id: str = "CPI",
    start_year: int | None = None,
    end_year: int | None = None,
    soc: str | None = None,
    oews_metric: str = "annual_mean",
    limit: int = 24,
    timeout: float = 15.0,
    dataset: str = "timeseries",
    area_fips: str | None = None,
    industry_code: str | None = None,
    own_code: str | None = None,
    size_code: str | None = None,
    year: int | None = None,
    quarter: str | int | None = None,
) -> Envelope:
    """Fetch U.S. Bureau of Labor Statistics timeseries (v1/v2) or QCEW area/industry CSV slices ($0)."""
    t0 = time.monotonic()
    try:
        ds_mode = (dataset or "timeseries").strip().lower()
        if ds_mode == "qcew":
            return _macro_bls_qcew(
                area_fips=area_fips,
                industry_code=industry_code,
                own_code=own_code,
                size_code=size_code,
                year=year,
                quarter=quarter,
                limit=limit,
                timeout=timeout,
                t0=t0,
            )
        if ds_mode != "timeseries":
            raise ValueError(f"Unsupported dataset={dataset!r}; choose 'timeseries' or 'qcew'")
        api_key = load_env_key("BLS_API_KEY")
        series_ids: list[str] = []
        labels: dict[str, str] = {}

        if soc and soc.strip():
            if not re.fullmatch(r"[0-9]{2}-?[0-9]{4}", soc.strip()):
                raise ValueError("SOC must be 6 digits or NN-NNNN")
            soc_digits = soc.strip().replace("-", "")
            if len(soc_digits) != 6:
                return _finish(Envelope(ok=False, source="macro.bls", error=f"SOC code must have 6 digits (e.g. '53-3032'), got {soc!r}"))
            metric_key = (oews_metric or "annual_mean").strip().lower()
            if metric_key not in _BLS_OEWS_DATATYPES:
                return _finish(Envelope(
                    ok=False,
                    source="macro.bls",
                    error=f"Unsupported oews_metric={oews_metric!r}; choose from {', '.join(sorted(_BLS_OEWS_DATATYPES))}",
                ))
            dtype_code, dtype_label = _BLS_OEWS_DATATYPES[metric_key]
            sid = f"OEUN0000000000000{soc_digits}{dtype_code}"
            series_ids.append(sid)
            labels[sid] = f"OEWS SOC {soc_digits[:2]}-{soc_digits[2:]} {dtype_label}"
        else:
            for tok in [s.strip() for s in (series_id or "").split(",") if s.strip()]:
                key_up = tok.upper()
                if key_up in BLS_PRESETS:
                    sid, lbl = BLS_PRESETS[key_up]
                    series_ids.append(sid)
                    labels[sid] = lbl
                else:
                    series_ids.append(tok.upper())
                    labels[tok.upper()] = tok.upper()

        if not series_ids:
            return _finish(Envelope(ok=False, source="macro.bls", error="series_id (or preset/soc) is required"))
        max_series = 50 if api_key else 25
        requested_n = len(series_ids)
        series_ids, series_dropped = series_ids[:max_series], series_ids[max_series:]

        cur_year = _dt.datetime.now(_dt.timezone.utc).year
        ey = int(end_year) if end_year is not None else cur_year
        req_sy = int(start_year) if start_year is not None else (ey - 2)
        sy = req_sy
        if not 1900 <= sy <= ey <= cur_year:
            raise ValueError("BLS years must be ordered and within 1900..current year")
        max_span = 19 if api_key else 9
        span_clamped = False
        if ey - sy > max_span:
            sy = ey - max_span
            span_clamped = True

        endpoint = "https://api.bls.gov/publicAPI/v2/timeseries/data/" if api_key else "https://api.bls.gov/publicAPI/v1/timeseries/data/"
        payload: dict[str, Any] = {"seriesid": series_ids, "startyear": str(sy), "endyear": str(ey)}
        if api_key:
            payload["registrationkey"] = api_key

        r = httpx.post(endpoint, json=payload, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "BLS API")
        if raw.get("status") != "REQUEST_SUCCEEDED":
            msgs = raw.get("message") or []
            return _finish(Envelope(
                ok=False,
                source="macro.bls",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error=f"BLS API status={raw.get('status')}: {'; '.join(str(m) for m in msgs)}",
            ))
        now = utc_now_iso()
        out_series: list[dict[str, Any]] = []
        citations: list[Citation] = []
        raw_msgs = raw.get("message")
        if isinstance(raw_msgs, str):
            msg_list = [raw_msgs]
        elif isinstance(raw_msgs, list):
            msg_list = raw_msgs
        else:
            msg_list = []
        upstream_messages = [str(m).strip() for m in msg_list if str(m).strip()]
        md_lines = [f"# BLS Public Data ({sy}–{ey}, {'v2 keyed' if api_key else 'v1 keyless'})", ""]
        if span_clamped:
            md_lines.append(f"Note: requested range {req_sy}–{ey} clamped to {sy}–{ey} (API span limit).")
        if series_dropped:
            md_lines.append(
                f"Note: {requested_n} series requested; only the first {max_series} fetched "
                f"(BLS {'keyed' if api_key else 'keyless'} per-request limit). Not fetched: {', '.join(series_dropped)}."
            )
        if upstream_messages:
            md_lines.append("Upstream notices / missing data:")
            for msg in upstream_messages:
                md_lines.append(f"- {msg}")
            md_lines.append("")
        results = raw.get("Results")
        if not isinstance(results, dict):
            raise ValueError("BLS Results missing")
        returned_series = _records(results, "series", ("seriesID",))
        if {s["seriesID"] for s in returned_series} != set(series_ids):
            raise ValueError("BLS returned missing or unexpected series")
        for s in returned_series:
            if not _records(s, "data", ("year", "period", "value")):
                messages = "; ".join(str(m) for m in (raw.get("message") or []))
                raise ValueError(f"BLS returned no observations for {s['seriesID']}. {messages}".strip())
            sid = str(s.get("seriesID") or "")
            lbl = labels.get(sid, sid)
            all_pts = s.get("data") or []
            upstream_years = {str(p.get("year")) for p in all_pts if p.get("year")}
            missing_years = [str(y) for y in range(sy, ey + 1) if str(y) not in upstream_years]
            pts = []
            for p in all_pts[: max(1, min(limit, 120))]:  # BLS returns newest first
                notes = [{"code": f.get("code"), "text": f.get("text")} for f in (p.get("footnotes") or [])
                         if isinstance(f, dict) and (f.get("code") or f.get("text"))]
                missing = str(p.get("value") or "").strip() in ("", "-")
                pts.append({
                    "year": p.get("year"),
                    "period": p.get("period"),
                    "period_name": p.get("periodName"),
                    "value": None if missing else p.get("value"),
                    "missing": missing,
                    "preliminary": any(n["code"] == "P" for n in notes),
                    "footnotes": notes,
                })
            covered_years = sorted({str(p["year"]) for p in pts if p["year"]})  # years actually returned
            truncated = len(all_pts) > len(pts)
            latest = pts[0] if pts else None
            s_url = f"https://data.bls.gov/timeseries/{urllib.parse.quote(sid, safe='')}"
            out_series.append({
                "series_id": sid,
                "label": lbl,
                "latest": latest,
                "count": len(pts),
                "total_observations": len(all_pts),
                "truncated_by_limit": truncated,
                "covered_years": covered_years,
                "missing_years": missing_years,
                "observations": pts,
                "url": s_url,
            })
            citations.append(Citation(url=s_url, title=f"BLS {sid} — {lbl}", fetched_at=now))
            md_lines.append(f"## {lbl} ({sid})")
            if latest:
                md_lines.append(f"Latest: {latest['year']} {latest['period_name']} ({latest['period']}) = {_bls_value_md(latest)}")
            if truncated:
                md_lines.append(
                    f"Showing {len(pts)} of {len(all_pts)} observations (limit={limit}); returned span "
                    f"{pts[-1]['year']}-{pts[-1]['period']} to {pts[0]['year']}-{pts[0]['period']}. Older observations omitted."
                )
            if missing_years:
                md_lines.append(f"Missing years in requested range {sy}–{ey}: {', '.join(missing_years)} (partial coverage).")
            gaps = [f"{pt['year']}-{pt['period']}" for pt in pts if pt["missing"]]
            if gaps:
                md_lines.append(f"Missing/unavailable observations ({len(gaps)}): {', '.join(gaps)} (value is null, not zero).")
            if any(pt["preliminary"] for pt in pts):
                md_lines.append("(P) = preliminary (BLS footnote P); subject to revision.")
            for pt in pts[:10]:
                md_lines.append(f"- {pt['year']}-{pt['period']} ({pt['period_name']}): {_bls_value_md(pt)}")
            md_lines.append("")
        md = "\n".join(md_lines).strip()
        return _finish(Envelope(
            ok=True,
            source="macro.bls",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="bls_v2" if api_key else "bls_v1",
            citations=citations,
            data={
                "dataset": "timeseries",
                "requested_start_year": req_sy,
                "requested_end_year": ey,
                "start_year": sy,
                "end_year": ey,
                "span_clamped": span_clamped,
                "series_count": len(out_series),
                "series_dropped": series_dropped,
                "series": out_series,
                "messages": upstream_messages,
            },
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="macro.bls", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))


def _is_null_val(v: Any) -> bool:
    return v is None or str(v).strip().lower() in ("", "null", "none")


def macro_treasury_fiscal(
    dataset: str = "debt",
    start_date: str | None = None,
    end_date: str | None = None,
    filter_expr: str | None = None,
    sort: str | None = None,
    limit: int = 10,
    timeout: float = 15.0,
) -> Envelope:
    """Fetch U.S. Treasury Fiscal Data v2 (debt, rates, TGA cash balance, auctions, MTS) ($0 no-key)."""
    t0 = time.monotonic()
    try:
        ds = (dataset or "debt").strip()
        ds_low = ds.lower()
        if ds_low in TREASURY_DATASETS:
            rel_path, default_sort, date_field, label = TREASURY_DATASETS[ds_low]
        elif _TREASURY_PATH_RE.fullmatch(ds):
            rel_path, default_sort, date_field, label = ds, "-record_date", "record_date", ds
        else:
            return _finish(Envelope(
                ok=False,
                source="macro.treasury_fiscal",
                error=f"Unsupported dataset={dataset!r}; choose from {', '.join(sorted(TREASURY_DATASETS))} or a valid relative v1/v2 fiscal_service path",
            ))

        url = f"https://api.fiscaldata.treasury.gov/services/api/fiscal_service/{rel_path}"
        params: dict[str, str] = {
            "sort": (sort or default_sort).strip(),
            "page[size]": str(max(1, min(limit, 100))),
        }
        filters: list[str] = []
        if start_date:
            filters.append(f"{date_field}:gte:{start_date.strip()}")
        if end_date:
            filters.append(f"{date_field}:lte:{end_date.strip()}")
        if filter_expr and filter_expr.strip():
            filters.append(filter_expr.strip())
        if filters:
            params["filter"] = ",".join(filters)

        r = httpx.get(url, params=params, headers=_GOV_UA, timeout=timeout)
        r.raise_for_status()
        raw = _parse_json_safe(r, "Treasury Fiscal Data")
        rows = _records(raw, "data", ("record_date",))
        meta_raw = raw.get("meta")
        meta: dict[str, Any] = meta_raw if isinstance(meta_raw, dict) else {}
        df_raw = meta.get("dataFormats")
        data_formats: dict[str, Any] = df_raw if isinstance(df_raw, dict) else {}
        total_count = meta.get("total-count")
        total_pages = meta.get("total-pages")
        is_partial = (
            (isinstance(total_count, int) and len(rows) < total_count)
            or (isinstance(total_pages, int) and total_pages > 1)
        )
        units_fmt: str | None = None
        if ds_low in ("tga", "cash"):
            units_fmt = data_formats.get("open_today_bal") or data_formats.get("close_today_bal") or None
        now = utc_now_iso()
        md_lines = [f"# U.S. Treasury Fiscal Data: {label}", f"Endpoint: {url}"]
        if ds_low in ("tga", "cash"):
            unit_desc = "millions of dollars ($1,000,000)" if units_fmt == "$1,000,000" else (units_fmt or "unspecified by upstream; raw values, do not infer scale")
            md_lines.append(f"Units: {unit_desc}")
        if ds_low in ("mts", "deficit"):
            md_lines.append("Units: dollars. Period = classification_desc row within the statement dated record_date.")
        if is_partial:
            extra = "; limit counts rows, not days" if ds_low in ("tga", "cash") else ""
            md_lines.append(
                f"Coverage: partial ({len(rows)} of {total_count} rows, page 1 of {total_pages}{extra})."
            )
        md_lines.append("")
        for row in rows:
            if ds_low == "debt":
                md_lines.append(
                    f"- {row.get('record_date')}: Total Public Debt ${row.get('tot_pub_debt_out_amt')} "
                    f"(Held by Public ${row.get('debt_held_public_amt')}, Intragov ${row.get('intragov_hold_amt')})"
                )
            elif ds_low == "rates":
                md_lines.append(
                    f"- {row.get('record_date')}: {row.get('security_desc')} ({row.get('security_type_desc')}) = {row.get('avg_interest_rate_amt')}%"
                )
            elif ds_low in ("tga", "cash"):
                acct = sanitize_text(str(row.get("account_type") or ""))[0]
                close_v = row.get("close_today_bal")
                open_v = row.get("open_today_bal")
                suffix = "M" if units_fmt == "$1,000,000" else ""
                if not _is_null_val(close_v) and not _is_null_val(open_v):
                    md_lines.append(
                        f"- {row.get('record_date')}: {acct} | Close: ${close_v}{suffix} | Open: ${open_v}{suffix}"
                    )
                elif _is_null_val(close_v) and not _is_null_val(open_v):
                    md_lines.append(
                        f"- {row.get('record_date')}: {acct} | Today: ${open_v}{suffix} (reported in open_today_bal; close_today_bal unavailable)"
                    )
                elif not _is_null_val(close_v):
                    md_lines.append(
                        f"- {row.get('record_date')}: {acct} | Close: ${close_v}{suffix} (open_today_bal unavailable)"
                    )
                else:
                    md_lines.append(f"- {row.get('record_date')}: {acct} | Today: unavailable")
            elif ds_low in ("mts", "deficit"):
                rcpt, outly = row.get("current_month_gross_rcpt_amt"), row.get("current_month_gross_outly_amt")
                try:
                    kind = " (deficit)" if float(outly) > float(rcpt) else " (surplus)"
                except (TypeError, ValueError):
                    kind = ""
                md_lines.append(
                    f"- {row.get('record_date')} | {sanitize_text(str(row.get('classification_desc') or ''))[0]} | "
                    f"Receipts ${rcpt} | Outlays ${outly} | Deficit/surplus ${row.get('current_month_dfct_sur_amt')}{kind}"
                )
            elif ds_low == "auctions":
                md_lines.append(
                    f"- {row.get('issue_date')} | {row.get('security_type')} {row.get('security_term')} | "
                    f"CUSIP {row.get('cusip')} | Price {row.get('price_per100')}"
                )
            else:
                summary_pairs = [f"{k}={v}" for k, v in list(row.items())[:6] if not _is_null_val(v)]
                md_lines.append("- " + sanitize_text(" | ".join(summary_pairs))[0])
        md = "\n".join(md_lines)
        cite_url = str(r.url)
        return _finish(Envelope(
            ok=True,
            source="macro.treasury_fiscal",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"treasury_{ds_low}",
            citations=[Citation(url=cite_url, title=f"U.S. Treasury Fiscal Data — {label}", fetched_at=now)],
            data={
                "dataset": ds_low,
                "endpoint": rel_path,
                "count": len(rows),
                "total_count": total_count,
                "total_pages": total_pages,
                "is_partial": is_partial,
                "units": units_fmt,
                "rows": rows,
            },
            markdown=md,
        ))
    except Exception as exc:
        return _finish(Envelope(ok=False, source="macro.treasury_fiscal", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)))
