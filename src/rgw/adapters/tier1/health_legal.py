"""Tier 1 ($0) Regulatory Health (openFDA + ClinicalTrials.gov) & Census/Legal/UK Registry adapters.

Adapters (2):
  - health.fda_trials  (ClinicalTrials.gov API v2 & openFDA recalls/events/labels — $0 no-key)
  - gov.census_legal   (U.S. Census Bureau ACS, CourtListener v4 case law/dockets, UK Companies House — optional free keys)
"""
from __future__ import annotations

import base64
import re
import time
import urllib.parse
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.adapters.tier1.finance_macro import _install_httpx_log_redactor
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.replies import SearchPage, records, web_link
from rgw.core.sanitizer import sanitize_text

_install_httpx_log_redactor()

_UA = {"User-Agent": "rgw-research/0.1 (read-only regulatory adapter)", "Accept": "application/json"}
_HEALTH_DATASETS = frozenset({"clinical_trials", "openfda_recalls", "openfda_events", "openfda_labels"})
_CENSUS_LEGAL_DATASETS = frozenset({"census_acs", "courtlistener", "uk_companies_house"})
_ACS_RE = re.compile(r"^acs[15]$")
_CENSUS_VARS_RE = re.compile(r"^[A-Za-z0-9_,]+$")
_CENSUS_GEO_RE = re.compile(r"^[a-zA-Z0-9_:* ,-]+$")


def _clean(val: Any) -> str:
    return " ".join(sanitize_text(str(val or ""))[0].split())


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _redact(text: str, *secrets: str | None) -> str:
    out = re.sub(r"([?&](?:key|api_key)=)[^&\s\"'<>]+", r"\1***", text, flags=re.I)
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***").replace(urllib.parse.quote(sec, safe=""), "***")
    return out


