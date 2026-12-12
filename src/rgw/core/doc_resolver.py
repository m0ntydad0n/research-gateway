"""Unified $0 Free-Academia Document & Rights Resolver (Gateway Fix 4).

Sits behind existing RGW adapters (OpenAlex, Crossref, PubMed/PMC Cloud S3/Europe PMC, web.read)
and keeps four layers strictly separate on every resolved work:
  1. work    — canonical IDs (doi, openalex_id, pmid, pmcid, arxiv_id), title, type, grants, retraction
  2. version — publishedVersion | acceptedVersion | submittedVersion | preprint | unknown + quarantine
  3. file    — verified $0 full-text artifact (source, url, sha256/md5, bytes, readability, preview flag)
  4. rights  — license_url, license_restriction, reuse_allowed, rights_source

Enforces $0-only execution (never paid fallback), host allow/deny policy from live probing,
SSRF + size gates via extract_url, and quarantines 200 challenge/title shells, slides/decks,
reference-entry/book proxies, and retracted works.
"""
from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlparse

from rgw.adapters.tier1.academic import (
    _classify_article_license,
    _normalize_doi,
    research_crossref,
    research_openalex,
    research_pubmed,
)
from rgw.core.cache import CacheStore
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.extract.pipeline import extract_url

_ARXIV_ID_RE = re.compile(r"^(?:arXiv:)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$", re.I)

# Verified dead / gated / ToS-restricted hosts at $0 (keep OFF with explicit route_log reasons).
DENIED_FREE_HOSTS: dict[str, str] = {
    "api.unpaywall.org": "requires_email_422",
    "unpaywall.org": "requires_email_422",
    "api.core.ac.uk": "quota_429_and_terms_restricted",
    "core.ac.uk": "quota_429_and_terms_restricted",
    "scholar.archive.org": "anti_scrape_or_timeout",
    "fatcat.wiki": "anti_scrape_or_timeout",
    "api.base-search.net": "ip_allowlist_denied",
    "base-search.net": "ip_allowlist_denied",
    "ssrn.com": "blocked_403",
    "papers.ssrn.com": "blocked_403",
    "imf.org": "blocked_403",
    "www.imf.org": "blocked_403",
    "chemrxiv.org": "blocked_403",
    "biorxiv.org": "blocked_403_429_fulltext_metadata_only",
    "www.biorxiv.org": "blocked_403_429_fulltext_metadata_only",
    "medrxiv.org": "blocked_403_429_fulltext_metadata_only",
    "www.medrxiv.org": "blocked_403_429_fulltext_metadata_only",
    "api.semanticscholar.org": "api_license_restricted_no_body_lift",
    "semanticscholar.org": "api_license_restricted_no_body_lift",
    "api.adsabs.harvard.edu": "auth_required_401",
}

# Preferred verified $0 open-access & official issuer hosts (higher priority first).
PREFERRED_FREE_HOSTS: tuple[str, ...] = (
    "pmc-oa-opendata.s3.amazonaws.com",
    "www.ebi.ac.uk",
    "pmc.ncbi.nlm.nih.gov",
    "arxiv.org",
    "osf.io",
    "hal.science",
    "aclanthology.org",
    "doaj.org",
    "zenodo.org",
    "dataverse.harvard.edu",
    "www.osti.gov",
    "osti.gov",
    "ntrs.nasa.gov",
    "www.federalreserve.gov",
    "www.newyorkfed.org",
    "fraser.stlouisfed.org",
    "www.atlantafed.org",
    "www.frbsf.org",
    "www.chicagofed.org",
    "www.bis.org",
    "openknowledge.worldbank.org",
)

US_GOV_PUBLIC_DOMAIN_HOSTS: frozenset[str] = frozenset({
    "www.federalreserve.gov",
    "fraser.stlouisfed.org",
    "www.osti.gov",
    "osti.gov",
    "ntrs.nasa.gov",
    "www.sec.gov",
    "sec.gov",
})

