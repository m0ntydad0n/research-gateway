"""Day 6 $0 Prototypes: DataCite, OSTI/NTRS, OSF/HAL, revision-pinned HF card, NSF<->USAspending, and alternate name-block benchmark.

Every prototype is strictly $0.00, read-only, SSRF-hardened via `safe_fetch`, and enforces
the Seat 1 & Synthesis truthfulness rules:
  - Preserve DataCite `IsCitedBy` relations without claiming dataset use.
  - Preserve missing NTRS downloads explicitly (`missing_file=True`), separate OCR from PDF.
  - Normalize duplicate DOE/OSTI contract forms (`AC05-76RL01830` == `DE-AC05-76RL01830`) without counting two grants.
  - Separate Hugging Face API license vs revision-pinned README card license vs null license.
  - Verify NSF <-> USAspending exact FAIN + UEI and flag future performance start dates without inferring spending.
  - Keep OSF/HAL withdrawal, null `primary_file`, and non-CC deposit authorization explicit.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import urllib.parse
from typing import Any, Callable

from rgw.core.models import utc_now_iso
from rgw.core.ssrf import safe_fetch
from rgw.fusion.macro_issuers import classify_artifact_role
from rgw.fusion.mini_lake import run_mini_sql

_DOI_CLEAN_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.IGNORECASE)
_DOE_CONTRACT_PREFIX_RE = re.compile(r"^(?:DE-?|DOE-?)", re.IGNORECASE)
_YAML_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)


def normalize_doi(raw: str) -> str:
    return _DOI_CLEAN_RE.sub("", (raw or "").strip()).strip()


def normalize_doe_contract(raw: str) -> str:
    """Canonicalize DOE/OSTI contract variants (e.g. DE-AC05-76RL01830, AC05-76RL01830, AC0576RL01830) into one key."""
    cleaned = _DOE_CONTRACT_PREFIX_RE.sub("", (raw or "").strip().upper())
    return re.sub(r"[^A-Z0-9]", "", cleaned)


def deduplicate_award_forms(raw_values: list[str]) -> dict[str, Any]:
    """Group duplicate raw award/contract strings under canonical normalized keys so we never count two grants."""
    groups: dict[str, list[str]] = {}
    for val in raw_values:
        v = str(val or "").strip()
        if not v:
            continue
        key = normalize_doe_contract(v)
        if not key:
            continue
        bucket = groups.setdefault(key, [])
        if v not in bucket:
            bucket.append(v)
    return {
        "raw_count": len([v for v in raw_values if str(v or "").strip()]),
        "canonical_count": len(groups),
        "duplicates_collapsed": max(0, len([v for v in raw_values if str(v or "").strip()]) - len(groups)),
        "awards": [
            {"canonical_key": k, "raw_forms": forms, "is_duplicate_representation": len(forms) > 1}
            for k, forms in groups.items()
        ],
    }


# ---------------------------------------------------------------------------
# 1. DataCite Handler (exact DOI + dataset search, preserving IsCitedBy & Dryad gate)
# ---------------------------------------------------------------------------

def fetch_datacite_doi(doi: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch a DataCite DOI record ($0), preserving typed relatedIdentifiers (e.g. IsCitedBy), rights, and host gates."""
    doi_norm = normalize_doi(doi)
    url = f"https://api.datacite.org/dois/{urllib.parse.quote(doi_norm, safe='/')}"
    now = utc_now_iso()
    resp = safe_fetch(url, headers={"Accept": "application/vnd.api+json, application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "doi": doi_norm, "observed_at": now, "error": f"HTTP {resp.status_code}"}
    payload = json.loads(resp.text)
    attr = ((payload.get("data") or {}).get("attributes")) or {}
    titles = attr.get("titles") or []
    title = titles[0].get("title") if titles and isinstance(titles[0], dict) else ""
    types_obj = attr.get("types") or {}
    rights = [
        {
            "rights": r.get("rights"),
            "rights_uri": r.get("rightsUri"),
            "rights_identifier": r.get("rightsIdentifier"),
        }
        for r in (attr.get("rightsList") or [])
        if isinstance(r, dict)
    ]
    related = [
        {
            "relation_type": rel.get("relationType"),
            "identifier": rel.get("relatedIdentifier"),
            "identifier_type": rel.get("relatedIdentifierType"),
            "resource_type": rel.get("resourceTypeGeneral"),
            "not_proof_of_use": rel.get("relationType") == "IsCitedBy",
        }
        for rel in (attr.get("relatedIdentifiers") or [])
        if isinstance(rel, dict)
    ]
    is_cited_by = [r for r in related if r["relation_type"] == "IsCitedBy"]
    landing_url = attr.get("url") or ""
    is_dryad = doi_norm.lower().startswith("10.5061/dryad.") or "datadryad.org" in landing_url.lower()
    download_gate = "dryad_bearer_401_required" if is_dryad else None
    return {
        "ok": True,
        "status": resp.status_code,
        "url": url,
        "observed_at": now,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "doi": attr.get("doi") or doi_norm,
        "title": title,
        "publisher": attr.get("publisher"),
        "publication_year": attr.get("publicationYear"),
        "version": attr.get("version"),
        "resource_type": types_obj.get("resourceTypeGeneral") or types_obj.get("resourceType"),
        "landing_url": landing_url,
        "rights": rights,
        "rights_quarantined": len(rights) == 0,
        "related_identifiers": related,
        "is_cited_by": is_cited_by,
        "download_gate": download_gate,
        "note": "IsCitedBy records a citation edge only; it is not proof of dataset reuse or empirical dependence.",
    }


# ---------------------------------------------------------------------------
# 2. OSTI (DOE) & NASA NTRS Technical-Report Handler
# ---------------------------------------------------------------------------

def fetch_osti_records(*, query: str = "", osti_id: str | None = None, rows: int = 3, timeout: float = 20.0) -> dict[str, Any]:
    """Query DOE OSTI.gov v1 API ($0), normalizing duplicate DOE contract forms and separating reports vs slides."""
    now = utc_now_iso()
    if osti_id:
        url = f"https://www.osti.gov/api/v1/records/{urllib.parse.quote(str(osti_id).strip())}"
    else:
        params = urllib.parse.urlencode({"search": (query or "grid").strip(), "rows": str(min(max(int(rows), 1), 10))})
        url = f"https://www.osti.gov/api/v1/records?{params}"
    resp = safe_fetch(url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "observed_at": now, "items": [], "error": f"HTTP {resp.status_code}"}
    raw = json.loads(resp.text)
    recs = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    items: list[dict[str, Any]] = []
    for r in recs:
        if not isinstance(r, dict):
            continue
        links = r.get("links") or []
        fulltext_url = next((lk.get("href") for lk in links if isinstance(lk, dict) and lk.get("rel") == "fulltext" and lk.get("href")), None)
        raw_contracts: list[str] = []
        for field in ("doe_contract_number", "contract_nos", "sponsor_org"):
            val = r.get(field)
            if isinstance(val, str) and field != "sponsor_org":
                raw_contracts.extend([x.strip() for x in re.split(r"[;,\s]+", val) if x.strip()])
            elif isinstance(val, list) and field != "sponsor_org":
                raw_contracts.extend([str(x).strip() for x in val if str(x).strip()])
        # Also extract contract identifiers from identifiers[] if present
        for ident in (r.get("identifiers") or []):
            if isinstance(ident, dict) and str(ident.get("type") or "").upper() in ("CN_DOE", "CONTRACT", "RN"):
                if str(ident.get("type") or "").upper() != "RN" and ident.get("value"):
                    raw_contracts.append(str(ident["value"]).strip())
        award_dedup = deduplicate_award_forms(raw_contracts)
        prod_type = str(r.get("product_type") or "").strip()
        title = str(r.get("title") or "").strip()
        role = "slides" if "conference" in prod_type.lower() and "presentation" in title.lower() else classify_artifact_role(url=fulltext_url or "", title=f"{prod_type} {title}")
        items.append({
            "osti_id": str(r.get("osti_id") or ""),
            "doi": r.get("doi"),
            "title": title,
            "product_type": prod_type,
            "artifact_role": role,
            "report_numbers": r.get("report_number") or r.get("report_nos"),
            "publication_date": r.get("publication_date"),
            "fulltext_url": fulltext_url,
            "missing_file": fulltext_url is None,
            "raw_contracts": raw_contracts,
            "award_dedup": award_dedup,
            "rights_note": "DOE/OSTI rights vary by contractor and document; verify per-record notice before redistribution.",
        })
    return {
        "ok": True,
        "status": resp.status_code,
        "url": url,
        "observed_at": now,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "count": len(items),
        "items": items,
    }


def fetch_ntrs_records(*, query: str = "solar", page_size: int = 3, timeout: float = 20.0) -> dict[str, Any]:
    """Query NASA NTRS citations search ($0), preserving missing downloads and separating PDF vs noisy OCR text."""
    now = utc_now_iso()
    params = urllib.parse.urlencode({"q": (query or "solar").strip(), "page.size": str(min(max(int(page_size), 1), 10))})
    url = f"https://ntrs.nasa.gov/api/citations/search?{params}"
    resp = safe_fetch(url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "observed_at": now, "items": [], "error": f"HTTP {resp.status_code}"}
    payload = json.loads(resp.text)
    results = payload.get("results") or []
    items: list[dict[str, Any]] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        dls = r.get("downloads") or []
        pdf_urls: list[str] = []
        ocr_urls: list[str] = []
        for d in dls:
            if not isinstance(d, dict):
                continue
            links = d.get("links") or {}
            if links.get("pdf"):
                pdf_urls.append(urllib.parse.urljoin("https://ntrs.nasa.gov", str(links["pdf"])))
            if links.get("fulltext"):
                ocr_urls.append(urllib.parse.urljoin("https://ntrs.nasa.gov", str(links["fulltext"])))
        cp = r.get("copyright") or {}
        missing_file = len(pdf_urls) == 0 and len(ocr_urls) == 0
        items.append({
            "ntrs_id": str(r.get("id") or ""),
            "title": r.get("title") or "",
            "sti_type": r.get("stiType") or "",
            "distribution": r.get("distribution") or "",
            "copyright_determination": cp.get("determinationType"),
            "pdf_urls": pdf_urls,
            "ocr_text_urls": ocr_urls,
            "ocr_note": "NTRS fulltext is automated OCR (lead only; verify figures/tables against PDF)." if ocr_urls else None,
            "missing_file": missing_file,
            "file_unavailable_reason": "no_downloads_attached" if missing_file else None,
        })
    return {
        "ok": True,
        "status": resp.status_code,
        "url": url,
        "observed_at": now,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "count": len(items),
        "items": items,
    }


# ---------------------------------------------------------------------------
# 3. OSF Preprints & HAL (for uncovered cases only) + Revision-pinned HF Card
# ---------------------------------------------------------------------------

def fetch_osf_preprints(*, provider: str = "socarxiv", limit: int = 2, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch OSF Preprints provider items ($0), following primary_file -> download and preserving null/withdrawn flags."""
    now = utc_now_iso()
    prov = (provider or "socarxiv").strip().lower()
    url = f"https://api.osf.io/v2/providers/preprints/{urllib.parse.quote(prov)}/preprints/?page%5Bsize%5D={min(max(int(limit), 1), 10)}"
    resp = safe_fetch(url, headers={"Accept": "application/vnd.api+json, application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "provider": prov, "observed_at": now, "items": [], "error": f"HTTP {resp.status_code}"}
    payload = json.loads(resp.text)
    items: list[dict[str, Any]] = []
    for rec in (payload.get("data") or [])[:limit]:
        if not isinstance(rec, dict):
            continue
        attr = rec.get("attributes") or {}
        rels = rec.get("relationships") or {}
        pf_rel = (rels.get("primary_file") or {}).get("links") or {}
        pf_href = ((pf_rel.get("related") or {}).get("href")) if isinstance(pf_rel.get("related"), dict) else None
        download_url = None
        primary_file_missing = pf_href is None
        if pf_href:
            pf_resp = safe_fetch(pf_href, headers={"Accept": "application/vnd.api+json, application/json"}, timeout=timeout, max_bytes=2 * 1024 * 1024)
            if pf_resp.status_code == 200:
                pf_data = (json.loads(pf_resp.text).get("data")) or {}
                download_url = ((pf_data.get("links") or {}).get("download"))
                if not download_url:
                    primary_file_missing = True
            else:
                primary_file_missing = True
        items.append({
            "osf_id": rec.get("id"),
            "provider": prov,
            "title": attr.get("title") or "",
            "doi": attr.get("doi"),
            "version": attr.get("version"),
            "date_published": attr.get("date_published"),
            "is_withdrawn": bool(attr.get("is_withdrawn")),
            "withdrawal_justification": attr.get("withdrawal_justification"),
            "download_url": download_url,
            "primary_file_missing": primary_file_missing,
            "landing_url": ((rec.get("links") or {}).get("html")),
        })
    return {
        "ok": True,
        "status": resp.status_code,
        "url": url,
        "provider": prov,
        "observed_at": now,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "count": len(items),
        "items": items,
    }


def fetch_hal_works(*, query: str, rows: int = 3, timeout: float = 20.0) -> dict[str, Any]:
    """Query HAL open archive ($0), returning fileMain_s while keeping deposit authorization separate from CC reuse."""
    now = utc_now_iso()
    params = urllib.parse.urlencode({
        "q": (query or "").strip(),
        "fl": "docid,halId_s,title_s,doiId_s,fileMain_s,licence_s,version_i,uri_s",
        "rows": str(min(max(int(rows), 1), 10)),
        "wt": "json",
    })
    url = f"https://api.archives-ouvertes.fr/search/?{params}"
    resp = safe_fetch(url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "observed_at": now, "items": [], "error": f"HTTP {resp.status_code}"}
    docs = ((json.loads(resp.text).get("response") or {}).get("docs")) or []
    items: list[dict[str, Any]] = []
    for d in docs:
        if not isinstance(d, dict):
            continue
        titles = d.get("title_s")
        title = titles[0] if isinstance(titles, list) and titles else str(titles or "")
        lic = d.get("licence_s")
        lic_str = lic[0] if isinstance(lic, list) and lic else (str(lic) if lic else None)
        items.append({
            "hal_id": d.get("halId_s"),
            "version": d.get("version_i"),
            "doi": d.get("doiId_s"),
            "title": title,
            "landing_url": d.get("uri_s"),
            "file_url": d.get("fileMain_s"),
            "missing_file": not bool(d.get("fileMain_s")),
            "license": lic_str,
            "deposit_authorization_not_cc": lic_str is None,
        })
    return {
        "ok": True,
        "status": resp.status_code,
        "url": url,
        "observed_at": now,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "count": len(items),
        "items": items,
    }


def fetch_hf_revision_card(
    repo_id: str,
    *,
    kind: str = "datasets",
    revision: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch revision-pinned Hugging Face metadata + README card, separating API license vs card license vs null."""
    now = utc_now_iso()
    k = (kind or "datasets").strip().lower()
    if k not in ("datasets", "models"):
        raise ValueError(f"Unsupported kind: {kind!r} (use datasets | models)")
    api_url = f"https://huggingface.co/api/{k}/{repo_id.strip()}"
    api_resp = safe_fetch(api_url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=4 * 1024 * 1024)
    if api_resp.status_code != 200:
        return {"ok": False, "status": api_resp.status_code, "url": api_url, "observed_at": now, "error": f"HTTP {api_resp.status_code}"}
    meta = json.loads(api_resp.text)
    sha = (revision or meta.get("sha") or "").strip()
    gated = bool(meta.get("gated"))
    tags = [t for t in (meta.get("tags") or []) if isinstance(t, str)]
    api_license = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
    card_data_license = (meta.get("cardData") or {}).get("license") if isinstance(meta.get("cardData"), dict) else None

    prefix = "datasets/" if k == "datasets" else ""
    card_url = f"https://huggingface.co/{prefix}{repo_id.strip()}/raw/{sha}/README.md" if sha else None
    card_license = None
    card_sha256 = None
    card_fetched = False
    if card_url:
        c_resp = safe_fetch(card_url, headers={"Accept": "text/plain, text/markdown"}, timeout=timeout, max_bytes=2 * 1024 * 1024)
        if c_resp.status_code == 200:
            card_fetched = True
            card_sha256 = hashlib.sha256(c_resp.content).hexdigest()
            fm = _YAML_FRONTMATTER_RE.match(c_resp.text)
            if fm:
                for line in fm.group(1).splitlines():
                    if line.strip().lower().startswith("license:"):
                        val = line.split(":", 1)[1].strip().strip("'\"")
                        if val:
                            card_license = val
                            break

    effective_license = card_license or (card_data_license if isinstance(card_data_license, str) else None) or api_license
    return {
        "ok": True,
        "observed_at": now,
        "repo_id": repo_id.strip(),
        "kind": k,
        "revision_sha": sha,
        "gated": gated,
        "api_url": api_url,
        "card_url": card_url,
        "card_fetched": card_fetched,
        "card_sha256": card_sha256,
        "api_license": api_license,
        "card_data_license": card_data_license,
        "card_frontmatter_license": card_license,
        "effective_license": effective_license,
        "license_quarantined": effective_license is None,
        "license_source": "card_frontmatter" if card_license else ("card_data" if card_data_license else ("api_tags" if api_license else "none_null")),
    }


# ---------------------------------------------------------------------------
# 4. NSF <-> USAspending Exact Award Crosswalk (FAIN + UEI, no future spend inferred)
# ---------------------------------------------------------------------------

def verify_nsf_usaspending_award(
    nsf_award_id: str,
    *,
    usaspending_generated_id: str | None = None,
    today: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Cross-check an NSF award against USAspending on exact FAIN + UEI; never infer future spending."""
    now = utc_now_iso()
    ref_date = today or datetime.date.today().isoformat()
    aid = str(nsf_award_id).strip()
    nsf_url = f"https://api.nsf.gov/services/v1/awards/{urllib.parse.quote(aid)}.json"
    usa_id = usaspending_generated_id or f"ASST_NON_{aid}_049"
    usa_url = f"https://api.usaspending.gov/api/v2/awards/{urllib.parse.quote(usa_id)}/"

    nsf_resp = safe_fetch(nsf_url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=2 * 1024 * 1024)
    usa_resp = safe_fetch(usa_url, headers={"Accept": "application/json"}, timeout=timeout, max_bytes=2 * 1024 * 1024)
    if nsf_resp.status_code != 200 or usa_resp.status_code != 200:
        return {
            "ok": False,
            "observed_at": now,
            "nsf_url": nsf_url,
            "usaspending_url": usa_url,
            "nsf_status": nsf_resp.status_code,
            "usaspending_status": usa_resp.status_code,
            "error": f"HTTP nsf={nsf_resp.status_code} usaspending={usa_resp.status_code}",
        }
    nsf_awards = ((json.loads(nsf_resp.text).get("response") or {}).get("award")) or []
    nsf_rec = nsf_awards[0] if nsf_awards and isinstance(nsf_awards[0], dict) else {}
    usa_rec = json.loads(usa_resp.text) if usa_resp.text else {}

    nsf_fain = str(nsf_rec.get("id") or "").strip()
    usa_fain = str(usa_rec.get("fain") or "").strip()
    nsf_uei = str(nsf_rec.get("ueiNumber") or "").strip().upper() or None
    usa_recipient = usa_rec.get("recipient") or {}
    usa_uei = str(usa_recipient.get("recipient_uei") or "").strip().upper() or None
    nsf_org = str(nsf_rec.get("awardeeName") or "").strip()
    usa_org = str(usa_recipient.get("recipient_name") or "").strip()

    # Parse start dates (NSF MM/DD/YYYY vs USAspending YYYY-MM-DD)
    usa_start = ((usa_rec.get("period_of_performance") or {}).get("start_date")) or ""
    nsf_start_raw = str(nsf_rec.get("startDate") or "").strip()
    start_iso = usa_start
    if not start_iso and re.match(r"^\d{2}/\d{2}/\d{4}$", nsf_start_raw):
        mm, dd, yyyy = nsf_start_raw.split("/")
        start_iso = f"{yyyy}-{mm}-{dd}"
    is_future_start = bool(start_iso and start_iso > ref_date)

    return {
        "ok": True,
        "observed_at": now,
        "nsf_url": nsf_url,
        "usaspending_url": usa_url,
        "nsf_sha256": hashlib.sha256(nsf_resp.content).hexdigest(),
        "usaspending_sha256": hashlib.sha256(usa_resp.content).hexdigest(),
        "fain_nsf": nsf_fain,
        "fain_usaspending": usa_fain,
        "fain_match": bool(nsf_fain and nsf_fain == usa_fain),
        "uei_nsf": nsf_uei,
        "uei_usaspending": usa_uei,
        "uei_match": bool(nsf_uei and nsf_uei == usa_uei),
        "recipient_nsf": nsf_org,
        "recipient_usaspending": usa_org,
        "period_start": start_iso,
        "future_performance_period": is_future_start,
        "future_spending_inferred": False,
        "spending_note": "Future performance start date is an award commitment only, not proof of cash outlay or completed spending." if is_future_start else "Award period started on or before reference date; verify outlays separately.",
    }


# ---------------------------------------------------------------------------
# 5. Alternate Name-Block Benchmark (Form 5500 <-> IRS EO BMF on Mini NAS)
# ---------------------------------------------------------------------------

def benchmark_alternate_name_blocks(
    *,
    sql_runner: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Benchmark baseline vs alternate blocking keys on masked-EIN Form 5500 <-> IRS EO BMF ($0, read-only Mini NAS)."""
    sql = """
    WITH f AS (
        SELECT DISTINCT
            SPONS_DFE_EIN AS ein,
            regexp_replace(upper(trim(SPONSOR_DFE_NAME)), '[^A-Z0-9]', '', 'g') AS norm_name,
            regexp_replace(
                regexp_replace(upper(trim(SPONSOR_DFE_NAME)), '\\b(INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|ASSOCIATION|ASSN|FOUNDATION|FNDN|TRUST|LLC|LLP|LTD|LIMITED|THE|OF)\\b', '', 'g'),
                '[^A-Z0-9]', '', 'g'
            ) AS core_name,
            upper(trim(SPONS_DFE_MAIL_US_STATE)) AS st,
            left(regexp_replace(COALESCE(SPONS_DFE_MAIL_US_ZIP, ''), '[^0-9]', '', 'g'), 5) AS zip5,
            split_part(regexp_replace(upper(trim(SPONSOR_DFE_NAME)), '[^A-Z0-9 ]', ' ', 'g'), ' ', 1) AS tok1
        FROM '@dol_form5500_2025.parquet'
        WHERE length(SPONS_DFE_EIN) = 9
    ),
    i AS (
        SELECT DISTINCT
            EIN AS ein,
            regexp_replace(upper(trim(NAME)), '[^A-Z0-9]', '', 'g') AS norm_name,
            regexp_replace(
                regexp_replace(upper(trim(NAME)), '\\b(INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|ASSOCIATION|ASSN|FOUNDATION|FNDN|TRUST|LLC|LLP|LTD|LIMITED|THE|OF)\\b', '', 'g'),
                '[^A-Z0-9]', '', 'g'
            ) AS core_name,
            upper(trim(STATE)) AS st,
            left(regexp_replace(COALESCE(ZIP, ''), '[^0-9]', '', 'g'), 5) AS zip5,
            split_part(regexp_replace(upper(trim(NAME)), '[^A-Z0-9 ]', ' ', 'g'), ' ', 1) AS tok1
        FROM '@irs_eo_bmf.parquet'
        WHERE length(EIN) = 9
    ),
    truth AS (SELECT COUNT(DISTINCT f.ein) AS true_overlap FROM f JOIN i USING (ein)),
    b_base AS (
        SELECT f.ein AS fe, i.ein AS ie,
               COUNT(*) OVER (PARTITION BY f.ein) AS f_deg,
               COUNT(*) OVER (PARTITION BY i.ein) AS i_deg
        FROM f JOIN i ON f.norm_name = i.norm_name AND f.st = i.st AND length(f.norm_name) >= 6
    ),
    b_core AS (
        SELECT f.ein AS fe, i.ein AS ie,
               COUNT(*) OVER (PARTITION BY f.ein) AS f_deg,
               COUNT(*) OVER (PARTITION BY i.ein) AS i_deg
        FROM f JOIN i ON f.core_name = i.core_name AND f.st = i.st AND length(f.core_name) >= 6
    ),
    b_zip_tok AS (
        SELECT f.ein AS fe, i.ein AS ie,
               COUNT(*) OVER (PARTITION BY f.ein) AS f_deg,
               COUNT(*) OVER (PARTITION BY i.ein) AS i_deg
        FROM f JOIN i ON f.zip5 = i.zip5 AND f.tok1 = i.tok1 AND length(f.zip5) = 5 AND length(f.tok1) >= 4
    ),
    b_union AS (
        SELECT DISTINCT fe, ie FROM (
            SELECT fe, ie FROM b_base
            UNION
            SELECT fe, ie FROM b_core
            UNION
            SELECT fe, ie FROM b_zip_tok
        ) u
    )
    SELECT 'baseline_norm_name_state' AS block_name,
           (SELECT true_overlap FROM truth) AS true_overlap,
           COUNT(*) AS candidate_pairs,
           COUNT(DISTINCT CASE WHEN fe = ie THEN fe END) AS block_true_hits,
           COUNTIF(f_deg = 1 AND i_deg = 1) AS reciprocal_accepted,
           COUNTIF(f_deg = 1 AND i_deg = 1 AND fe = ie) AS reciprocal_agree
    FROM b_base
    UNION ALL
    SELECT 'alt_core_name_stripped_suffix_state',
           (SELECT true_overlap FROM truth),
           COUNT(*),
           COUNT(DISTINCT CASE WHEN fe = ie THEN fe END),
           COUNTIF(f_deg = 1 AND i_deg = 1),
           COUNTIF(f_deg = 1 AND i_deg = 1 AND fe = ie)
    FROM b_core
    UNION ALL
    SELECT 'alt_zip5_first_token',
           (SELECT true_overlap FROM truth),
           COUNT(*),
           COUNT(DISTINCT CASE WHEN fe = ie THEN fe END),
           COUNTIF(f_deg = 1 AND i_deg = 1),
           COUNTIF(f_deg = 1 AND i_deg = 1 AND fe = ie)
    FROM b_zip_tok
    UNION ALL
    SELECT 'union_all_three_blocks',
           (SELECT true_overlap FROM truth),
           COUNT(*),
           COUNT(DISTINCT CASE WHEN fe = ie THEN fe END),
           NULL,
           NULL
    FROM b_union
    """
    res = run_mini_sql(sql, runner=sql_runner)
    if not res["ok"]:
        return {"ok": False, "error": res["error"], "blocks": []}
    blocks: list[dict[str, Any]] = []
    for row in res["rows"]:
        name = str(row[0])
        true_ov = int(row[1] or 0)
        cands = int(row[2] or 0)
        hits = int(row[3] or 0)
        rec_acc = int(row[4]) if row[4] is not None else None
        rec_ok = int(row[5]) if row[5] is not None else None
        blocks.append({
            "block_name": name,
            "true_overlap": true_ov,
            "candidate_pairs": cands,
            "block_true_hits": hits,
            "block_recall_ceiling_pct": round(100.0 * hits / true_ov, 2) if true_ov else 0.0,
            "reciprocal_accepted": rec_acc,
            "reciprocal_agree": rec_ok,
            "reciprocal_agreement_pct": round(100.0 * rec_ok / rec_acc, 2) if (rec_acc and rec_ok is not None) else None,
            "reciprocal_recovery_pct": round(100.0 * rec_ok / true_ov, 2) if (true_ov and rec_ok is not None) else None,
        })
    return {"ok": True, "observed_at": res["observed_at"], "content_sha256": res["content_sha256"], "blocks": blocks}
