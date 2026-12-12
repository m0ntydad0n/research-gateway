"""Tier 1 ($0) Structured Knowledge, Google Web/UX Intelligence & Books adapters.

Adapters (3):
  - research.wikidata  (Wikidata Action API: entity search & structured claims/IDs — $0 no-key)
  - web.google_intel   (Google APIs: PageSpeed Insights, CrUX Core Web Vitals, Fact Check, Knowledge Graph, Books — optional GOOGLE_API_KEY)
  - books.openlibrary  (Open Library public book & author catalog search — $0 no-key)
"""
from __future__ import annotations

import re
import time
import urllib.parse
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text
from rgw.core.ssrf import validate_url_syntax

_UA = {"User-Agent": "rgw-research/0.1 (read-only knowledge adapter)", "Accept": "application/json"}
_QID_RE = re.compile(r"^Q[0-9]{1,12}$", re.I)
_GOOGLE_MODES = frozenset({"pagespeed", "crux", "factcheck", "kg", "books"})

_WIKIDATA_CLAIM_LABELS: dict[str, str] = {
    "P856": "official_website",
    "P249": "ticker",
    "P1278": "lei",
    "P5531": "sec_cik",
    "P496": "orcid",
    "P6782": "ror",
    "P298": "iso3",
    "P297": "iso2",
    "P214": "viaf",
    "P2002": "x_handle",
    "P2037": "github",
    "P571": "inception",
    "P1128": "employees",
}


def _clean(val: Any) -> str:
    return " ".join(sanitize_text(str(val or ""))[0].split())


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _redact_key(text: str, key: str | None) -> str:
    out = re.sub(r"([?&]key=)[^&\s\"'<>]+", r"\1***", text, flags=re.I)
    if key:
        out = out.replace(key, "***").replace(urllib.parse.quote(key, safe=""), "***")
    return out


def _extract_claim_value(claim: dict[str, Any]) -> str | None:
    dv = ((claim.get("mainsnak") or {}).get("datavalue") or {})
    val = dv.get("value")
    if isinstance(val, str):
        return _clean(val)
    if isinstance(val, dict):
        if "time" in val:
            return _clean(str(val["time"]).lstrip("+")[:10])
        if "amount" in val:
            return _clean(str(val["amount"]).lstrip("+"))
        if "id" in val:
            return _clean(val["id"])
    return None


