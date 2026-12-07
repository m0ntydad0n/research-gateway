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

from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import redact_secrets, sanitize_text


class PaymentRequiredError(RuntimeError):
    """Raised when an upstream search provider returns HTTP 402."""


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
    if include_highlights:
        body["contents"] = {"highlights": {"numSentences": 3}}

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
            stage=f"exa_{search_type}",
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
        content_hash=sha256_text(md),
        cost_usd=cost,
        tokens_est=estimate_tokens(md),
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
    api_key: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("BRAVE_API_KEY")
    if not key:
        return Envelope(ok=False, source="search.brave", tier="tier2_paid", error="BRAVE_API_KEY not configured").finalize()

    params: dict[str, Any] = {"q": query, "count": min(20, max(1, limit))}
    if freshness:
        params["freshness"] = freshness

    try:
        c = client or httpx.Client(timeout=timeout)
        try:
            resp = c.get(
                "https://api.search.brave.com/res/v1/web/search",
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
            stage="brave_web",
            error=redact_secrets(str(exc), [key]),
        ).finalize()

    now = utc_now_iso()
    web_results = ((raw.get("web") or {}).get("results") or [])[:limit]
    items, citations, md_lines = [], [], [f"# Brave Search: {query}", ""]
    inv_total = 0
    for idx, r in enumerate(web_results, 1):
        url = r.get("url") or ""
        title, i1 = sanitize_text((r.get("title") or url).strip())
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
        content_hash=sha256_text(md),
        cost_usd=0.005 if items else 0.0,
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="brave_web",
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={"query": query, "count": len(items), "items": items, "cache_policy": "ephemeral_per_brave_tos"},
        markdown=md,
    ).finalize()


def search_serper(
    query: str,
    *,
    limit: int = 10,
    gl: str = "us",
    hl: str = "en",
    tbs: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("SERPER_API_KEY")
    if not key:
        return Envelope(ok=False, source="search.serper", tier="tier2_paid", error="SERPER_API_KEY not configured").finalize()

    payload: dict[str, Any] = {"q": query, "num": min(10, max(1, limit)), "gl": gl, "hl": hl}
    if tbs:
        payload["tbs"] = tbs

    try:
        c = client or httpx.Client(timeout=timeout)
        try:
            resp = c.post(
                "https://google.serper.dev/search",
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
            stage="serper_google",
            error=redact_secrets(str(exc), [key]),
        ).finalize()

    now = utc_now_iso()
    organic = (raw.get("organic") or [])[:limit]
    items, citations, md_lines = [], [], [f"# Google SERP (Serper): {query}", ""]
    inv_total = 0
    for idx, r in enumerate(organic, 1):
        url = r.get("link") or ""
        title, i1 = sanitize_text((r.get("title") or url).strip())
        snippet, i2 = sanitize_text((r.get("snippet") or "").strip()[:400])
        inv_total += i1 + i2
        date = r.get("date") or ""
        items.append({"rank": r.get("position", idx), "title": title, "url": url, "snippet": snippet, "date": date})
        citations.append(Citation(url=url, title=title, fetched_at=now, snippet=snippet[:240]))
        md_lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet[:300]}")

    paa = [sanitize_text(p.get("question", ""))[0] for p in (raw.get("peopleAlsoAsk") or [])[:5] if p.get("question")]
    kg = raw.get("knowledgeGraph")
    if paa:
        md_lines.append("\nPeople Also Ask: " + " | ".join(paa))

    md = "\n".join(md_lines)
    return Envelope(
        ok=True,
        source="search.serper",
        tier="tier2_paid",
        fetched_at=now,
        content_hash=sha256_text(md),
        cost_usd=0.001 if items else 0.0,
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="serper_google",
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={"query": query, "count": len(items), "items": items, "people_also_ask": paa, "knowledge_graph": kg},
        markdown=md,
    ).finalize()