_SLIDE_MARKERS = (
    "slideshare.net",
    "speakerdeck.com",
    "/slides/",
    "_slides.pdf",
    "-slides.pdf",
    "presentation.pdf",
    "deck.pdf",
)

_NON_ARTICLE_TYPES = frozenset({
    "reference-entry",
    "reference-book",
    "book-chapter",
    "component",
    "dataset",
    "peer-review",
})


def check_host_policy(url: str) -> tuple[bool, str]:
    """Check whether a candidate full-text URL is allowed under the $0 free-academia policy."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "invalid_url"
    if parsed.scheme not in ("http", "https"):
        return False, f"unsupported_scheme:{parsed.scheme}"
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "missing_host"
    if host in DENIED_FREE_HOSTS:
        return False, DENIED_FREE_HOSTS[host]
    for denied, reason in DENIED_FREE_HOSTS.items():
        if host.endswith("." + denied):
            return False, reason
    low_url = url.lower()
    if any(m in low_url for m in _SLIDE_MARKERS):
        return False, "quarantined_slides_or_deck"
    return True, "allowed"


def _normalize_arxiv_id(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    m = _ARXIV_ID_RE.fullmatch(s)
    if m:
        return m.group(1)
    m2 = re.search(r"arxiv\.org/(?:abs|pdf|html)/([^/?#]+)", s, re.I)
    if m2:
        cand = m2.group(1).removesuffix(".pdf")
        if _ARXIV_ID_RE.fullmatch(cand):
            return cand
    return None


def _rank_candidate_locations(oa_work: dict[str, Any] | None, cr_work: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Build ordered candidate full-text URLs from OpenAlex locations + Crossref content links."""
    raw_cands: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(url: str | None, *, source: str, version: str | None, license_hint: str | None, is_pdf: bool) -> None:
        if not url or url in seen:
            return
        seen.add(url)
        host = (urlparse(url).hostname or "").lower()
        pref_rank = 100
        for idx, ph in enumerate(PREFERRED_FREE_HOSTS):
            if host == ph or host.endswith("." + ph):
                pref_rank = idx
                break
        ver_rank = {"publishedVersion": 0, "acceptedVersion": 1, "submittedVersion": 2}.get(version or "", 3)
        raw_cands.append({
            "url": url,
            "source": source,
            "version": version or "unknown",
            "license_hint": license_hint,
            "is_pdf": is_pdf,
            "_sort": (0 if pref_rank < 100 else 1, pref_rank, 0 if is_pdf else 1, ver_rank),
        })

    if isinstance(oa_work, dict):
        best = oa_work.get("best_oa_location")
        all_locs = ([best] if isinstance(best, dict) else []) + (oa_work.get("locations") or [])
        for loc in all_locs:
            if not isinstance(loc, dict):
                continue
            ver = loc.get("version")
            lic = loc.get("license")
            if loc.get("pdf_url"):
                _add(str(loc["pdf_url"]), source="openalex_oa_pdf", version=ver, license_hint=lic, is_pdf=True)
            if loc.get("is_oa") and loc.get("landing_page_url"):
                _add(str(loc["landing_page_url"]), source="openalex_oa_landing", version=ver, license_hint=lic, is_pdf=False)

    if isinstance(cr_work, dict):
        lic_hint = (cr_work.get("license_urls") or [None])[0]
        for lnk in (cr_work.get("content_links") or []):
            if not isinstance(lnk, dict) or not lnk.get("url"):
                continue
            ct = str(lnk.get("content_type") or "").lower()
            is_pdf = "pdf" in ct or str(lnk["url"]).lower().endswith(".pdf")
            _add(str(lnk["url"]), source="crossref_content_link", version="publishedVersion", license_hint=lic_hint, is_pdf=is_pdf)

    raw_cands.sort(key=lambda c: c["_sort"])
    for c in raw_cands:
        c.pop("_sort", None)
    return raw_cands