def research_wikidata(
    query: str = "",
    mode: str = "search",
    qid: str = "",
    limit: int = 8,
) -> Envelope:
    """Search Wikidata entities or fetch structured claims & canonical identifiers ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "research.wikidata"
    if not isinstance(query, str) or not isinstance(mode, str) or not isinstance(qid, str):
        return Envelope(ok=False, source=src, stage="param_error", error="query, mode, and qid must be strings").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    m = mode.strip().lower()
    if m not in ("search", "entity"):
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported mode {mode!r}; expected 'search' or 'entity'").finalize()
    clamped = min(20, limit)
    q_clean = query.strip()
    qid_clean = qid.strip().upper()

    try:
        if m == "entity":
            if not _QID_RE.match(qid_clean):
                return Envelope(ok=False, source=src, stage="param_error", error=f"entity mode requires a valid Wikidata QID like 'Q7624104' (got {qid!r})").finalize()
            r = httpx.get(
                "https://www.wikidata.org/w/api.php",
                params={
                    "action": "wbgetentities",
                    "ids": qid_clean,
                    "languages": "en",
                    "props": "labels|descriptions|claims|sitelinks",
                    "format": "json",
                },
                headers=_UA,
                timeout=15.0,
            )
            r.raise_for_status()
            ent = ((r.json().get("entities") or {}).get(qid_clean)) or {}
            if not ent or ent.get("missing") is not None:
                return Envelope(ok=False, source=src, stage="not_found", error=f"Wikidata entity {qid_clean} not found").finalize()
            label = _clean(((ent.get("labels") or {}).get("en") or {}).get("value") or qid_clean)
            desc = _clean(((ent.get("descriptions") or {}).get("en") or {}).get("value") or "")
            claims_raw = ent.get("claims") or {}
            extracted: dict[str, list[str]] = {}
            for prop, field_name in _WIKIDATA_CLAIM_LABELS.items():
                vals = []
                for c in (claims_raw.get(prop) or [])[:3]:
                    v = _extract_claim_value(c)
                    if v and v not in vals:
                        vals.append(v)
                if vals:
                    extracted[field_name] = vals
            enwiki_title = ((ent.get("sitelinks") or {}).get("enwiki") or {}).get("title")
            wiki_url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(str(enwiki_title).replace(' ', '_'))}" if enwiki_title else None
            wd_url = f"https://www.wikidata.org/wiki/{qid_clean}"
            md_lines = [f"# Wikidata Entity: {label} ({qid_clean})", desc or "", f"URL: {wd_url}", ""]
            if wiki_url:
                md_lines.append(f"- wikipedia: {wiki_url}")
            for k, vlist in extracted.items():
                md_lines.append(f"- {k}: {', '.join(vlist)}")
            cits = [Citation(url=wd_url, title=f"{label} ({qid_clean})", fetched_at=now, snippet=desc[:180])]
            if wiki_url:
                cits.append(Citation(url=wiki_url, title=f"Wikipedia: {label}", fetched_at=now))
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="wikidata_entity",
                citations=cits,
                data={
                    "mode": "entity",
                    "qid": qid_clean,
                    "label": label,
                    "description": desc,
                    "url": wd_url,
                    "wikipedia_url": wiki_url,
                    "claims": extracted,
                },
                markdown="\n".join(md_lines),
            ).finalize()

        if not q_clean:
            return Envelope(ok=False, source=src, stage="param_error", error="search mode requires a non-empty query").finalize()
        r = httpx.get(
            "https://www.wikidata.org/w/api.php",
            params={"action": "wbsearchentities", "search": q_clean, "language": "en", "format": "json", "limit": clamped},
            headers=_UA,
            timeout=15.0,
        )
        r.raise_for_status()
        hits = (r.json().get("search") or [])[:clamped]
        items, citations, md_lines = [], [], [f"# Wikidata Entity Search: {q_clean}", ""]
        for h in hits:
            if not isinstance(h, dict):
                continue
            eid = _clean(h.get("id"))
            label = _clean(h.get("label"))
            desc = _clean(h.get("description"))
            url = f"https://www.wikidata.org/wiki/{eid}" if eid else ""
            rec = {"qid": eid, "label": label, "description": desc, "url": url}
            items.append(rec)
            if url:
                citations.append(Citation(url=url, title=f"{label} ({eid})", fetched_at=now, snippet=desc[:180]))
            md_lines.append(f"- {label} ({eid}): {desc} — {url}")
        return Envelope(
            ok=True,
            source=src,
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="wikidata_search",
            citations=citations,
            data={"mode": "search", "query": q_clean, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()


def web_google_intel(
    query: str = "",
    url: str = "",
    mode: str = "pagespeed",
    strategy: str = "mobile",
    limit: int = 8,
) -> Envelope:
    """Google Web/UX & Knowledge APIs: PageSpeed Insights, CrUX, Fact Check, Knowledge Graph, Books (optional GOOGLE_API_KEY)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "web.google_intel"
    if not all(isinstance(v, str) for v in (query, url, mode, strategy)):
        return Envelope(ok=False, source=src, stage="param_error", error="query, url, mode, and strategy must be strings").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    m = mode.strip().lower()
    if m not in _GOOGLE_MODES:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported mode {mode!r}; expected {', '.join(sorted(_GOOGLE_MODES))}").finalize()
    strat = strategy.strip().lower() or "mobile"
    if strat not in ("mobile", "desktop"):
        return Envelope(ok=False, source=src, stage="param_error", error="strategy must be 'mobile' or 'desktop'").finalize()

    clamped = min(20, limit)
    api_key = load_env_key("GOOGLE_API_KEY")
    q_clean = query.strip()
    u_clean = url.strip()

    if m in ("crux", "factcheck", "kg") and not api_key:
        return Envelope(
            ok=False,
            source=src,
            stage="not_configured",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=f"GOOGLE_API_KEY is required for web.google_intel mode={m!r}. Create a free key in Google Cloud Console and set GOOGLE_API_KEY in env or RGW_ENV_FILE.",
        ).finalize()

    if m in ("pagespeed", "crux"):
        if not u_clean:
            return Envelope(ok=False, source=src, stage="param_error", error=f"mode={m!r} requires a public http(s) `url`").finalize()
        try:
            validate_url_syntax(u_clean)
        except Exception as exc:
            return Envelope(ok=False, source=src, stage="param_error", error=f"Invalid url: {exc}").finalize()
    elif not q_clean:
        return Envelope(ok=False, source=src, stage="param_error", error=f"mode={m!r} requires a non-empty `query`").finalize()

    g_headers = dict(_UA)
    if api_key:
        g_headers["X-Goog-Api-Key"] = api_key

    try:
        if m == "pagespeed":
            params: list[tuple[str, str | None]] = [
                ("url", u_clean),
                ("strategy", strat),
                ("category", "performance"),
                ("category", "accessibility"),
                ("category", "best-practices"),
                ("category", "seo"),
            ]
            r = httpx.get("https://www.googleapis.com/pagespeedonline/v5/runPagespeed", params=params, headers=g_headers, timeout=30.0)
            if r.status_code == 429 and not api_key:
                return Envelope(
                    ok=False,
                    source=src,
                    stage="rate_limited",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error="PageSpeed Insights anonymous quota exhausted (HTTP 429). Set free GOOGLE_API_KEY in env or RGW_ENV_FILE.",
                ).finalize()
            r.raise_for_status()
            raw = r.json()
            cats = ((raw.get("lighthouseResult") or {}).get("categories") or {})
            scores = {
                k: round(float(v.get("score") or 0) * 100)
                for k, v in cats.items()
                if isinstance(v, dict) and v.get("score") is not None
            }
            metrics = ((raw.get("loadingExperience") or {}).get("metrics") or {})
            cwv = {
                k: {"p75": v.get("percentile"), "category": v.get("category")}
                for k, v in metrics.items()
                if isinstance(v, dict)
            }
            md_lines = [f"# PageSpeed Insights ({strat}): {u_clean}", ""]
            for k, v in scores.items():
                md_lines.append(f"- Lighthouse {k}: {v}/100")
            for k, v in cwv.items():
                md_lines.append(f"- Field {k}: p75={v['p75']} ({v['category']})")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="google_pagespeed",
                citations=[Citation(url=u_clean, title=f"PageSpeed Insights ({strat}): {u_clean}", fetched_at=now)],
                data={"mode": m, "url": u_clean, "strategy": strat, "scores": scores, "field_metrics": cwv},
                markdown="\n".join(md_lines),
            ).finalize()

        if m == "crux":
            parsed = urllib.parse.urlparse(u_clean)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            ff = "PHONE" if strat == "mobile" else "DESKTOP"
            body = {"origin": origin, "formFactor": ff}
            r = httpx.post(
                "https://chromeuxreport.googleapis.com/v1/records:queryRecord",
                json=body,
                headers={**g_headers, "Content-Type": "application/json"},
                timeout=15.0,
            )
            r.raise_for_status()
            rec = (r.json() or {}).get("record") or {}
            metrics = rec.get("metrics") or {}
            summary: dict[str, Any] = {}
            md_lines = [f"# Chrome UX Report ({ff}): {origin}", ""]
            for mk, mv in metrics.items():
                if isinstance(mv, dict):
                    p75 = (mv.get("percentiles") or {}).get("p75")
                    summary[mk] = {"p75": p75, "histogram": mv.get("histogram")}
                    md_lines.append(f"- {mk}: p75={p75}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="google_crux",
                citations=[Citation(url=origin, title=f"Chrome UX Report ({ff}): {origin}", fetched_at=now)],
                data={"mode": m, "origin": origin, "form_factor": ff, "metrics": summary},
                markdown="\n".join(md_lines),
            ).finalize()

        if m == "factcheck":
            r = httpx.get(
                "https://factchecktools.googleapis.com/v1alpha1/claims:search",
                params={"query": q_clean, "pageSize": clamped},
                headers=g_headers,
                timeout=15.0,
            )
            r.raise_for_status()
            claims = (r.json().get("claims") or [])[:clamped]
            items, citations, md_lines = [], [], [f"# Google Fact Check Claims: {q_clean}", ""]
            for c in claims:
                text = _clean(c.get("text"))
                claimant = _clean(c.get("claimant"))
                rev = (c.get("claimReview") or [{}])[0]
                pub = _clean((rev.get("publisher") or {}).get("name"))
                rating = _clean(rev.get("textualRating"))
                rurl = str(rev.get("url") or "").strip()
                rec = {"claim": text, "claimant": claimant, "publisher": pub, "rating": rating, "url": rurl}
                items.append(rec)
                if rurl:
                    citations.append(Citation(url=rurl, title=f"[{rating}] {pub}: {text[:100]}", fetched_at=now))
                md_lines.append(f"- [{rating}] {pub}: {text} (claimant: {claimant or 'n/a'}) — {rurl}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="google_factcheck",
                citations=citations,
                data={"mode": m, "query": q_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        if m == "kg":
            r = httpx.get(
                "https://kgsearch.googleapis.com/v1/entities:search",
                params={"query": q_clean, "limit": clamped},
                headers=g_headers,
                timeout=15.0,
            )
            r.raise_for_status()
            elems = (r.json().get("itemListElement") or [])[:clamped]
            items, citations, md_lines = [], [], [f"# Google Knowledge Graph: {q_clean}", ""]
            for el in elems:
                res = el.get("result") if isinstance(el, dict) else {}
                if not isinstance(res, dict):
                    continue
                name = _clean(res.get("name"))
                desc = _clean(res.get("description"))
                detail = _clean((res.get("detailedDescription") or {}).get("articleBody"))[:220]
                eurl = str(res.get("url") or (res.get("detailedDescription") or {}).get("url") or "").strip()
                types = [_clean(t) for t in (res.get("@type") or [])]
                rec = {"name": name, "types": types, "description": desc, "detail": detail, "score": el.get("resultScore"), "url": eurl}
                items.append(rec)
                if eurl:
                    citations.append(Citation(url=eurl, title=f"{name} ({desc})", fetched_at=now, snippet=detail[:180]))
                md_lines.append(f"- {name} ({desc}; {', '.join(types[:3])}) — {eurl}\n  {detail}")
            return Envelope(
                ok=True,
                source=src,
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="google_kg",
                citations=citations,
                data={"mode": m, "query": q_clean, "count": len(items), "items": items},
                markdown="\n".join(md_lines),
            ).finalize()

        # mode == 'books'
        bparams: dict[str, Any] = {"q": q_clean, "maxResults": clamped}
        r = httpx.get("https://www.googleapis.com/books/v1/volumes", params=bparams, headers=g_headers, timeout=15.0)
        if r.status_code == 429 and not api_key:
            return Envelope(
                ok=False,
                source=src,
                stage="rate_limited",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error="Google Books anonymous quota exhausted (HTTP 429). Set GOOGLE_API_KEY or use keyless books.openlibrary.",
            ).finalize()
        r.raise_for_status()
        vols = (r.json().get("items") or [])[:clamped]
        items, citations, md_lines = [], [], [f"# Google Books: {q_clean}", ""]
        for v in vols:
            info = v.get("volumeInfo") or {}
            title = _clean(info.get("title"))
            authors = [_clean(a) for a in (info.get("authors") or [])[:4]]
            pub = _clean(info.get("publishedDate"))[:10]
            burl = str(info.get("infoLink") or info.get("canonicalVolumeLink") or "").strip()
            desc = _clean(info.get("description"))[:220]
            rec = {"title": title, "authors": authors, "published": pub, "description": desc, "url": burl}
            items.append(rec)
            if burl:
                citations.append(Citation(url=burl, title=f"{title} ({', '.join(authors)})", fetched_at=now, snippet=desc[:180]))
            md_lines.append(f"- [{pub}] {title} — {', '.join(authors)} | {burl}")
        return Envelope(
            ok=True,
            source=src,
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="google_books",
            citations=citations,
            data={"mode": m, "query": q_clean, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source=src,
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact_key(_clean(exc), api_key),
        ).finalize()


def books_openlibrary(query: str, mode: str = "search", limit: int = 10) -> Envelope:
    """Search Open Library books or authors ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "books.openlibrary"
    if not isinstance(query, str) or not query.strip():
        return Envelope(ok=False, source=src, stage="param_error", error="query must be a non-empty string").finalize()
    if not isinstance(mode, str) or mode.strip().lower() not in ("search", "authors"):
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported mode {mode!r}; expected 'search' or 'authors'").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()

    q_clean = query.strip()
    m = mode.strip().lower()
    clamped = min(25, limit)

    try:
        endpoint = "https://openlibrary.org/search/authors.json" if m == "authors" else "https://openlibrary.org/search.json"
        r = httpx.get(endpoint, params={"q": q_clean, "limit": clamped}, headers=_UA, timeout=15.0)
        r.raise_for_status()
        raw = r.json()
        docs = (raw.get("docs") or [])[:clamped]
        items, citations, md_lines = [], [], [f"# Open Library {m.title()}: {q_clean}", ""]
        for d in docs:
            if not isinstance(d, dict):
                continue
            if m == "authors":
                key = _clean(d.get("key"))
                name = _clean(d.get("name"))
                top_work = _clean(d.get("top_work"))
                works = d.get("work_count")
                aurl = f"https://openlibrary.org/authors/{key}" if key else "https://openlibrary.org"
                rec = {"key": key, "name": name, "top_work": top_work, "work_count": works, "url": aurl}
                items.append(rec)
                citations.append(Citation(url=aurl, title=f"{name} ({works} works)", fetched_at=now, snippet=top_work))
                md_lines.append(f"- {name} ({works} works; top: {top_work}) — {aurl}")
            else:
                key = _clean(d.get("key"))
                title = _clean(d.get("title"))
                authors = [_clean(a) for a in (d.get("author_name") or [])[:4]]
                year = d.get("first_publish_year")
                editions = d.get("edition_count")
                burl = f"https://openlibrary.org{key}" if key.startswith("/") else "https://openlibrary.org"
                rec = {
                    "key": key,
                    "title": title,
                    "authors": authors,
                    "first_publish_year": year,
                    "edition_count": editions,
                    "url": burl,
                }
                items.append(rec)
                citations.append(Citation(url=burl, title=f"{title} ({year})", fetched_at=now, snippet=", ".join(authors)))
                md_lines.append(f"- [{year}] {title} — {', '.join(authors)} ({editions} eds) | {burl}")
        return Envelope(
            ok=True,
            source=src,
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"openlibrary_{m}",
            citations=citations,
            data={"mode": m, "query": q_clean, "total": raw.get("numFound"), "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()
