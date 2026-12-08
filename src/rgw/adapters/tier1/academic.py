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

from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import sanitize_text

UA = {"User-Agent": "rgw-research/0.1 (https://example.org/rgw)"}


def research_openalex(query: str, limit: int = 8) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r = httpx.get(
            "https://api.openalex.org/works",
            params={"search": query, "per-page": limit, "sort": "cited_by_count:desc"},
            headers=UA,
            timeout=15.0,
        )
        r.raise_for_status()
        works = (r.json().get("results") or [])[:limit]
        items, citations, md_lines = [], [], [f"# OpenAlex Works: {query}", ""]
        for w in works:
            title = sanitize_text(w.get("title") or "")[0]
            year = w.get("publication_year")
            cited = w.get("cited_by_count") or 0
            doi = w.get("doi") or w.get("id") or ""
            authors = [((a.get("author") or {}).get("display_name") or "") for a in (w.get("authorships") or [])[:4]]
            items.append({"title": title, "year": year, "cited_by_count": cited, "authors": authors, "doi": doi, "url": doi})
            citations.append(Citation(url=doi, title=f"{title} ({year}, {cited} citations)", fetched_at=now))
            md_lines.append(f"- ({year}, {cited} cit.) {title} — {', '.join(authors)} | {doi}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.openalex",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="openalex",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.openalex", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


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
        ns = {"a": "http://www.w3.org/2005/Atom"}
        items, citations, md_lines = [], [], [f"# arXiv Papers: {query}", ""]
        for entry in root.findall("a:entry", ns)[:limit]:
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
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="arxiv_atom",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.arxiv", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def research_pubmed(query: str, limit: int = 8) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r1 = httpx.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={"db": "pubmed", "term": query, "retmax": limit, "retmode": "json"},
            headers=UA,
            timeout=15.0,
        )
        r1.raise_for_status()
        ids = (r1.json().get("esearchresult") or {}).get("idlist") or []
        items, citations, md_lines = [], [], [f"# PubMed Search: {query}", ""]
        if ids:
            r2 = httpx.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
                params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
                headers=UA,
                timeout=15.0,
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
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="ncbi_eutils",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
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
        raw_items = ((r.json().get("message") or {}).get("items") or [])[:limit]
        items, citations, md_lines = [], [], [f"# Crossref Works: {query}", ""]
        for x in raw_items:
            tlist = x.get("title") or []
            title = sanitize_text(tlist[0] if tlist else "")[0]
            doi = x.get("DOI") or ""
            url = f"https://doi.org/{doi}" if doi else (x.get("URL") or "")
            cited = x.get("is-referenced-by-count") or 0
            issued = ((x.get("issued") or {}).get("date-parts") or [[None]])[0][0]
            items.append({"title": title, "year": issued, "cited_by_count": cited, "doi": doi, "url": url})
            citations.append(Citation(url=url, title=f"{title} ({issued})", fetched_at=now))
            md_lines.append(f"- ({issued}, {cited} cit.) {title} — {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="research.crossref",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="crossref",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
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
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="wikipedia_rest",
            citations=[Citation(url=url, title=title, fetched_at=now, snippet=extract[:220])],
            data={"title": title, "description": d.get("description"), "extract": extract, "url": url},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="research.wikipedia", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