def _build_rights_record(
    *,
    xml_license_url: str | None,
    xml_license_text: str | None,
    xml_license_restriction: str | None,
    cr_work: dict[str, Any] | None,
    oa_work: dict[str, Any] | None,
    file_url: str | None,
) -> dict[str, Any]:
    """Keep reuse rights strictly separate from extraction and readability."""
    lic_url = xml_license_url
    lic_text = xml_license_text
    restriction = xml_license_restriction
    rights_source = "pmc_jats_xml" if xml_license_url or xml_license_text else None

    if not lic_url and isinstance(cr_work, dict) and cr_work.get("license_urls"):
        lic_url = str(cr_work["license_urls"][0])
        rights_source = "crossref_metadata"
        restriction = _classify_article_license(lic_url, None)

    if not lic_url and isinstance(oa_work, dict):
        best = oa_work.get("best_oa_location")
        oa_lic = best.get("license") if isinstance(best, dict) else None
        if oa_lic:
            lic_text = str(oa_lic)
            rights_source = "openalex_location"
            restriction = _classify_article_license(None, lic_text)

    if (not restriction or restriction in ("unknown", "unknown_not_in_pmc")) and file_url:
        host = (urlparse(file_url).hostname or "").lower()
        if host in US_GOV_PUBLIC_DOMAIN_HOSTS:
            restriction = "us_gov_public_domain"
            rights_source = rights_source or "us_gov_issuer_domain"

    restriction = restriction or "unknown"
    reuse_allowed: bool | None
    if restriction in (
        "cc_by_verify_before_redistribution",
        "cc0_verify_before_redistribution",
        "open_reuse_cc",
        "open_reuse_cc0",
        "public_domain",
        "us_gov_public_domain",
    ):
        reuse_allowed = True
    elif restriction in (
        "noncommercial_or_no_derivatives",
        "restricted_no_derivatives",
        "restricted_noncommercial",
        "all_rights_reserved",
        "restricted_publisher_xml",
    ):
        reuse_allowed = False
    else:
        reuse_allowed = None

    return {
        "license_url": lic_url,
        "license_text": lic_text,
        "license_restriction": restriction,
        "reuse_allowed": reuse_allowed,
        "rights_source": rights_source or "none_declared",
    }


