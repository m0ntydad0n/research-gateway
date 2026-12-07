"""Tier 2 TwitterAPI.io adapters (X/Twitter read-only).

Bakes in lessons verified live Dec 7, 2026:
- Clean default UA (never curl/8.0, which triggered HTTP 503).
- 1 automatic retry with 2.5s backoff on transient HTTP 503 ($0 charged).
- Raises PaymentRequiredError on HTTP 402 so Gateway trips provider circuit immediately.
- Exact per-item billing ($0.00015/tweet, min $0.00015; $0.00018/profile).
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from rgw.adapters.search_providers import PaymentRequiredError, load_env_key
from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import redact_secrets, sanitize_text

BASE = "https://api.twitterapi.io"


def _tw_get(path: str, params: dict[str, Any], api_key: str, timeout: float = 30.0, client: httpx.Client | None = None) -> dict[str, Any]:
    c = client or httpx.Client(timeout=timeout)
    try:
        for attempt in range(2):
            r = c.get(f"{BASE}{path}", params=params, headers={"x-api-key": api_key})
            if r.status_code == 402:
                raise PaymentRequiredError("TwitterAPI.io HTTP 402: insufficient credits")
            if r.status_code == 503 and attempt == 0:
                time.sleep(2.5)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("TwitterAPI.io HTTP 503 after retry")
    finally:
        if client is None:
            c.close()


def _format_tweets(tweets: list[dict[str, Any]], heading: str, now: str) -> tuple[list[dict[str, Any]], list[Citation], str]:
    items, citations, md_lines = [], [], [heading, ""]
    for t in tweets:
        author = (t.get("author") or {}).get("userName") or "unknown"
        tid = str(t.get("id") or "")
        url = f"https://x.com/{author}/status/{tid}" if tid else ""
        text = sanitize_text((t.get("text") or "").replace("\n", " "))[0].strip()
        likes = t.get("likeCount") or 0
        rts = t.get("retweetCount") or 0
        views = t.get("viewCount") or 0
        created = t.get("createdAt") or ""
        items.append({
            "id": tid,
            "author": author,
            "likes": likes,
            "retweets": rts,
            "views": views,
            "created_at": created,
            "text": text,
            "url": url,
        })
        if url:
            citations.append(Citation(url=url, title=f"@{author} ({likes}L/{rts}RT)", fetched_at=now, snippet=text[:200]))
        md_lines.append(f"- @{author} [{likes}L/{rts}RT/{views}V]: {text[:280]} — {url}")
    return items, citations, "\n".join(md_lines)


def x_tweet_search(query: str, query_type: str = "Top", limit: int = 20, api_key: str | None = None, client: httpx.Client | None = None) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("TWITTERAPI_IO_KEY")
    if not key:
        return Envelope(ok=False, source="x.tweet.search", tier="tier2_paid", error="TWITTERAPI_IO_KEY not configured").finalize()
    try:
        raw = _tw_get("/twitter/tweet/advanced_search", {"query": query, "queryType": query_type}, key, client=client)
        upstream_tweets = raw.get("tweets") or []
        tweets = upstream_tweets[:max(1, min(int(limit), 100))]
        now = utc_now_iso()
        items, citations, md = _format_tweets(tweets, f"# X Search ({query_type}): {query}", now)
        cost = round(max(1, len(upstream_tweets)) * 0.00015, 6)
        return Envelope(
            ok=True,
            source="x.tweet.search",
            tier="tier2_paid",
            fetched_at=now,
            content_hash=sha256_text(md),
            cost_usd=cost,
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="twitterapi_io",
            citations=citations,
            data={"query": query, "query_type": query_type, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(ok=False, source="x.tweet.search", tier="tier2_paid", latency_ms=int((time.monotonic() - t0) * 1000), error=redact_secrets(str(exc), [key])).finalize()


def x_user_info(username: str, api_key: str | None = None, client: httpx.Client | None = None) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("TWITTERAPI_IO_KEY")
    if not key:
        return Envelope(ok=False, source="x.user.info", tier="tier2_paid", error="TWITTERAPI_IO_KEY not configured").finalize()
    handle = username.strip().lstrip("@")
    try:
        raw = _tw_get("/twitter/user/info", {"userName": handle}, key, client=client)
        d = raw.get("data") or raw
        now = utc_now_iso()
        bio = sanitize_text((d.get("description") or "").replace("\n", " "))[0]
        url = f"https://x.com/{handle}"
        info = {
            "username": d.get("userName") or handle,
            "name": sanitize_text(d.get("name") or "")[0],
            "followers": d.get("followers"),
            "following": d.get("following"),
            "verified": d.get("isBlueVerified") or d.get("isVerified"),
            "bio": bio,
            "url": url,
        }
        md = f"# X Profile: @{info['username']} ({info['name']})\nFollowers: {info['followers']} | Following: {info['following']} | Verified: {info['verified']}\nBio: {bio}\nURL: {url}"
        return Envelope(
            ok=True,
            source="x.user.info",
            tier="tier2_paid",
            fetched_at=now,
            content_hash=sha256_text(md),
            cost_usd=0.00018,
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="twitterapi_io",
            citations=[Citation(url=url, title=f"@{info['username']}", fetched_at=now, snippet=bio[:180])],
            data=info,
            markdown=md,
        ).finalize()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(ok=False, source="x.user.info", tier="tier2_paid", latency_ms=int((time.monotonic() - t0) * 1000), error=redact_secrets(str(exc), [key])).finalize()


def x_tweet_thread(tweet_id: str, api_key: str | None = None, client: httpx.Client | None = None) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("TWITTERAPI_IO_KEY")
    if not key:
        return Envelope(ok=False, source="x.tweet.thread", tier="tier2_paid", error="TWITTERAPI_IO_KEY not configured").finalize()
    try:
        raw = _tw_get("/twitter/tweet/thread_context", {"tweetId": str(tweet_id).strip()}, key, client=client)
        tweets = raw.get("tweets") or []
        now = utc_now_iso()
        items, citations, md = _format_tweets(tweets, f"# X Thread Context: {tweet_id}", now)
        cost = round(max(1, len(tweets)) * 0.00015, 6)
        return Envelope(
            ok=True,
            source="x.tweet.thread",
            tier="tier2_paid",
            fetched_at=now,
            content_hash=sha256_text(md),
            cost_usd=cost,
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="twitterapi_io",
            citations=citations,
            data={"tweet_id": tweet_id, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(ok=False, source="x.tweet.thread", tier="tier2_paid", latency_ms=int((time.monotonic() - t0) * 1000), error=redact_secrets(str(exc), [key])).finalize()


def x_article(tweet_id: str, api_key: str | None = None, client: httpx.Client | None = None) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("TWITTERAPI_IO_KEY")
    if not key:
        return Envelope(ok=False, source="x.article", tier="tier2_paid", error="TWITTERAPI_IO_KEY not configured").finalize()
    try:
        raw = _tw_get("/twitter/article", {"tweet_id": str(tweet_id).strip()}, key, client=client)
        art = raw.get("article") or raw
        title = sanitize_text(art.get("title") or f"X Article {tweet_id}")[0]
        blocks = art.get("contents") or []
        body = "\n\n".join(sanitize_text(str(b.get("text") or ""))[0] for b in blocks if b.get("text"))
        now = utc_now_iso()
        url = f"https://x.com/i/status/{tweet_id}"
        md = f"# {title}\nSource: {url}\n\n{body}".strip()
        return Envelope(
            ok=True,
            source="x.article",
            tier="tier2_paid",
            fetched_at=now,
            content_hash=sha256_text(md),
            cost_usd=0.001,
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="twitterapi_io",
            citations=[Citation(url=url, title=title, fetched_at=now, snippet=body[:200])],
            data={"tweet_id": tweet_id, "title": title, "chars": len(body)},
            markdown=md,
        ).finalize()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(ok=False, source="x.article", tier="tier2_paid", latency_ms=int((time.monotonic() - t0) * 1000), error=redact_secrets(str(exc), [key])).finalize()
