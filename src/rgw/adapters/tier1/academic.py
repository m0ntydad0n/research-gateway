"""Tier 1 ($0) Academic & Reference adapters.

Adapters (5):
  - research.openalex   (OpenAlex scholarly works + citation counts)
  - research.arxiv      (arXiv Atom API)
  - research.pubmed     (NCBI PubMed E-utilities)
  - research.crossref   (Crossref DOI & literature search)
  - research.wikipedia  (Wikipedia REST summary / opensearch)
"""
from __future__ import annotations

import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.adapters.tier1.company_finance import _is_html_response
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_markdown, sanitize_text

UA = {"User-Agent": "rgw-research/0.1 (https://example.org/rgw)"}
_ACADEMIC_XML_MAX_BYTES = 8 * 1024 * 1024
_PMID_RE = re.compile(r"^[0-9]{1,12}$")
_PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_OPENALEX_ENTITIES = frozenset({"works", "authors"})


def _redact_openalex_key(text: str, api_key: str) -> str:
    out = re.sub(r"([?&]api_key=)[^&\s\"'<>]+", r"\1***", text)
    if api_key:
        out = out.replace(api_key, "***").replace(urllib.parse.quote(api_key, safe=""), "***")
    return out


def research_openalex(query: str, limit: int = 8, entity: str = "works") -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    if not isinstance(query, str) or not query.strip():
        return Envelope(ok=False, source="research.openalex", stage="param_error", error="query must be a non-empty string").finalize()
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return Envelope(ok=False, source="research.openalex", stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    if not isinstance(entity, str) or entity.strip().lower() not in _OPENALEX_ENTITIES:
        return Envelope(
            ok=False,
            source="research.openalex",
            stage="param_error",
            error=f"Unsupported entity {entity!r}; expected 'works' or 'authors'",
        ).finalize()

    q_clean = query.strip()
    ent = entity.strip().lower()
    clamped_limit = min(50, limit)
    api_key = load_env_key("OPENALEX_API_KEY")
    params: dict[str, Any] = {"search": q_clean, "per-page": clamped_limit}
    if api_key:
        params["api_key"] = api_key
    endpoint = f"https://api.openalex.org/{ent}"

    try:
        r = httpx.get(
            endpoint,
            params=params,
            headers=UA,
            timeout=15.0,
        )
        if r.status_code == 429:
            rem_usd = r.headers.get("x-ratelimit-remaining-usd")
            lim_usd = r.headers.get("x-ratelimit-limit-usd")
            retry_after = r.headers.get("retry-after")
            if not api_key:
                msg = (
                    "OpenAlex HTTP 429: shared anonymous IP daily budget ($0.10/day) exhausted. "
                    "Get a free API key ($1/day) at https://openalex.org/settings/api and set "
                    "OPENALEX_API_KEY in your environment or RGW_ENV_FILE."
                )
            else:
                msg = (
                    "OpenAlex HTTP 429: API key daily budget or rate limit reached; "
                    "retry later or check your OpenAlex quota."
                )
            return Envelope(
                ok=False,
                source="research.openalex",
                stage="rate_limited",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error=msg,
                data={
                    "query": q_clean,
                    "entity": ent,
                    "authenticated": bool(api_key),
                    "status_code": 429,
                    "ratelimit_remaining_usd": rem_usd,
                    "ratelimit_limit_usd": lim_usd,
                    "retry_after": retry_after,
                },
            ).finalize()
        r.raise_for_status()
        raw = r.json()
        results = (raw.get("results") or [])[:clamped_limit]
        total = (raw.get("meta") or {}).get("count")

        if ent == "authors":
            items, citations, md_lines = [], [], [
                f"# OpenAlex Authors: {q_clean}",
                f"Showing {len(results)} of {total if total is not None else 'unknown'} authors (OpenAlex relevance ranking).",
                "",
            ]
            for a in results:
                if not isinstance(a, dict):
                    continue
                name = sanitize_text(str(a.get("display_name") or ""))[0]
                oa_id = str(a.get("id") or "").strip()
                orcid = str(a.get("orcid") or "").strip() or None
                url = orcid or oa_id
                works_count = int(a.get("works_count") or 0)
                cited = int(a.get("cited_by_count") or 0)
                stats = a.get("summary_stats") if isinstance(a.get("summary_stats"), dict) else {}
                h_index = stats.get("h_index")
                insts = [
                    sanitize_text(str(inst.get("display_name") or ""))[0]
                    for inst in (a.get("last_known_institutions") or [])[:3]
                    if isinstance(inst, dict) and inst.get("display_name")
                ]
                topics = [
                    sanitize_text(str(tp.get("display_name") or ""))[0]
                    for tp in (a.get("topics") or [])[:3]
                    if isinstance(tp, dict) and tp.get("display_name")
                ]
                rec = {
                    "id": oa_id,
                    "display_name": name,
                    "orcid": orcid,
                    "works_count": works_count,
                    "cited_by_count": cited,
                    "h_index": h_index,
                    "institutions": insts,
                    "topics": topics,
                    "url": url,
                }
                items.append(rec)
                h_label = f", h={h_index}" if h_index is not None else ""
                if url:
                    snippet = ", ".join(insts[:2] + topics[:2])[:200]
                    citations.append(
                        Citation(url=url, title=f"{name} ({cited} citations{h_label})", fetched_at=now, snippet=snippet)
                    )
                inst_str = ", ".join(insts) if insts else "Affiliation n/a"
                topic_str = f" — {', '.join(topics)}" if topics else ""
                md_lines.append(
                    f"- {name} ({inst_str} | {works_count} works, {cited} cit.{h_label}){topic_str} | {url}"
                )
            if not items:
                md_lines.append("- No matching OpenAlex authors found.")
            md = "\n".join(md_lines)
            return Envelope(
                ok=True,
                source="research.openalex",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="openalex_authors",
                citations=citations,
                data={"query": q_clean, "entity": "authors", "authenticated": bool(api_key), "count": len(items), "total": total, "items": items},
                markdown=md,
            ).finalize()

        items, citations, md_lines = [], [], [
            f"# OpenAlex Works: {q_clean}",
            f"Showing {len(results)} of {total if total is not None else 'unknown'} works (OpenAlex relevance ranking).",
            "",
        ]
        for w in results:
            title = sanitize_text(w.get("title") or "")[0]
            year = w.get("publication_year")
            cited = w.get("cited_by_count") or 0
            doi = w.get("doi") or w.get("id") or ""
            authors = [sanitize_text(((a.get("author") or {}).get("display_name") or ""))[0] for a in (w.get("authorships") or [])[:4]]
            items.append({"title": title, "year": year, "cited_by_count": cited, "authors": authors, "doi": doi, "url": doi})
            citations.append(Citation(url=doi, title=f"{title} ({year}, {cited} citations)", fetched_at=now))
            md_lines.append(f"- ({year}, {cited} cit.) {title} — {', '.join(authors)} | {doi}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.openalex",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="openalex",
            citations=citations,
            data={"query": q_clean, "entity": "works", "authenticated": bool(api_key), "count": len(items), "total": total, "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="research.openalex",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact_openalex_key(str(exc), api_key),
        ).finalize()


_ARXIV_FIELD_RE = re.compile(r"\b(?:ti|au|abs|co|jr|cat|rn|id|all):", re.I)


def research_arxiv(query: str, limit: int = 8) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        q_clean = query.strip()
        sq = q_clean if _ARXIV_FIELD_RE.search(q_clean) else f"all:{q_clean}"
        r = httpx.get(
            "https://export.arxiv.org/api/query",
            params={"search_query": sq, "start": 0, "max_results": limit, "sortBy": "relevance"},
            headers=UA,
            timeout=15.0,
        )
        r.raise_for_status()
        root = ET.fromstring(r.text)
        ns = {"a": "http://www.w3.org/2005/Atom", "os": "http://a9.com/-/spec/opensearch/1.1/"}
        entries = root.findall("a:entry", ns)[:limit]
        total_txt = (root.findtext("os:totalResults", "", ns) or "").strip()
        total = int(total_txt) if total_txt.isdigit() else None
        items, citations, md_lines = [], [], [f"# arXiv Papers: {query}", f"Showing {len(entries)} of {total if total is not None else 'unknown'} results (arXiv relevance).", ""]
        for entry in entries:
            title = sanitize_text(" ".join((entry.findtext("a:title", "", ns) or "").split()))[0]
            summary = sanitize_text(" ".join((entry.findtext("a:summary", "", ns) or "").split()))[0][:300]
            url = (entry.findtext("a:id", "", ns) or "").strip()
            pub = (entry.findtext("a:published", "", ns) or "")[:10]
            authors = [a.findtext("a:name", "", ns) or "" for a in entry.findall("a:author", ns)[:4]]
            items.append({"title": title, "published": pub, "authors": authors, "summary": summary, "url": url})
            citations.append(Citation(url=url, title=f"{title} ({pub})", fetched_at=now, snippet=summary[:200]))
            md_lines.append(f"- [{pub}] {title} ({', '.join(authors)}) — {url}\n  {summary[:220]}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.arxiv",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="arxiv_atom",
            citations=citations,
            data={"query": query, "count": len(items), "total": total, "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.arxiv", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def _parse_xml_strict(resp: httpx.Response, label: str) -> ET.Element:
    raw_bytes = resp.content
    if len(raw_bytes) > _ACADEMIC_XML_MAX_BYTES:
        raise ValueError(f"{label} XML exceeded {_ACADEMIC_XML_MAX_BYTES} byte safety cap")
    if _is_html_response(resp) or "[error]" in (resp.text or "").lstrip()[:250].lower():
        raise ValueError(f"{label} returned HTML or error text instead of XML (HTTP {resp.status_code})")
    if b"\x00" in raw_bytes or raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ValueError(f"{label} XML encoding rejected by XXE guard (ASCII-compatible XML required)")
    head_upper = raw_bytes.upper()
    if b"<!ENTITY" in head_upper or re.search(rb"<!DOCTYPE[^>]*\[", head_upper):
        raise ValueError(f"{label} XML rejected by XXE guard")
    root = ET.fromstring(raw_bytes)
    if root.tag.rsplit("}", 1)[-1].lower() == "html":
        raise ValueError(f"{label} returned HTML document instead of XML")
    return root


def _classify_article_license(license_url: str | None, license_text: str | None) -> str:
    blob = f"{license_url or ''} {license_text or ''}".lower()
    if not blob.strip():
        return "unspecified_verify_terms"
    if any(tok in blob for tok in ("by-nc", "noncommercial", "non-commercial", "by-nd", "no-derivatives", "noderivatives")):
        return "noncommercial_or_no_derivatives"
    if "creativecommons.org/licenses/by/" in blob or "cc by" in blob or "cc-by" in blob:
        return "cc_by_verify_before_redistribution"
    if "creativecommons.org/publicdomain/zero" in blob or "cc0" in blob:
        return "cc0_verify_before_redistribution"
    return "other_license_verify_terms"


def _safe_http_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = sanitize_text(str(url).strip())[0].strip()
    return cleaned if cleaned.startswith(("http://", "https://")) else None


def _research_pubmed_article(
    *,
    pmid: str | int | None,
    pmcid: str | None,
    timeout: float,
    t0: float,
) -> Envelope:
    if isinstance(pmid, bool):
        raise ValueError(f"Invalid pmid (expected digits): {pmid!r}")
    pid = (str(pmid).strip() if isinstance(pmid, (str, int)) else "") if pmid is not None else ""
    pmc = (pmcid.strip().upper() if isinstance(pmcid, str) else "") if pmcid is not None else ""
    if pmid is not None and (not isinstance(pmid, (str, int)) or not _PMID_RE.fullmatch(pid)):
        raise ValueError(f"Invalid pmid (expected digits): {pmid!r}")
    if pmcid is not None and (not isinstance(pmcid, str) or not _PMCID_RE.fullmatch(pmc)):
        raise ValueError(f"Invalid pmcid (expected PMC followed by digits): {pmcid!r}")
    if not pid and not pmc:
        raise ValueError("Provide pmid or pmcid for exact article retrieval")

    caller_supplied_both = bool(pid and pmc)
    now = utc_now_iso()
    title = ""
    journal = ""
    doi = ""
    abstract = ""
    pub_types: list[str] = []
    article_type: str | None = None
    citations: list[Citation] = []

    if pid:
        r_pm = httpx.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            params={"db": "pubmed", "id": pid, "retmode": "xml"},
            headers=UA,
            timeout=timeout,
        )
        r_pm.raise_for_status()
        pm_root = _parse_xml_strict(r_pm, "PubMed efetch")
        art = pm_root.find("./PubmedArticle")
        if art is None:
            raise ValueError(f"PubMed article not found for PMID {pid}")
        # Read ONLY the article's own ArticleIdList, never ReferenceList cited IDs.
        own_ids = {
            el.attrib.get("IdType"): (el.text or "").strip()
            for el in art.findall("./PubmedData/ArticleIdList/ArticleId")
            if el.attrib.get("IdType") and (el.text or "").strip()
        }
        pmid_el = art.find("./MedlineCitation/PMID")
        returned_pmid = own_ids.get("pubmed") or ((pmid_el.text or "").strip() if pmid_el is not None else "")
        if returned_pmid != pid:
            raise ValueError(f"PubMed article identity mismatch: requested {pid}, got {returned_pmid!r}")
        t_el = art.find("./MedlineCitation/Article/ArticleTitle")
        if t_el is not None:
            title = sanitize_text(" ".join("".join(t_el.itertext()).split()))[0]
        j_el = art.find("./MedlineCitation/Article/Journal/Title")
        if j_el is not None:
            journal = sanitize_text(" ".join("".join(j_el.itertext()).split()))[0]
        abs_parts = [
            " ".join("".join(a.itertext()).split())
            for a in art.findall("./MedlineCitation/Article/Abstract/AbstractText")
            if "".join(a.itertext()).strip()
        ]
        abstract = sanitize_text("\n\n".join(abs_parts))[0]
        pub_types = [
            sanitize_text((pt.text or "").strip())[0]
            for pt in art.findall("./MedlineCitation/Article/PublicationTypeList/PublicationType")
            if (pt.text or "").strip()
        ]
        doi = sanitize_text(own_ids.get("doi") or "")[0]
        own_pmc = own_ids.get("pmc", "").upper()
        if caller_supplied_both and own_pmc and own_pmc != pmc:
            raise ValueError(f"PMID/PMCID identity mismatch: PMID {pid} maps to {own_pmc}, not {pmc}")
        if not pmc and own_pmc:
            if _PMCID_RE.fullmatch(own_pmc):
                pmc = own_pmc
        pm_url = f"https://pubmed.ncbi.nlm.nih.gov/{pid}/"
        citations.append(Citation(url=pm_url, title=title or f"PMID {pid}", fetched_at=now))

    if not pmc:
        md_lines = [
            f"# PubMed Article: {title or f'PMID {pid}'}",
            f"- Identifiers: PMID {pid} | PMCID: none | DOI: {doi or 'n/a'}",
            f"- Journal: {journal or 'n/a'} | Types: {', '.join(pub_types) or 'n/a'}",
            "- Full-text status: unavailable_not_in_pmc (abstract metadata only; body not retrieved)",
        ]
        if abstract:
            md_lines.extend(["", "## Abstract", abstract])
        md, stats = sanitize_markdown("\n".join(md_lines))
        return Envelope(
            ok=True,
            source="research.pubmed",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="ncbi_pubmed_article",
            sanitizer_stats=stats,
            citations=citations,
            data={
                "pmid": pid or None,
                "pmcid": None,
                "doi": doi or None,
                "title": title,
                "journal": journal,
                "pub_types": pub_types,
                "article_type": None,
                "full_text_status": "unavailable_not_in_pmc",
                "body_retrieved": False,
                "body_truncated": False,
                "total_sections": 0,
                "sections_in_markdown": 0,
                "license_url": None,
                "license_text": None,
                "license_restriction": "unknown_not_in_pmc",
                "abstract": abstract,
                "sections": [],
            },
            markdown=md,
        ).finalize()

    # Fetch PMC JATS XML via NCBI efetch
    r_pmc = httpx.get(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
        params={"db": "pmc", "id": pmc, "retmode": "xml"},
        headers=UA,
        timeout=timeout,
    )
    r_pmc.raise_for_status()
    pmc_root = _parse_xml_strict(r_pmc, "PMC efetch")
    art_el = pmc_root.find(".//article")
    if art_el is None:
        raise ValueError(f"PMC XML did not contain an <article> element for {pmc}")
    art_meta = art_el.find("./front/article-meta")
    if art_meta is None:
        raise ValueError(f"PMC XML missing <article-meta> for {pmc}")
    meta_ids = [
        (el.attrib.get("pub-id-type") or "", (el.text or "").strip())
        for el in art_meta.findall("./article-id")
    ]
    pmc_digits = pmc[3:]
    matched_pmc = any(
        k in ("pmc", "pmcid") and v.upper() in (pmc, pmc_digits)
        for k, v in meta_ids
    )
    if not matched_pmc:
        raise ValueError(f"PMC XML identity mismatch for requested {pmc}")
    pmc_pmid = next((v for k, v in meta_ids if k == "pmid" and _PMID_RE.fullmatch(v)), "")
    if pid and (caller_supplied_both or pmc_pmid) and pmc_pmid != pid:
        raise ValueError(f"PMID/PMCID identity mismatch: {pmc} reports PMID {pmc_pmid or 'none'}, not {pid}")
    if not pid and pmc_pmid:
        pid = pmc_pmid
    if not doi:
        for k, v in meta_ids:
            if k == "doi" and v:
                doi = sanitize_text(v)[0]
                break
    raw_art_type = art_el.attrib.get("article-type")
    article_type = sanitize_text(raw_art_type)[0] if raw_art_type else None
    if not title:
        at_el = art_meta.find("./title-group/article-title")
        if at_el is not None:
            title = sanitize_text(" ".join("".join(at_el.itertext()).split()))[0]
    if not abstract:
        ab_el = art_meta.find("./abstract")
        if ab_el is not None:
            abstract = sanitize_text(" ".join("".join(ab_el.itertext()).split()))[0]

    lic_el = art_meta.find("./permissions/license")
    license_url: str | None = None
    license_text: str | None = None
    if lic_el is not None:
        href = lic_el.attrib.get("{http://www.w3.org/1999/xlink}href") or lic_el.attrib.get("href")
        license_text = sanitize_text(" ".join("".join(lic_el.itertext()).split()))[0][:600] or None
        if href:
            license_url = _safe_http_url(href)
        if not license_url and license_text:
            m_url = _URL_RE.search(license_text)
            if m_url:
                license_url = _safe_http_url(m_url.group(0).rstrip(".,;"))
    license_restriction = _classify_article_license(license_url, license_text)

    body_el = art_el.find("./body")
    sections: list[dict[str, Any]] = []
    body_truncated = False
    if body_el is not None:
        for sec in body_el:
            if sec.tag not in ("sec", "p"):
                continue
            st_el = sec.find("./title")
            st = sanitize_text(" ".join("".join(st_el.itertext()).split()))[0] if st_el is not None else "Body"
            paragraph_nodes = [sec] if sec.tag == "p" else sec.findall(".//p")
            paras = [
                " ".join("".join(p.itertext()).split())
                for p in paragraph_nodes
                if "".join(p.itertext()).strip()
            ]
            body_txt = sanitize_text("\n\n".join(paras))[0]
            if body_txt:
                sec_trunc = len(body_txt) > 2500
                if sec_trunc:
                    body_truncated = True
                sections.append({"title": st, "text": body_txt[:2500], "truncated": sec_trunc, "full_chars": len(body_txt)})
        if not sections:
            fallback_txt = sanitize_text(" ".join("".join(body_el.itertext()).split()))[0]
            if fallback_txt:
                fb_trunc = len(fallback_txt) > 4000
                if fb_trunc:
                    body_truncated = True
                sections.append({"title": "Body", "text": fallback_txt[:4000], "truncated": fb_trunc, "full_chars": len(fallback_txt)})

    body_retrieved = bool(sections)
    full_text_status = "full_text_retrieved" if body_retrieved else "restricted_publisher_xml"
    shown_sections = sections[:6]
    if len(sections) > len(shown_sections) or any(len(s["text"]) > 1800 for s in shown_sections) or len(abstract) > 1500:
        body_truncated = True
    pmc_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmc}/"
    citations.append(Citation(url=pmc_url, title=title or pmc, fetched_at=now))

    md_lines = [
        f"# PMC Article: {title or pmc}",
        f"- Identifiers: PMCID {pmc} | PMID: {pid or 'n/a'} | DOI: {doi or 'n/a'}",
        f"- Article type: {article_type or 'n/a'} | PubMed types: {', '.join(pub_types) or 'n/a'}",
        f"- Full-text status: {full_text_status} (body_retrieved={body_retrieved}, body_truncated={body_truncated})",
        f"- License: {license_restriction} | URL: {license_url or 'n/a'}",
    ]
    if license_text:
        md_lines.append(f"- License notice: {license_text[:300]}")
    if body_truncated:
        md_lines.append(
            f"- Coverage: truncated excerpt (showing {len(shown_sections)} of {len(sections)} body sections; long sections capped for compactness)."
        )
    if not body_retrieved:
        md_lines.append("- Note: publisher XML did not include article body; do not treat abstract/metadata as full text.")
    if abstract:
        md_lines.extend(["", "## Abstract", abstract[:1500]])
    for sec in shown_sections:
        md_lines.extend(["", f"## {sec['title']}", sec["text"][:1800]])
    md, stats = sanitize_markdown("\n".join(md_lines))
    return Envelope(
        ok=True,
        source="research.pubmed",
        fetched_at=now,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="ncbi_pmc_fulltext",
        sanitizer_stats=stats,
        citations=citations,
        data={
            "pmid": pid or None,
            "pmcid": pmc,
            "doi": doi or None,
            "title": title,
            "journal": journal,
            "pub_types": pub_types,
            "article_type": article_type,
            "full_text_status": full_text_status,
            "body_retrieved": body_retrieved,
            "body_truncated": body_truncated,
            "total_sections": len(sections),
            "sections_in_markdown": len(shown_sections),
            "license_url": license_url,
            "license_text": license_text,
            "license_restriction": license_restriction,
            "abstract": abstract,
            "sections": sections,
        },
        markdown=md,
    ).finalize()


def research_pubmed(
    query: str = "",
    limit: int = 8,
    pmid: str | int | None = None,
    pmcid: str | None = None,
    timeout: float = 15.0,
) -> Envelope:
    """Search PubMed (esearch+esummary) or fetch an exact article by pmid/pmcid with PMC JATS full text & license evidence ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        if pmid is not None or pmcid is not None:
            return _research_pubmed_article(pmid=pmid, pmcid=pmcid, timeout=timeout, t0=t0)
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Provide query for PubMed search, or exact pmid/pmcid for article retrieval")
        q = query.strip()
        r1 = httpx.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={"db": "pubmed", "term": q, "retmax": limit, "retmode": "json"},
            headers=UA,
            timeout=timeout,
        )
        r1.raise_for_status()
        esr = r1.json().get("esearchresult") or {}
        ids = esr.get("idlist") or []
        total = int(esr["count"]) if str(esr.get("count") or "").isdigit() else None
        items, citations, md_lines = [], [], [f"# PubMed Search: {q}", f"Showing {len(ids)} of {total if total is not None else 'unknown'} matching records.", ""]
        if ids:
            r2 = httpx.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
                params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
                headers=UA,
                timeout=timeout,
            )
            r2.raise_for_status()
            res = r2.json().get("result") or {}
            for pid in ids:
                doc = res.get(pid) or {}
                title = sanitize_text(doc.get("title") or "")[0]
                pubdate = doc.get("pubdate") or ""
                journal = doc.get("fulljournalname") or doc.get("source") or ""
                url = f"https://pubmed.ncbi.nlm.nih.gov/{pid}/"
                items.append({"pmid": pid, "title": title, "pubdate": pubdate, "journal": journal, "url": url})
                citations.append(Citation(url=url, title=f"{title} ({journal}, {pubdate})", fetched_at=now))
                md_lines.append(f"- [{pubdate}] {title} — {journal} | {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.pubmed",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="ncbi_eutils",
            citations=citations,
            data={"query": q, "count": len(items), "total": total, "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.pubmed", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def research_crossref(query: str, limit: int = 8) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r = httpx.get(
            "https://api.crossref.org/works",
            params={"query": query, "rows": limit},
            headers=UA,
            timeout=15.0,
        )
        r.raise_for_status()
        msg = r.json().get("message") or {}
        raw_items = (msg.get("items") or [])[:limit]
        total = msg.get("total-results")
        items, citations, md_lines = [], [], [f"# Crossref Works: {query}", f"Showing {len(raw_items)} of {total if total is not None else 'unknown'} works (Crossref relevance).", ""]
        for x in raw_items:
            tlist = x.get("title") or []
            title = sanitize_text(tlist[0] if tlist else "")[0]
            doi = x.get("DOI") or ""
            doc_type = sanitize_text(str(x.get("type") or ""))[0]
            url = f"https://doi.org/{doi}" if doi else (x.get("URL") or "")
            cited = x.get("is-referenced-by-count") or 0
            issued = ((x.get("issued") or {}).get("date-parts") or [[None]])[0][0]
            license_urls = list(dict.fromkeys(
                u for lic in (x.get("license") or [])
                if isinstance(lic, dict) and (u := _safe_http_url(lic.get("URL")))
            ))
            content_links = [
                {
                    "url": u,
                    "content_type": sanitize_text(str(lnk.get("content-type") or ""))[0],
                    "intended_application": sanitize_text(str(lnk.get("intended-application") or ""))[0],
                }
                for lnk in (x.get("link") or [])
                if isinstance(lnk, dict) and (u := _safe_http_url(lnk.get("URL")))
            ]
            items.append({
                "title": title,
                "type": doc_type,
                "year": issued,
                "cited_by_count": cited,
                "doi": doi,
                "url": url,
                "license_urls": license_urls,
                "content_links": content_links,
            })
            citations.append(Citation(url=url, title=f"{title} ({issued})", fetched_at=now))
            type_tag = f"[{doc_type}] " if doc_type else ""
            md_lines.append(f"- {type_tag}({issued}, {cited} cit.) {title} — {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.crossref",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="crossref",
            citations=citations,
            data={"query": query, "count": len(items), "total": total, "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.crossref", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def research_wikipedia(topic: str) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        slug = urllib.parse.quote(topic.strip().replace(" ", "_"))
        r = httpx.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}", headers=UA, timeout=15.0, follow_redirects=True)
        if r.status_code == 404:
            sr = httpx.get("https://en.wikipedia.org/w/api.php", params={"action": "opensearch", "search": topic, "limit": 1, "format": "json"}, headers=UA, timeout=10.0)
            titles = sr.json()[1] if sr.status_code == 200 else []
            if not titles:
                raise RuntimeError(f"Wikipedia page not found for {topic!r}")
            slug = urllib.parse.quote(titles[0].replace(" ", "_"))
            r = httpx.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}", headers=UA, timeout=15.0, follow_redirects=True)
        r.raise_for_status()
        d = r.json()
        title = sanitize_text(d.get("title") or topic)[0]
        extract = sanitize_text(d.get("extract") or "")[0]
        url = ((d.get("content_urls") or {}).get("desktop") or {}).get("page") or f"https://en.wikipedia.org/wiki/{slug}"
        md = f"# Wikipedia: {title}\n\n{extract}\n\nSource: {url}"
        return Envelope(
            ok=True,
            source="research.wikipedia",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="wikipedia_rest",
            citations=[Citation(url=url, title=title, fetched_at=now, snippet=extract[:220])],
            data={"title": title, "description": d.get("description"), "extract": extract, "url": url},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.wikipedia", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