def resolve_free_academic_work(
    *,
    doi: str | None = None,
    pmid: str | int | None = None,
    pmcid: str | None = None,
    arxiv_id: str | None = None,
    url: str | None = None,
    fetch_full_text: bool = True,
    max_chars: int = 24_000,
    timeout: float = 15.0,
    cache: CacheStore | None = None,
) -> Envelope:
    """Resolve a scholarly work through the $0 free-academia waterfall with strict layer separation."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "research.resolve"

    doi_norm = _normalize_doi(doi) if doi else None
    if doi and not doi_norm:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Invalid DOI: {doi!r}").finalize()
    arxiv_norm = _normalize_arxiv_id(arxiv_id) if arxiv_id else None
    if arxiv_id and not arxiv_norm:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Invalid arXiv ID: {arxiv_id!r}").finalize()
    if not any([doi_norm, pmid, pmcid, arxiv_norm, url]):
        return Envelope(
            ok=False,
            source=src,
            stage="param_error",
            error="Provide at least one exact identifier: doi, pmid, pmcid, arxiv_id, or url",
        ).finalize()

    route_log: list[dict[str, Any]] = []
    quarantine: list[dict[str, str]] = []
    citations: list[Citation] = []

    oa_work: dict[str, Any] | None = None
    cr_work: dict[str, Any] | None = None
    pm_data: dict[str, Any] | None = None

    # Step 1: Exact DOI metadata from OpenAlex + Crossref (never title-search proxy)
    if doi_norm:
        oa_env = research_openalex(doi=doi_norm)
        route_log.append({"route": "research.openalex", "mode": "exact_doi", "ok": oa_env.ok, "stage": oa_env.stage, "error": oa_env.error})
        if oa_env.ok and isinstance(oa_env.data, dict) and isinstance(oa_env.data.get("work"), dict):
            oa_work = oa_env.data["work"]
            citations.extend(oa_env.citations)

        cr_env = research_crossref(doi=doi_norm)
        route_log.append({"route": "research.crossref", "mode": "exact_doi", "ok": cr_env.ok, "stage": cr_env.stage, "error": cr_env.error})
        if cr_env.ok and isinstance(cr_env.data, dict) and isinstance(cr_env.data.get("work"), dict):
            cr_work = cr_env.data["work"]
            citations.extend(cr_env.citations)

    # Discover PMID / PMCID from exact OpenAlex record if caller only passed DOI
    eff_pmid = str(pmid).strip() if pmid is not None else (oa_work.get("pmid") if isinstance(oa_work, dict) else None)
    eff_pmcid = str(pmcid).strip().upper() if pmcid else (oa_work.get("pmcid") if isinstance(oa_work, dict) else None)

    # Work-level checks: retraction and non-article type guards
    work_type = (cr_work.get("type") if isinstance(cr_work, dict) else None) or (oa_work.get("type") if isinstance(oa_work, dict) else None)
    is_retracted = bool(
        (oa_work and oa_work.get("is_retracted"))
        or (cr_work and cr_work.get("is_retracted"))
    )
    if is_retracted:
        quarantine.append({"code": "retracted_work", "reason": "Work is marked retracted; do not treat as current evidence"})
    if work_type and str(work_type).lower() in _NON_ARTICLE_TYPES:
        quarantine.append({"code": "non_article_type", "reason": f"Work type is {work_type!r}, not a primary research article"})

    # Step 2: Biomedical full-text XML via PubMed -> PMC Cloud S3 -> Europe PMC ($0)
    file_record: dict[str, Any] = {
        "retrieved": False,
        "source": None,
        "url": None,
        "extraction_method": None,
        "readability_status": "unavailable",
        "sha256": None,
        "md5": None,
        "md5_verified": None,
        "chars": 0,
        "preview_truncated": False,
        "supplements": [],
    }
    resolved_md = ""
    version_label = "unknown"

    if fetch_full_text and (eff_pmcid or eff_pmid):
        pm_env = research_pubmed(
            pmid=eff_pmid,
            pmcid=eff_pmcid,
            timeout=timeout,
            full_body=True,
            xml_fallback=True,
        )
        route_log.append({
            "route": "research.pubmed",
            "mode": "exact_article_xml_waterfall",
            "ok": pm_env.ok,
            "stage": pm_env.stage,
            "xml_source": (pm_env.data or {}).get("xml_source") if isinstance(pm_env.data, dict) else None,
            "error": pm_env.error,
        })
        if pm_env.ok and isinstance(pm_env.data, dict):
            pm_data = pm_env.data
            citations.extend(pm_env.citations)
            if pm_data.get("body_retrieved"):
                version_label = "publishedVersion"
                file_record = {
                    "retrieved": True,
                    "source": pm_data.get("xml_source") or "ncbi_efetch",
                    "url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pm_data.get('pmcid')}/" if pm_data.get("pmcid") else None,
                    "pmc_version": pm_data.get("pmc_version"),
                    "extraction_method": "jats_xml",
                    "readability_status": "readable",
                    "sha256": pm_env.content_hash or None,
                    "md5": pm_data.get("xml_md5"),
                    "md5_verified": pm_data.get("xml_md5_verified"),
                    "chars": sum(int(s.get("full_chars") or len(s.get("text") or "")) for s in (pm_data.get("sections") or [])),
                    "paragraph_count": pm_data.get("paragraph_count"),
                    "sections_count": pm_data.get("total_sections"),
                    "preview_truncated": bool(pm_data.get("markdown_preview_truncated")),
                    "supplements": pm_data.get("supplements") or [],
                }
                resolved_md = pm_env.markdown or ""

    # Step 3: Direct arXiv / OA location / issuer URL fallback through SSRF-hardened $0 web.read
    if fetch_full_text and not file_record["retrieved"]:
        candidates: list[dict[str, Any]] = []
        if arxiv_norm:
            candidates.append({
                "url": f"https://arxiv.org/pdf/{arxiv_norm}.pdf",
                "source": "arxiv_pdf",
                "version": "preprint",
                "license_hint": None,
                "is_pdf": True,
            })
            candidates.append({
                "url": f"https://arxiv.org/abs/{arxiv_norm}",
                "source": "arxiv_abs",
                "version": "preprint",
                "license_hint": None,
                "is_pdf": False,
            })
        candidates.extend(_rank_candidate_locations(oa_work, cr_work))
        # DOE OSTI DOI (10.2172/<id>): recover direct OSTI fulltext URL for uncovered technical reports
        if doi_norm and doi_norm.lower().startswith("10.2172/"):
            osti_num = doi_norm.split("/", 1)[1].strip()
            if osti_num.isdigit():
                candidates.append({
                    "url": f"https://www.osti.gov/servlets/purl/{osti_num}",
                    "source": "osti_purl_fulltext",
                    "version": "publishedVersion",
                    "license_hint": None,
                    "is_pdf": True,
                })
        if url:
            candidates.append({"url": url, "source": "caller_url", "version": "unknown", "license_hint": None, "is_pdf": url.lower().endswith(".pdf")})

        for cand in candidates[:6]:
            c_url = str(cand["url"])
            allowed, policy_reason = check_host_policy(c_url)
            if not allowed:
                route_log.append({"route": cand["source"], "url": c_url, "ok": False, "disposition": "skipped_policy", "reason": policy_reason})
                if policy_reason == "quarantined_slides_or_deck":
                    quarantine.append({"code": "slides_not_paper", "reason": f"Rejected slide deck candidate: {c_url}"})
                continue
            ext = extract_url(c_url, cache=cache, max_chars=max_chars, allow_paid_fallback=False, timeout=timeout)
            ext_data = ext.data if isinstance(ext.data, dict) else {}
            route_log.append({
                "route": cand["source"],
                "url": c_url,
                "ok": ext.ok,
                "stage": ext.stage,
                "readability_status": ext_data.get("readability_status"),
                "quarantined": ext_data.get("quarantined"),
                "error": ext.error,
            })
            if not ext.ok:
                continue
            if ext_data.get("quarantined"):
                quarantine.append({
                    "code": str(ext_data.get("readability_status") or "quarantined_shell"),
                    "reason": f"{ext_data.get('quarantine_reason')} at {c_url}",
                })
                continue
            version_label = str(cand.get("version") or "unknown")
            file_record = {
                "retrieved": True,
                "source": cand["source"],
                "url": ext_data.get("final_url") or c_url,
                "extraction_method": ext_data.get("extraction_method") or ext.stage,
                "readability_status": ext_data.get("readability_status") or "readable",
                "sha256": ext_data.get("raw_sha256") or ext.content_hash or None,
                "content_hash": ext.content_hash or None,
                "md5": None,
                "md5_verified": None,
                "bytes": ext_data.get("raw_bytes"),
                "chars": ext_data.get("body_chars") or ext_data.get("chars") or 0,
                "preview_truncated": bool(ext_data.get("preview_truncated")),
                "raw_artifact_path": ext.raw_artifact_path,
                "supplements": [],
            }
            citations.extend(ext.citations)
            resolved_md = ext.markdown or ""
            break

    # Build separated Work, Version, File, Rights records
    title = (
        (pm_data.get("title") if isinstance(pm_data, dict) else None)
        or (cr_work.get("title") if isinstance(cr_work, dict) else None)
        or (oa_work.get("title") if isinstance(oa_work, dict) else None)
        or doi_norm
        or eff_pmcid
        or eff_pmid
        or arxiv_norm
        or url
        or ""
    )
    grants: list[dict[str, Any]] = []
    if isinstance(pm_data, dict) and pm_data.get("grants"):
        grants.extend(pm_data["grants"])
    if isinstance(oa_work, dict) and oa_work.get("grants"):
        grants.extend(oa_work["grants"])
    if isinstance(cr_work, dict) and cr_work.get("funders"):
        for f in cr_work["funders"]:
            for aw in (f.get("awards") or [None]):
                grants.append({"grant_id": aw, "agency": f.get("name"), "funder_doi": f.get("doi")})

    work_record = {
        "doi": doi_norm or (pm_data.get("doi") if isinstance(pm_data, dict) else None),
        "openalex_id": oa_work.get("openalex_id") if isinstance(oa_work, dict) else None,
        "pmid": (pm_data.get("pmid") if isinstance(pm_data, dict) else None) or eff_pmid,
        "pmcid": (pm_data.get("pmcid") if isinstance(pm_data, dict) else None) or eff_pmcid,
        "arxiv_id": arxiv_norm,
        "title": title,
        "year": (cr_work.get("year") if isinstance(cr_work, dict) else None) or (oa_work.get("year") if isinstance(oa_work, dict) else None),
        "type": work_type,
        "is_retracted": is_retracted,
        "grants": grants,
        "relations": cr_work.get("relations") if isinstance(cr_work, dict) else {},
    }

    arxiv_ver_m = re.search(r"(v\d+)$", arxiv_norm or "", re.I)
    version_record = {
        "version": version_label,
        "pmc_version": file_record.get("pmc_version"),
        "arxiv_version_pinned": arxiv_ver_m.group(1).lower() if arxiv_ver_m else None,
        "ambiguous": version_label == "unknown" and file_record["retrieved"],
        "quarantined": bool(quarantine),
    }

    rights_record = _build_rights_record(
        xml_license_url=pm_data.get("license_url") if isinstance(pm_data, dict) else None,
        xml_license_text=pm_data.get("license_text") if isinstance(pm_data, dict) else None,
        xml_license_restriction=pm_data.get("license_restriction") if isinstance(pm_data, dict) else None,
        cr_work=cr_work,
        oa_work=oa_work,
        file_url=file_record.get("url"),
    )

    ok = bool(oa_work or cr_work or pm_data or file_record["retrieved"])
    dedup_cits: list[Citation] = []
    seen_c: set[str] = set()
    for c in citations:
        if c.url and c.url not in seen_c:
            seen_c.add(c.url)
            dedup_cits.append(c)

    header = [
        f"# Resolved Work: {title}",
        f"- Work: DOI={work_record['doi'] or 'n/a'} | PMID={work_record['pmid'] or 'n/a'} | PMCID={work_record['pmcid'] or 'n/a'} | Type={work_record['type'] or 'n/a'} | Retracted={work_record['is_retracted']}",
        f"- Version: {version_record['version']} (pmc_version={version_record['pmc_version'] or 'n/a'})",
        f"- File: retrieved={file_record['retrieved']} | source={file_record['source'] or 'none'} | readability={file_record['readability_status']} | chars={file_record['chars']}",
        f"- Rights: restriction={rights_record['license_restriction']} | reuse_allowed={rights_record['reuse_allowed']} | url={rights_record['license_url'] or 'none'} ({rights_record['rights_source']})",
    ]
    if quarantine:
        header.append("- Quarantine: " + "; ".join(f"{q['code']} ({q['reason']})" for q in quarantine))
    md_body = "\n".join(header) + (f"\n\n{resolved_md}" if resolved_md else "")

    return Envelope(
        ok=ok,
        source=src,
        tier="tier1_free",
        fetched_at=now,
        cost_usd=0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="free_academia_resolver",
        citations=dedup_cits,
        data={
            "work": work_record,
            "version": version_record,
            "file": file_record,
            "rights": rights_record,
            "quarantine": quarantine,
            "route_log": route_log,
        },
        markdown=md_body,
        error=None if ok else "Could not resolve work from verified $0 sources",
    ).finalize()