def health_fda_trials(
    query: str = "",
    dataset: str = "clinical_trials",
    status: str = "",
    limit: int = 10,
) -> Envelope:
    """ClinicalTrials.gov v2 studies & openFDA drug recalls, adverse events, and labels ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "health.fda_trials"
    if not all(isinstance(v, str) for v in (query, dataset, status)):
        return Envelope(ok=False, source=src, stage="param_error", error="query, dataset, and status must be strings").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    ds = dataset.strip().lower()
    if ds not in _HEALTH_DATASETS:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported dataset {dataset!r}; expected {', '.join(sorted(_HEALTH_DATASETS))}").finalize()

    q_clean = query.strip()
    st_clean = status.strip().upper()
    clamped = min(25, limit)
    fda_key = load_env_key("OPENFDA_API_KEY")

    try:
        if ds == "clinical_trials":
            if not q_clean:
                return Envelope(ok=False, source=src, stage="param_error", error="clinical_trials requires a non-empty query").finalize()
            params: dict[str, Any] = {"query.term": q_clean, "pageSize": clamped}
            if st_clean:
                params["filter.overallStatus"] = st_clean
            r = httpx.get("https://clinicaltrials.gov/api/v2/studies", params=params, headers=_UA, timeout=15.0)
            r.raise_for_status()
            studies = records(r.json(), "studies")[:clamped]
            items, citations, md_lines = [], [], [f"# ClinicalTrials.gov Studies: {q_clean}", ""]
            for st in studies:
                ps = st.get("protocolSection") or {}
                ident = ps.get("identificationModule") or {}
                if not isinstance(ident.get("nctId"), str) or not ident["nctId"].strip():
                    raise ValueError("ClinicalTrials.gov study missing nctId")
                stat_m = ps.get("statusModule") or {}
                spon_m = ps.get("sponsorCollaboratorsModule") or {}
                des_m = ps.get("designModule") or {}
                cond_m = ps.get("conditionsModule") or {}
                nct = _clean(ident.get("nctId"))
                title = _clean(ident.get("briefTitle") or ident.get("officialTitle"))
                overall = _clean(stat_m.get("overallStatus"))
                sponsor = _clean((spon_m.get("leadSponsor") or {}).get("name"))
                phases = [_clean(p) for p in (des_m.get("phases") or [])]
                conditions = [_clean(c) for c in (cond_m.get("conditions") or [])[:4]]
                enrollment = (des_m.get("enrollmentInfo") or {}).get("count")
                url = f"https://clinicaltrials.gov/study/{nct}"
                rec = {
                    "nct_id": nct,
                    "title": title,
                    "status": overall,
                    "sponsor": sponsor,
                    "phases": phases,
                    "conditions": conditions,
                    "enrollment": enrollment,
                    "url": url,
                }
                items.append(rec)
                citations.append(Citation(url=url, title=f"{nct}: {title} ({overall})", fetched_at=now, snippet=sponsor))
                md_lines.append(f"- [{nct}, {overall}, {', '.join(phases) or 'n/a'}] {title} (sponsor: {sponsor}, n={enrollment}) — {url}")
            return Envelope.success(
                src, "clinicaltrials_v2", started=t0, fetched_at=now,
                citations=citations,
                data={"dataset": ds, "query": q_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        # openFDA endpoints
        ep_map = {
            "openfda_recalls": "https://api.fda.gov/drug/enforcement.json",
            "openfda_events": "https://api.fda.gov/drug/event.json",
            "openfda_labels": "https://api.fda.gov/drug/label.json",
        }
        params = {"limit": clamped}
        fda_headers = dict(_UA)
        if fda_key:
            fda_headers["Authorization"] = "Basic " + base64.b64encode(f"{fda_key}:".encode()).decode()
        if q_clean:
            safe_q = re.sub(r'["\\]', "", q_clean).strip()
            term = f'"{safe_q}"' if " " in safe_q else safe_q
            if ds == "openfda_recalls":
                params["search"] = f"product_description:{term}"
            elif ds == "openfda_events":
                params["search"] = f"patient.drug.medicinalproduct:{term}"
            else:
                params["search"] = f"openfda.brand_name:{term}"
        r = httpx.get(ep_map[ds], params=params, headers=fda_headers, timeout=15.0)
        if r.status_code == 404:
            # Only the documented no-match response is evidence of zero records.
            error = r.json().get("error") or {}
            if error.get("code") != "NOT_FOUND" or str(error.get("message")).strip().lower().rstrip("!.") != "no matches found":
                raise ValueError("Unrecognized openFDA 404 response")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage=ds,
                data={"dataset": ds, "query": q_clean, "count": 0, "items": []},
                markdown=f"# openFDA ({ds}): {q_clean}\n\n- No matching records found.",
            ).finalize()
        r.raise_for_status()
        raw = r.json()
        required = {"openfda_events": ("safetyreportid",), "openfda_labels": ("id",)}
        results = records(raw, "results", required=required.get(ds, ()))[:clamped]
        total = ((raw.get("meta") or {}).get("results") or {}).get("total")
        items, md_lines = [], [f"# openFDA ({ds}){f': {q_clean}' if q_clean else ''}", f"Total matching records: {total}", ""]
        for row in results:
            if ds == "openfda_recalls":
                recall_id = row.get("recall_number") or row.get("event_id")
                if not isinstance(recall_id, (str, int)) or isinstance(recall_id, bool) or not _clean(recall_id):
                    raise ValueError("openFDA recall missing recall_number or event_id")
                rec = {
                    "recall_number": _clean(recall_id),
                    "firm": _clean(row.get("recalling_firm")),
                    "classification": _clean(row.get("classification")),
                    "status": _clean(row.get("status")),
                    "report_date": _clean(row.get("report_date")),
                    "reason": _clean(row.get("reason_for_recall"))[:220],
                    "product": _clean(row.get("product_description"))[:180],
                }
                items.append(rec)
                md_lines.append(f"- [{rec['report_date']}, {rec['classification']}] {rec['firm']}: {rec['reason']}")
            elif ds == "openfda_events":
                drugs = [_clean(d.get("medicinalproduct")) for d in ((row.get("patient") or {}).get("drug") or [])[:3] if isinstance(d, dict)]
                rxns = [_clean(x.get("reactionmeddrapt")) for x in ((row.get("patient") or {}).get("reaction") or [])[:4] if isinstance(x, dict)]
                rec = {
                    "safetyreportid": _clean(row.get("safetyreportid")),
                    "receivedate": _clean(row.get("receivedate")),
                    "serious": row.get("serious"),
                    "drugs": drugs,
                    "reactions": rxns,
                }
                items.append(rec)
                md_lines.append(f"- [{rec['receivedate']}] #{rec['safetyreportid']} drugs={', '.join(drugs)} reactions={', '.join(rxns)}")
            else:
                ofda = row.get("openfda") or {}
                brand = [_clean(x) for x in (ofda.get("brand_name") or [])[:3]]
                generic = [_clean(x) for x in (ofda.get("generic_name") or [])[:3]]
                indications = _clean((row.get("indications_and_usage") or [""])[0])[:260]
                rec = {
                    "id": _clean(row.get("id")),
                    "brand_name": brand,
                    "generic_name": generic,
                    "indications": indications,
                }
                items.append(rec)
                md_lines.append(f"- {', '.join(brand or generic or [rec['id']])}: {indications}")
        cit_url = "https://open.fda.gov/apis/drug/"
        return Envelope.success(
            src, ds, started=t0, fetched_at=now,
            citations=[Citation(url=cit_url, title=f"openFDA {ds}: {q_clean or 'recent'}", fetched_at=now)],
            data={"dataset": ds, "query": q_clean, "total": total, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source=src,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact(_clean(exc), fda_key),
        ).finalize()


def gov_census_legal(
    dataset: str = "courtlistener",
    query: str = "",
    year: int = 2023,
    variables: str = "NAME,B19013_001E",
    geography: str = "state:*",
    acs: str = "acs5",
    limit: int = 10,
) -> Envelope:
    """Official U.S. Census ACS, CourtListener v4 federal/state case law, and UK Companies House (optional free keys)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "gov.census_legal"
    if not all(isinstance(v, str) for v in (dataset, query, variables, geography, acs)):
        return Envelope(ok=False, source=src, stage="param_error", error="dataset, query, variables, geography, and acs must be strings").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    if not _is_strict_int(year) or year < 2005 or year > 2030:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Invalid year={year!r}").finalize()

    ds = dataset.strip().lower()
    if ds not in _CENSUS_LEGAL_DATASETS:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported dataset {dataset!r}; expected {', '.join(sorted(_CENSUS_LEGAL_DATASETS))}").finalize()
    clamped = min(50, limit)
    q_clean = query.strip()

    census_key = load_env_key("CENSUS_API_KEY")
    cl_key = load_env_key("COURTLISTENER_API_KEY")
    ukch_key = load_env_key("UK_COMPANIES_HOUSE_API_KEY")

    try:
        if ds == "census_acs":
            acs_clean = acs.strip().lower()
            if not _ACS_RE.match(acs_clean):
                return Envelope(ok=False, source=src, stage="param_error", error="acs must be 'acs1' or 'acs5'").finalize()
            vars_clean = variables.strip()
            geo_clean = geography.strip()
            if not _CENSUS_VARS_RE.match(vars_clean) or not _CENSUS_GEO_RE.match(geo_clean):
                return Envelope(ok=False, source=src, stage="param_error", error="Invalid Census variables or geography expression").finalize()
            if not census_key:
                return Envelope(
                    ok=False,
                    source=src,
                    stage="not_configured",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error="CENSUS_API_KEY not configured. Request a free key at https://api.census.gov/data/key_signup.html and set CENSUS_API_KEY in env or RGW_ENV_FILE.",
                ).finalize()
            url = f"https://api.census.gov/data/{year}/acs/{acs_clean}"
            r = httpx.get(url, params={"get": vars_clean, "for": geo_clean, "key": census_key}, headers=_UA, timeout=15.0)
            if "html" in (r.headers.get("content-type") or "").lower():
                return Envelope(ok=False, source=src, stage="census_error", error="Census API returned HTML error (check CENSUS_API_KEY or variable codes)").finalize()
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list) or (rows and (not isinstance(rows[0], list) or not rows[0])):
                raise ValueError("Invalid Census ACS table")
            if rows and any(not isinstance(col, str) or not col.strip() for col in rows[0]):
                raise ValueError("Invalid Census ACS column name")
            if len(rows) < 2:
                return Envelope(ok=True, source=src, stage="census_acs", data={"dataset": ds, "count": 0, "items": []}, markdown="# U.S. Census ACS\n\n- No rows returned.").finalize()
            hdr = rows[0]
            window = rows[1 : 1 + clamped]
            items = [dict(zip(hdr, [_clean(v) for v in row])) for row in window
                     if isinstance(row, list) and len(row) == len(hdr)]
            if not items:
                raise ValueError("No usable Census ACS rows")
            total = len(rows) - 1
            md_lines = [f"# U.S. Census {year} {acs_clean.upper()} ({geo_clean})",
                        f"Showing {len(items)} of {total}; skipped {len(window) - len(items)} invalid rows.", ""]
            for it in items:
                md_lines.append("- " + ", ".join(f"{k}={v}" for k, v in it.items()))
            return Envelope.success(
                src, "census_acs", started=t0, fetched_at=now,
                citations=[Citation(url=f"https://api.census.gov/data/{year}/acs/{acs_clean}.html", title=f"U.S. Census {year} {acs_clean.upper()}", fetched_at=now)],
                data={"dataset": ds, "year": year, "acs": acs_clean, "variables": vars_clean, "geography": geo_clean,
                      "total": total, "count": len(items), "items": items,
                      "skipped_records": len(window) - len(items), "has_more": total > len(window),
                      "coverage": "partial" if total > len(items) else "complete"},
                markdown="\n".join(md_lines),
            ).finalize()

        if ds == "courtlistener":
            if not q_clean:
                return Envelope(ok=False, source=src, stage="param_error", error="courtlistener requires a non-empty query").finalize()
            if not cl_key:
                return Envelope(
                    ok=False,
                    source=src,
                    stage="not_configured",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error="COURTLISTENER_API_KEY not configured. Create a free account/token at https://www.courtlistener.com/help/api/rest/ and set COURTLISTENER_API_KEY in env or RGW_ENV_FILE.",
                ).finalize()
            r = httpx.get(
                "https://www.courtlistener.com/api/rest/v4/search/",
                params={"q": q_clean, "page_size": min(20, clamped)},
                headers={**_UA, "Authorization": f"Token {cl_key}"},
                timeout=15.0,
            )
            r.raise_for_status()
            raw = r.json()
            page = SearchPage(raw, "results", clamped, total=raw.get("count"))
            items, citations, md_lines = [], [], [f"# CourtListener Legal Search: {q_clean}", ""]
            for row in page.rows:
                path = row.get("absolute_url")
                if isinstance(path, str) and path.startswith("/") and not path.startswith("//"):
                    path = "https://www.courtlistener.com" + path
                full_url = web_link(path)
                name = page.label(row.get("caseName") or row.get("case_name"), full_url)
                if not name:
                    continue
                case = _clean(name)
                court = _clean(row.get("court") or row.get("court_id"))
                filed = _clean(row.get("dateFiled") or row.get("date_filed"))[:10]
                rec = {"case_name": case, "court": court, "date_filed": filed, "docket_number": _clean(row.get("docketNumber")), "url": full_url}
                items.append(rec)
                if full_url:
                    citations.append(Citation(url=full_url, title=f"{case} ({court}, {filed})", fetched_at=now))
                md_lines.append(f"- [{filed}] {case} ({court}) — {full_url}")
            return Envelope.success(
                src, "courtlistener_v4", started=t0, fetched_at=now,
                citations=citations,
                data={"dataset": ds, "query": q_clean, **page.summary(items, md_lines)},
                markdown="\n".join(md_lines),
            ).finalize()

        # uk_companies_house
        if not q_clean:
            return Envelope(ok=False, source=src, stage="param_error", error="uk_companies_house requires a non-empty query").finalize()
        if not ukch_key:
            return Envelope(
                ok=False,
                source=src,
                stage="not_configured",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error="UK_COMPANIES_HOUSE_API_KEY not configured. Get a free key at https://developer.company-information.service.gov.uk/ and set UK_COMPANIES_HOUSE_API_KEY in env or RGW_ENV_FILE.",
            ).finalize()
        basic = "Basic " + base64.b64encode(f"{ukch_key}:".encode()).decode()
        r = httpx.get(
            "https://api.company-information.service.gov.uk/search/companies",
            params={"q": q_clean, "items_per_page": min(25, clamped)},
            headers={**_UA, "Authorization": basic},
            timeout=15.0,
        )
        r.raise_for_status()
        raw = r.json()
        rows = records(raw, "items", required=("company_number", "title"))[:clamped]
        items, citations, md_lines = [], [], [f"# UK Companies House: {q_clean}", ""]
        for row in rows:
            num = _clean(row.get("company_number"))
            title = _clean(row.get("title"))
            status = _clean(row.get("company_status"))
            ctype = _clean(row.get("company_type"))
            created = _clean(row.get("date_of_creation"))
            addr = _clean(row.get("address_snippet"))
            url = f"https://find-and-update.company-information.service.gov.uk/company/{num}" if num else "https://find-and-update.company-information.service.gov.uk/"
            rec = {"company_number": num, "title": title, "status": status, "type": ctype, "created": created, "address": addr, "url": url}
            items.append(rec)
            citations.append(Citation(url=url, title=f"{title} ({num}, {status})", fetched_at=now, snippet=addr[:180]))
            md_lines.append(f"- {title} (#{num}, {status}, {ctype}, inc. {created}) — {url}")
        return Envelope.success(
            src, "uk_companies_house", started=t0, fetched_at=now,
            citations=citations,
            data={"dataset": ds, "query": q_clean, "total": raw.get("total_results"), "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source=src,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact(_clean(exc), census_key, cl_key, ukch_key),
        ).finalize()