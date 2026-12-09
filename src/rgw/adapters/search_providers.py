"""Tier 2 / Free-Credit Search Provider Adapters: Exa, Brave Search API, Serper.

Each adapter:
- Reads its key silently from environment or an explicit RGW_ENV_FILE (never printed/logged).
- Sanitizes all returned titles, snippets, and text via sanitizer.sanitize_text.
- Emits the uniform rgw Envelope with citations, cost_usd, tokens_est, and content_trust.
- Signals HTTP 402 clearly so the Gateway trips the provider circuit breaker immediately.
"""
from __future__ import annotations

import os
import pathlib
import time
from typing import Any

import httpx

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import redact_secrets, sanitize_text


class PaymentRequiredError(RuntimeError):
    """Raised when an upstream search provider returns HTTP 402."""


def failure_stage(exc: Exception, default: str | None = None) -> str | None:
    """``connect_error`` when the connection never opened (never billed; the router releases the
    reservation), else ``default``."""
    return "connect_error" if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) else default


def load_env_key(name: str) -> str | None:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    configured = os.environ.get("RGW_ENV_FILE", "").strip()
    if not configured:
        return None
    env_path = pathlib.Path(configured).expanduser()
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(f"{name}="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    return None


def search_exa(
    query: str,
    *,
    limit: int = 10,
    search_type: str = "lite",
    category: str | None = None,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    start_published_date: str | None = None,
    include_highlights: bool = True,
    api_key: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("EXA_API_KEY")
    if not key:
        return Envelope(ok=False, source="search.exa", tier="tier2_paid", error="EXA_API_KEY not configured").finalize()

    unit_cost = 0.004 if search_type == "lite" else 0.007
    body: dict[str, Any] = {"query": query, "numResults": limit, "type": search_type}
    if category:
        body["category"] = category
    if include_domains:
        body["includeDomains"] = list(include_domains)
    if exclude_domains:
        body["excludeDomains"] = list(exclude_domains)
    if start_published_date:
        body["startPublishedDate"] = start_published_date
    if include_highlights:
        body["contents"] = {"highlights": {"maxCharacters": 600}}

    try:
        c = client or httpx.Client(timeout=timeout)
        try:
            resp = c.post(
                "https://api.exa.ai/search",
                headers={"x-api-key": key, "Content-Type": "application/json"},
                json=body,
            )
        finally:
            if client is None:
                c.close()
        if resp.status_code == 402:
            raise PaymentRequiredError("Exa HTTP 402: credits exhausted or budget limit reached")
        resp.raise_for_status()
        raw = resp.json()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(
            ok=False,
            source="search.exa",
            tier="tier2_paid",
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=failure_stage(exc, f"exa_{search_type}"),
            error=redact_secrets(str(exc), [key]),
        ).finalize()

    now = utc_now_iso()
    items, citations, md_lines = [], [], [f"# Exa Search ({search_type}): {query}", ""]
    inv_total = 0
    for idx, r in enumerate((raw.get("results") or [])[:limit], 1):
        url = r.get("url") or ""
        title, i1 = sanitize_text((r.get("title") or url).strip())
        hl = " ... ".join(r.get("highlights") or []) or r.get("text") or ""
        snippet, i2 = sanitize_text(hl.strip()[:500])
        inv_total += i1 + i2
        published = r.get("publishedDate") or ""
        items.append({"rank": idx, "title": title, "url": url, "snippet": snippet, "published": published})
        citations.append(Citation(url=url, title=title, fetched_at=now, snippet=snippet[:240]))
        md_lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet[:320]}")

    md = "\n".join(md_lines)
    cost = unit_cost if items else 0.0
    return Envelope(
        ok=True,
        source="search.exa",
        tier="tier2_paid",
        fetched_at=now,
        cost_usd=cost,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage=f"exa_{search_type}",
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={"query": query, "search_type": search_type, "count": len(items), "items": items},
        markdown=md,
    ).finalize()


def search_brave(
    query: str,
    *,
    limit: int = 10,
    freshness: str | None = None,
    vertical: str = "web",
    api_key: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("BRAVE_API_KEY")
    if not key:
        return Envelope(ok=False, source="search.brave", tier="tier2_paid", error="BRAVE_API_KEY not configured").finalize()

    v = (vertical or "web").strip().lower()
    endpoints = {
        "web": "https://api.search.brave.com/res/v1/web/search",
        "news": "https://api.search.brave.com/res/v1/news/search",
        "llm_context": "https://api.search.brave.com/res/v1/llm/context",
    }
    if v not in endpoints:
        return Envelope(ok=False, source="search.brave", tier="tier2_paid", error=f"Unsupported Brave vertical: {vertical!r} (use web | news | llm_context)").finalize()

    params: dict[str, Any] = {"q": query, "count": min(20, max(1, limit))}
    if freshness:
        params["freshness"] = freshness

    try:
        c = client or httpx.Client(timeout=timeout)
        try:
            resp = c.get(
                endpoints[v],
                headers={"X-Subscription-Token": key, "Accept": "application/json"},
                params=params,
            )
        finally:
            if client is None:
                c.close()
        if resp.status_code == 402:
            raise PaymentRequiredError("Brave HTTP 402: credit exhausted or usage limit exceeded")
        resp.raise_for_status()
        raw = resp.json()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(
            ok=False,
            source="search.brave",
            tier="tier2_paid",
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=failure_stage(exc, f"brave_{v}"),
            error=redact_secrets(str(exc), [key]),
        ).finalize()

    now = utc_now_iso()
    if v == "news":
        raw_results = (raw.get("results") or [])[:limit]
    elif v == "llm_context":
        raw_results = ((raw.get("grounding") or {}).get("generic") or [])[:limit]
    else:
        raw_results = ((raw.get("web") or {}).get("results") or [])[:limit]
    items, citations, md_lines = [], [], [f"# Brave Search ({v}): {query}", ""]
    inv_total = 0
    for idx, r in enumerate(raw_results, 1):
        url = r.get("url") or ""
        title, i1 = sanitize_text((r.get("title") or url).strip())
        if v == "llm_context":
            desc = " ".join(r.get("snippets") or []) if isinstance(r.get("snippets"), list) else str(r.get("snippet") or "")
            extra = ""
        else:
            extra = " ".join(r.get("extra_snippets") or [])
            desc = (r.get("description") or "").strip()
        snippet, i2 = sanitize_text((f"{desc} {extra}".strip())[:500])
        inv_total += i1 + i2
        age = r.get("age") or r.get("page_age") or ""
        items.append({"rank": idx, "title": title, "url": url, "snippet": snippet, "age": age})
        citations.append(Citation(url=url, title=title, fetched_at=now, snippet=snippet[:240]))
        md_lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet[:320]}")

    md = "\n".join(md_lines)
    return Envelope(
        ok=True,
        source="search.brave",
        tier="tier2_paid",
        fetched_at=now,
        cost_usd=0.005 if items else 0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage=f"brave_{v}",
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={"query": query, "vertical": v, "count": len(items), "items": items, "cache_policy": "ephemeral_per_brave_tos"},
        markdown=md,
    ).finalize()


_SERPER_VERTICALS: dict[str, tuple[str, int]] = {
    "search": ("organic", 1),
    "places": ("places", 1),
    "maps": ("places", 3),
    "reviews": ("reviews", 1),
    "shopping": ("shopping", 2),
    "news": ("news", 1),
    "patents": ("organic", 1),
    "scholar": ("organic", 1),
    "autocomplete": ("suggestions", 1),
}


def search_serper(
    query: str,
    *,
    limit: int = 10,
    gl: str = "us",
    hl: str = "en",
    tbs: str | None = None,
    vertical: str = "search",
    location: str | None = None,
    cid: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("SERPER_API_KEY")
    if not key:
        return Envelope(ok=False, source="search.serper", tier="tier2_paid", error="SERPER_API_KEY not configured").finalize()

    v = (vertical or "search").strip().lower()
    if v not in _SERPER_VERTICALS:
        return Envelope(ok=False, source="search.serper", tier="tier2_paid", error=f"Unsupported Serper vertical: {vertical!r}").finalize()
    res_key, default_credits = _SERPER_VERTICALS[v]

    payload: dict[str, Any] = {"gl": gl, "hl": hl}
    if v == "reviews":
        if cid:
            payload["cid"] = cid
        if query:
            payload["q"] = query
    else:
        payload["q"] = query
        if v not in ("autocomplete", "maps"):
            payload["num"] = min(20, max(1, limit))
    if location:
        payload["location"] = location
    if tbs:
        payload["tbs"] = tbs

    try:
        c = client or httpx.Client(timeout=timeout)
        try:
            resp = c.post(
                f"https://google.serper.dev/{v}",
                headers={"X-API-KEY": key, "Content-Type": "application/json"},
                json=payload,
            )
        finally:
            if client is None:
                c.close()
        if resp.status_code in (402, 403) and "credit" in resp.text.lower():
            raise PaymentRequiredError("Serper credits exhausted")
        resp.raise_for_status()
        raw = resp.json()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(
            ok=False,
            source="search.serper",
            tier="tier2_paid",
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=failure_stage(exc, f"serper_{v}"),
            error=redact_secrets(str(exc), [key]),
        ).finalize()

    now = utc_now_iso()
    rows = (raw.get(res_key) or [])[:limit]
    items, citations, md_lines = [], [], [f"# Google {v.title()} (Serper): {query or cid}", ""]
    inv_total = 0
    for idx, r in enumerate(rows, 1):
        if v == "autocomplete":
            val, i1 = sanitize_text(str(r.get("value") or r))
            inv_total += i1
            items.append({"rank": idx, "suggestion": val})
            md_lines.append(f"{idx}. {val}")
            continue
        if v in ("places", "maps"):
            title, i1 = sanitize_text((r.get("title") or "").strip())
            addr, i2 = sanitize_text((r.get("address") or "").strip())
            inv_total += i1 + i2
            url = r.get("website") or (f"https://www.google.com/maps?cid={r['cid']}" if r.get("cid") else "")
            rating = r.get("rating")
            rcnt = r.get("ratingCount")
            rec = {"rank": r.get("position", idx), "title": title, "address": addr, "rating": rating, "rating_count": rcnt, "phone": r.get("phoneNumber"), "cid": r.get("cid"), "category": r.get("category"), "url": url}
            items.append(rec)
            if url:
                citations.append(Citation(url=url, title=title, fetched_at=now, snippet=f"{addr} ({rating}* / {rcnt})"))
            md_lines.append(f"{idx}. {title} ({rating}* / {rcnt}) — {addr}" + (f" | {url}" if url else ""))
            continue
        if v == "reviews":
            user, i1 = sanitize_text((r.get("user") or {}).get("name") or "Reviewer")
            sn, i2 = sanitize_text((r.get("snippet") or "").strip()[:400])
            inv_total += i1 + i2
            items.append({"rank": idx, "author": user, "rating": r.get("rating"), "date": r.get("date") or "", "snippet": sn})
            md_lines.append(f"{idx}. {user} ({r.get('rating')}*, {r.get('date') or ''}): {sn[:280]}")
            continue
        if v == "shopping":
            title, i1 = sanitize_text((r.get("title") or "").strip())
            src, i2 = sanitize_text((r.get("source") or "").strip())
            inv_total += i1 + i2
            url = r.get("link") or ""
            price = r.get("price") or ""
            items.append({"rank": r.get("position", idx), "title": title, "price": price, "source": src, "rating": r.get("rating"), "url": url})
            if url:
                citations.append(Citation(url=url, title=f"{title} ({price} @ {src})", fetched_at=now))
            md_lines.append(f"{idx}. {title} — {price} ({src}) | {url}")
            continue
        url = r.get("link") or r.get("pdfUrl") or ""
        title, i1 = sanitize_text((r.get("title") or url).strip())
        snippet, i2 = sanitize_text((r.get("snippet") or "").strip()[:400])
        inv_total += i1 + i2
        date = r.get("date") or r.get("publicationDate") or str(r.get("year") or "")
        rec = {"rank": r.get("position", idx), "title": title, "url": url, "snippet": snippet, "date": date}
        if r.get("source"):
            rec["source"] = r.get("source")
        if r.get("citedBy") is not None:
            rec["cited_by"] = r.get("citedBy")
        items.append(rec)
        if url:
            citations.append(Citation(url=url, title=title, fetched_at=now, snippet=snippet[:240]))
        md_lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet[:300]}")

    paa = [sanitize_text(p.get("question", ""))[0] for p in (raw.get("peopleAlsoAsk") or [])[:5] if p.get("question")]
    kg = raw.get("knowledgeGraph")
    if paa:
        md_lines.append("\nPeople Also Ask: " + " | ".join(paa))

    md = "\n".join(md_lines)
    credits_used = raw.get("credits", default_credits)
    try:
        unit_cost = round(float(credits_used) * 0.001, 6)
    except (TypeError, ValueError):
        unit_cost = round(default_credits * 0.001, 6)
    return Envelope(
        ok=True,
        source="search.serper",
        tier="tier2_paid",
        fetched_at=now,
        cost_usd=unit_cost if items else 0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="serper_google" if v == "search" else f"serper_{v}",
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={"query": query, "vertical": v, "credits": credits_used, "count": len(items), "items": items, "people_also_ask": paa, "knowledge_graph": kg},
        markdown=md,
    ).finalize()
