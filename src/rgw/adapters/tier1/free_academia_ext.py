"""Tier 1 ($0) Extended Free-Academia & Grant Crosswalk Adapters.

Adapters (4):
  - research.datacite      (DataCite REST API: exact DOI & dataset search, IsCitedBy relations, Dryad gate)
  - research.tech_reports  (DOE OSTI.gov v1 + NASA NTRS citations: contract dedup, report vs slides, missing-file & OCR flags)
  - research.preprints     (OSF Preprints & HAL open archive: primary_file/fileMain_s, withdrawal & non-CC deposit flags)
  - gov.nsf_awards         (NSF Awards API + exact USAspending FAIN/UEI crosswalk; never infers future spending)
"""
from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.ssrf import safe_fetch
from rgw.fusion.prototypes import (
    fetch_datacite_doi,
    fetch_hal_works,
    fetch_ntrs_records,
    fetch_osf_preprints,
    fetch_osti_records,
    verify_nsf_usaspending_award,
)


def research_datacite(
    doi: str | None = None,
    query: str = "",
    resource_type: str = "dataset",
    limit: int = 5,
) -> Envelope:
    """Query DataCite ($0) by exact DOI or dataset search; preserves IsCitedBy relations and host gates."""
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        if doi and doi.strip():
            rec = fetch_datacite_doi(doi.strip())
            if not rec.get("ok"):
                return Envelope(
                    ok=False,
                    source="research.datacite",
                    fetched_at=now,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage="datacite_exact_doi",
                    error=rec.get("error") or "DataCite lookup failed",
                ).finalize()
            cits = [Citation(url=rec["url"], title=rec.get("title") or rec["doi"], source="research.datacite", fetched_at=now)]
            if rec.get("landing_url"):
                cits.append(Citation(url=rec["landing_url"], title=f"Landing: {rec.get('title') or rec['doi']}", source="research.datacite", fetched_at=now))
            md_lines = [
                f"# DataCite Record: {rec.get('title') or rec['doi']}",
                f"- DOI: {rec['doi']} | Type: {rec.get('resource_type') or 'n/a'} | Publisher: {rec.get('publisher') or 'n/a'} ({rec.get('publication_year') or 'n/a'})",
                f"- Download gate: {rec.get('download_gate') or 'none'} | Rights quarantined: {rec.get('rights_quarantined')}",
                f"- IsCitedBy ({len(rec.get('is_cited_by') or [])}): " + (", ".join(x["identifier"] for x in (rec.get("is_cited_by") or [])[:8]) or "none"),
                f"- Note: {rec.get('note')}",
            ]
            return Envelope(
                ok=True,
                source="research.datacite",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="datacite_exact_doi",
                citations=cits,
                data=rec,
                markdown="\n".join(md_lines),
            ).finalize()

        q = (query or "").strip()
        if not q:
            raise ValueError("Provide either doi or query")
        capped = min(max(int(limit or 5), 1), 15)
        params = {"query": q, "page[size]": str(capped)}
        if resource_type:
            params["resource-type-id"] = resource_type.strip().lower()
        url = "https://api.datacite.org/dois?" + urllib.parse.urlencode(params)
        resp = safe_fetch(url, headers={"Accept": "application/vnd.api+json, application/json"}, timeout=20.0, max_bytes=4 * 1024 * 1024)
        if resp.status_code != 200:
            raise RuntimeError(f"DataCite search HTTP {resp.status_code}")
        raw = json.loads(resp.text)
        items: list[dict[str, Any]] = []
        cits = []
        md_lines = [f"# DataCite Search: {q} ({resource_type or 'all'})", ""]
        for row in (raw.get("data") or [])[:capped]:
            attr = row.get("attributes") or {}
            doi_val = attr.get("doi") or row.get("id") or ""
            titles = attr.get("titles") or []
            title = titles[0].get("title") if titles and isinstance(titles[0], dict) else doi_val
            rels = [r for r in (attr.get("relatedIdentifiers") or []) if isinstance(r, dict)]
            is_cited = [r.get("relatedIdentifier") for r in rels if r.get("relationType") == "IsCitedBy"]
            item_url = attr.get("url") or (f"https://doi.org/{doi_val}" if doi_val else url)
            items.append({
                "doi": doi_val,
                "title": title,
                "publisher": attr.get("publisher"),
                "publication_year": attr.get("publicationYear"),
                "resource_type": (attr.get("types") or {}).get("resourceTypeGeneral"),
                "url": item_url,
                "is_cited_by": is_cited,
            })
            cits.append(Citation(url=item_url, title=title, source="research.datacite", fetched_at=now))
            md_lines.append(f"- {title} ({attr.get('publicationYear') or 'n/a'}) — DOI `{doi_val}` | IsCitedBy={len(is_cited)}")
        return Envelope(
            ok=True,
            source="research.datacite",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="datacite_search",
            citations=cits,
            data={"query": q, "resource_type": resource_type, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.datacite", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def research_tech_reports(
    provider: str = "osti",
    query: str = "",
    osti_id: str | None = None,
    limit: int = 5,
) -> Envelope:
    """Query DOE OSTI.gov or NASA NTRS technical reports ($0) with contract dedup, slides separation & missing-file flags."""
    t0 = time.monotonic()
    now = utc_now_iso()
    prov = (provider or "osti").strip().lower()
    try:
        if prov == "osti":
            res = fetch_osti_records(query=query, osti_id=osti_id, rows=limit)
            stage = "osti_exact" if osti_id else "osti_search"
        elif prov == "ntrs":
            res = fetch_ntrs_records(query=query or "solar", page_size=limit)
            stage = "ntrs_search"
        else:
            raise ValueError(f"Unsupported provider: {provider!r} (use osti | ntrs)")
        if not res.get("ok"):
            return Envelope(ok=False, source="research.tech_reports", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), stage=stage, error=res.get("error") or "Upstream error").finalize()
        items = res.get("items") or []
        cits = [Citation(url=res["url"], title=f"{prov.upper()} technical reports", source="research.tech_reports", fetched_at=now)]
        md_lines = [f"# Technical Reports ({prov.upper()}): {osti_id or query}", ""]
        for it in items:
            if prov == "osti":
                ft = it.get("fulltext_url") or "missing"
                if it.get("fulltext_url"):
                    cits.append(Citation(url=it["fulltext_url"], title=it.get("title") or it["osti_id"], source="research.tech_reports", fetched_at=now))
                md_lines.append(f"- [{it['artifact_role']}] OSTI {it['osti_id']} ({it.get('doi') or 'no-doi'}): {it['title']} — {ft}")
            else:
                pdf0 = (it.get("pdf_urls") or [None])[0]
                if pdf0:
                    cits.append(Citation(url=pdf0, title=it.get("title") or it["ntrs_id"], source="research.tech_reports", fetched_at=now))
                md_lines.append(f"- NTRS {it['ntrs_id']} (missing_file={it['missing_file']}, dist={it.get('distribution') or 'n/a'}): {it['title']}")
        return Envelope(
            ok=True,
            source="research.tech_reports",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=cits,
            data={"provider": prov, **res},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.tech_reports", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def research_preprints(
    provider: str = "osf",
    osf_provider: str = "socarxiv",
    query: str = "",
    limit: int = 5,
) -> Envelope:
    """Query OSF Preprints (SocArXiv/PsyArXiv/MetaArXiv/EarthArXiv) or HAL open archive ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    prov = (provider or "osf").strip().lower()
    try:
        if prov == "osf":
            res = fetch_osf_preprints(provider=osf_provider, limit=limit)
            stage = f"osf_{osf_provider.lower()}"
        elif prov == "hal":
            if not (query or "").strip():
                raise ValueError("HAL search requires query")
            res = fetch_hal_works(query=query, rows=limit)
            stage = "hal_search"
        else:
            raise ValueError(f"Unsupported provider: {provider!r} (use osf | hal)")
        if not res.get("ok"):
            return Envelope(ok=False, source="research.preprints", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), stage=stage, error=res.get("error") or "Upstream error").finalize()
        items = res.get("items") or []
        cits = [Citation(url=res["url"], title=f"Preprints ({prov})", source="research.preprints", fetched_at=now)]
        md_lines = [f"# Preprints ({prov.upper()}): {osf_provider if prov == 'osf' else query}", ""]
        for it in items:
            u = it.get("download_url") or it.get("file_url") or it.get("landing_url")
            if u:
                cits.append(Citation(url=u, title=it.get("title") or "preprint", source="research.preprints", fetched_at=now))
            if prov == "osf":
                md_lines.append(f"- OSF {it.get('osf_id')} (v{it.get('version')}, withdrawn={it.get('is_withdrawn')}, missing_file={it.get('primary_file_missing')}): {it.get('title')}")
            else:
                md_lines.append(f"- HAL {it.get('hal_id')} (v{it.get('version')}, missing_file={it.get('missing_file')}, non_cc_deposit={it.get('deposit_authorization_not_cc')}): {it.get('title')}")
        return Envelope(
            ok=True,
            source="research.preprints",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=cits,
            data={"provider": prov, **res},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.preprints", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def gov_nsf_awards(
    award_id: str,
    usaspending_generated_id: str | None = None,
    verify_usaspending: bool = True,
) -> Envelope:
    """Fetch an exact NSF award ($0) and optionally cross-verify FAIN + UEI against USAspending without inferring future spend."""
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        aid = str(award_id or "").strip()
        if not aid:
            raise ValueError("award_id is required")
        if verify_usaspending:
            res = verify_nsf_usaspending_award(aid, usaspending_generated_id=usaspending_generated_id)
            if not res.get("ok"):
                return Envelope(ok=False, source="gov.nsf_awards", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), stage="nsf_usaspending_crosswalk", error=res.get("error") or "Lookup failed").finalize()
            cits = [
                Citation(url=res["nsf_url"], title=f"NSF Award {aid}", source="gov.nsf_awards", fetched_at=now),
                Citation(url=res["usaspending_url"], title=f"USAspending Award {aid}", source="gov.nsf_awards", fetched_at=now),
            ]
            md = "\n".join([
                f"# NSF <-> USAspending Award Crosswalk: {aid}",
                f"- Recipient: {res.get('recipient_nsf')} | FAIN match: {res.get('fain_match')} | UEI `{res.get('uei_nsf')}` match: {res.get('uei_match')}",
                f"- Period start: {res.get('period_start')} | Future period: {res.get('future_performance_period')} | Future spending inferred: {res.get('future_spending_inferred')}",
                f"- Note: {res.get('spending_note')}",
            ])
            return Envelope(
                ok=True,
                source="gov.nsf_awards",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="nsf_usaspending_crosswalk",
                citations=cits,
                data=res,
                markdown=md,
            ).finalize()

        nsf_url = f"https://api.nsf.gov/services/v1/awards/{urllib.parse.quote(aid)}.json"
        resp = safe_fetch(nsf_url, headers={"Accept": "application/json"}, timeout=20.0, max_bytes=2 * 1024 * 1024)
        if resp.status_code != 200:
            raise RuntimeError(f"NSF API HTTP {resp.status_code}")
        awards = ((json.loads(resp.text).get("response") or {}).get("award")) or []
        rec = awards[0] if awards else {}
        return Envelope(
            ok=True,
            source="gov.nsf_awards",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="nsf_award_only",
            citations=[Citation(url=nsf_url, title=f"NSF Award {aid}", source="gov.nsf_awards", fetched_at=now)],
            data={"award_id": aid, "award": rec, "future_spending_inferred": False},
            markdown=f"# NSF Award {aid}: {rec.get('title') or rec.get('awardeeName') or ''}",
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="gov.nsf_awards", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
