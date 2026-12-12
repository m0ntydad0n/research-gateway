"""Tier 1 ($0) News, Web Archives, Social & Markets adapters.

Adapters (7):
  - web.wayback_cdx           (Internet Archive Wayback CDX snapshots)
  - news.gdelt                (GDELT 2.0 Global News Doc API)
  - social.youtube_transcript (YouTube clean timestamped transcripts)
  - social.reddit_public      (Reddit RSS feed search/subreddit — bypasses JSON 403)
  - social.bluesky            (Bluesky AT Protocol public AppView search)
  - crypto.defillama          (DefiLlama protocol TVL)
  - prediction.polymarket     (Polymarket Gamma public markets API)
"""
from __future__ import annotations

import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text

UA = {"User-Agent": "Mozilla/5.0 (compatible; rgw-research/0.1)"}


def web_wayback_cdx(url: str, limit: int = 15, from_year: str | None = None) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    params: dict[str, Any] = {
        "url": url,
        "output": "json",
        "fl": "timestamp,original,statuscode,mimetype",
        "filter": "statuscode:200",
        "collapse": "timestamp:6",
        "limit": -abs(limit),
    }
    if from_year:
        params["from"] = str(from_year)
    try:
        r = httpx.get("https://web.archive.org/cdx/search/cdx", params=params, headers=UA, timeout=20.0)
        r.raise_for_status()
        rows = r.json()
        items, citations, md_lines = [], [], [f"# Wayback CDX Snapshots: {url}", ""]
        for row in rows[1:limit + 1]:
            ts, orig, sc, mime = row[0], row[1], row[2], row[3]
            arch_url = f"https://web.archive.org/web/{ts}/{orig}"
            items.append({"timestamp": ts, "original": orig, "status": sc, "mime": mime, "archive_url": arch_url})
            citations.append(Citation(url=arch_url, title=f"Wayback {ts[:8]}: {orig}", fetched_at=now))
            md_lines.append(f"- {ts[:4]}-{ts[4:6]}-{ts[6:8]} | {mime} | {arch_url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="web.wayback_cdx",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="wayback_cdx",
            citations=citations,
            data={"url": url, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="web.wayback_cdx", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def news_gdelt(query: str, limit: int = 10, timespan: str = "30d") -> Envelope:
    """Global news search via GDELT 2.0 Doc API with automatic Google News RSS fallback on 429/timeout."""
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r = httpx.get(
            "https://api.gdeltproject.org/api/v2/doc/doc",
            params={"query": query, "mode": "ArtList", "maxrecords": limit, "timespan": timespan, "format": "json"},
            headers=UA,
            timeout=6.0,
        )
        if r.status_code == 200:
            arts = (r.json().get("articles") or [])[:limit]
            items, citations, md_lines = [], [], [f"# GDELT News ({timespan}): {query}", ""]
            for a in arts:
                title = sanitize_text(a.get("title") or "")[0]
                url = a.get("url") or ""
                dom = a.get("domain") or ""
                seen = (a.get("seendate") or "")[:8]
                items.append({"title": title, "domain": dom, "seendate": seen, "language": a.get("language"), "url": url})
                citations.append(Citation(url=url, title=f"{title} ({dom})", fetched_at=now))
                md_lines.append(f"- [{seen}] {title} ({dom}) — {url}")
            md = "\n".join(md_lines)
            return Envelope(
                ok=True,
                source="news.gdelt",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="gdelt_doc",
                citations=citations,
                data={"query": query, "count": len(items), "items": items},
                markdown=md,
            ).finalize()
        gdelt_error = f"HTTP {r.status_code}"
    except Exception as exc:
        gdelt_error = str(exc)[:200]

    # Fallback: Google News RSS (fast, zero-key, no 429). It only understands `when:` in
    # hours/days, so any other timespan is reported as NOT applied rather than silently dropped.
    m = re.fullmatch(r"(\d+)\s*(h|hours?|d|days?)", (timespan or "").strip().lower())
    when = f"{m.group(1)}{m.group(2)[0]}" if m else None
    rss_q = f"{query} when:{when}" if when else query
    window = f"last {when}" if when else f"timespan {timespan!r} NOT applied — any date"
    try:
        rss_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(rss_q)}&hl=en-US&gl=US&ceid=US:en"
        r2 = httpx.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12.0, follow_redirects=True)
        r2.raise_for_status()
        root = ET.fromstring(r2.text)
        items, citations, md_lines = [], [], [
            f"# News Search (Google News RSS fallback, GDELT unavailable: {gdelt_error}; {window}): {query}", ""]
        for item in root.findall("./channel/item")[:limit]:
            title = sanitize_text(item.findtext("title", "") or "")[0]
            link = (item.findtext("link", "") or "").strip()
            pub = (item.findtext("pubDate", "") or "")[:16]
            src_el = item.find("source")
            dom = src_el.text if src_el is not None and src_el.text else "news.google.com"
            items.append({"title": title, "domain": dom, "published": pub, "url": link})
            if link:
                citations.append(Citation(url=link, title=f"{title} ({dom})", fetched_at=now))
            md_lines.append(f"- [{pub}] {title} ({dom}) — {link}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="news.gdelt",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="google_news_rss",
            citations=citations,
            data={"query": query, "count": len(items), "items": items, "timespan": timespan,
                  "timespan_applied": bool(when), "fallback_reason": f"GDELT unavailable: {gdelt_error}"},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="news.gdelt", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def _extract_yt_id(video_id_or_url: str) -> str:
    s = video_id_or_url.strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", s)
    return m.group(1) if m else s


def social_youtube_transcript(video: str, lang: str = "en", max_chars: int = 20000) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    vid = _extract_yt_id(video)
    url = f"https://www.youtube.com/watch?v={vid}"
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        api = YouTubeTranscriptApi()
        fetched = api.fetch(vid, languages=[lang, "en"])
        segments = []
        lines = [f"# YouTube Transcript: {vid}", f"Source: {url}", ""]
        for seg in fetched:
            start = int(getattr(seg, "start", 0))
            text = sanitize_text(getattr(seg, "text", "").replace("\n", " "))[0].strip()
            if not text:
                continue
            mm, ss = divmod(start, 60)
            segments.append({"start_s": start, "text": text})
            lines.append(f"[{mm:02d}:{ss:02d}] {text}")
        md = "\n".join(lines)
        truncated = len(md) > max_chars
        if truncated:
            md = md[:max_chars] + f"\n\n[... truncated at {max_chars} chars; {len(segments)} segments total — raise max_chars for the rest]"
        return Envelope(
            ok=True,
            source="social.youtube_transcript",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="youtube_transcript_api",
            citations=[Citation(url=url, title=f"YouTube {vid}", fetched_at=now)],
            data={"video_id": vid, "segments_count": len(segments), "url": url, "truncated": truncated},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="social.youtube_transcript", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def social_reddit_public(query: str, subreddit: str | None = None, limit: int = 10) -> Envelope:
    """Fetch Reddit discussions via PullPush public index with Arctic Shift fallback on 429/error/empty ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    sub = subreddit.strip().removeprefix("r/") if subreddit else None
    try:
        rows: list[dict[str, Any]] = []
        stage = "pullpush_reddit"
        params: dict[str, Any] = {"size": min(25, limit), "sort": "desc", "sort_type": "score"}
        if query:
            params["q"] = query
        if sub:
            params["subreddit"] = sub
        try:
            r = httpx.get("https://api.pullpush.io/reddit/search/submission/", params=params, headers=UA, timeout=15.0)
            if r.status_code == 200:
                rows = (r.json().get("data") or [])[:limit]
        except Exception:
            rows = []
        if not rows and (sub or query):
            as_params: dict[str, Any] = {"limit": limit, "sort": "desc"}
            if sub:
                as_params["subreddit"] = sub
            if query:
                as_params["title"] = query
            r2 = httpx.get("https://arctic-shift.photon-reddit.com/api/posts/search", params=as_params, headers=UA, timeout=12.0)
            if r2.status_code == 200:
                rows = (r2.json().get("data") or [])[:limit]
                stage = "arctic_shift_reddit"
        items, citations, md_lines = [], [], [f"# Reddit Search: {query or sub}", ""]
        for p in rows:
            title = sanitize_text(p.get("title") or "")[0]
            perm = p.get("permalink") or ""
            link = f"https://www.reddit.com{perm}" if perm.startswith("/") else (p.get("full_link") or p.get("url") or "")
            sr = p.get("subreddit") or sub or ""
            score = p.get("score") or 0
            cmts = p.get("num_comments") or 0
            snippet = sanitize_text((p.get("selftext") or "").replace("\n", " "))[0][:200]
            items.append({"title": title, "subreddit": sr, "score": score, "comments": cmts, "snippet": snippet, "url": link})
            if link:
                citations.append(Citation(url=link, title=f"r/{sr} ({score}p/{cmts}c): {title}", fetched_at=now, snippet=snippet))
            md_lines.append(f"- [r/{sr} {score}p/{cmts}c] {title} — {link}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.reddit_public",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=citations,
            data={"query": query, "subreddit": sub, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="social.reddit_public", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def social_bluesky(query: str, limit: int = 10) -> Envelope:
    """Bluesky public AppView search: tries searchPosts, falls back to searchActors + getAuthorFeed if 403."""
    t0 = time.monotonic()
    now = utc_now_iso()
    q = query.strip()
    hdrs = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    try:
        items, citations, md_lines = [], [], [f"# Bluesky: {q}", ""]
        stage = "bsky_search_posts"
        fallback_reason: str | None = None
        # Direct handle/actor lookup if starts with @ or looks like a domain handle
        if q.startswith("@") or ("." in q and " " not in q):
            actor = q.lstrip("@")
            r = httpx.get("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed", params={"actor": actor, "limit": min(20, limit)}, headers=hdrs, timeout=12.0)
            r.raise_for_status()
            stage = "bsky_author_feed"
            posts = [f.get("post") or {} for f in (r.json().get("feed") or [])[:limit]]
        else:
            r = httpx.get("https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts", params={"q": q, "limit": min(25, limit)}, headers=hdrs, timeout=10.0)
            if r.status_code == 200:
                posts = (r.json().get("posts") or [])[:limit]
            else:
                # Public AppView requires auth for searchPosts; fall back to searchActors + top actor's public feed
                stage = "bsky_actors_and_feed"
                fallback_reason = (f"searchPosts HTTP {r.status_code}: post search unavailable without auth; "
                                   "showing matching accounts and the top account's recent posts (not a post search)")
                md_lines.insert(1, f"⚠ {fallback_reason}")
                ra = httpx.get("https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors", params={"q": q, "limit": min(5, limit)}, headers=hdrs, timeout=12.0)
                ra.raise_for_status()
                actors = ra.json().get("actors") or []
                posts = []
                for a in actors[:3]:
                    h = a.get("handle") or ""
                    dn = sanitize_text(a.get("displayName") or h)[0]
                    bio = sanitize_text((a.get("description") or "").replace("\n", " "))[0][:180]
                    purl = f"https://bsky.app/profile/{h}"
                    items.append({"type": "actor", "handle": h, "display_name": dn, "bio": bio, "url": purl})
                    citations.append(Citation(url=purl, title=f"@{h} ({dn})", fetched_at=now, snippet=bio))
                    md_lines.append(f"- Account @{h} ({dn}): {bio} — {purl}")
                if actors:
                    top_actor = actors[0].get("handle")
                    rf = httpx.get("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed", params={"actor": top_actor, "limit": min(5, limit)}, headers=hdrs, timeout=10.0)
                    if rf.status_code == 200:
                        posts = [f.get("post") or {} for f in (rf.json().get("feed") or [])[:5]]

        for p in posts:
            author = (p.get("author") or {}).get("handle") or ""
            rec = p.get("record") or {}
            text = sanitize_text((rec.get("text") or "").replace("\n", " "))[0][:280]
            uri = p.get("uri") or ""
            rkey = uri.split("/")[-1] if uri else ""
            url = f"https://bsky.app/profile/{author}/post/{rkey}" if author and rkey else ""
            likes = p.get("likeCount") or 0
            items.append({"type": "post", "handle": author, "likes": likes, "text": text, "created_at": rec.get("createdAt"), "url": url})
            if url:
                citations.append(Citation(url=url, title=f"@{author} ({likes}L)", fetched_at=now, snippet=text[:180]))
            md_lines.append(f"- @{author} ({likes}L): {text} — {url}")
        actor_count = sum(1 for it in items if it.get("type") == "actor")
        post_count = sum(1 for it in items if it.get("type") == "post")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.bluesky",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=citations,
            data={
                "query": q,
                "count": len(items),
                "actor_count": actor_count,
                "post_count": post_count,
                "items": items,
                "fallback_reason": fallback_reason,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="social.bluesky", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def crypto_defillama(query: str, limit: int = 10) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r = httpx.get("https://api.llama.fi/protocols", timeout=20.0)
        r.raise_for_status()
        ql = query.strip().lower()
        matched = [p for p in r.json() if ql in (p.get("name") or "").lower() or ql in (p.get("slug") or "").lower() or ql in (p.get("category") or "").lower()]
        matched.sort(key=lambda p: p.get("tvl") or 0, reverse=True)
        items, citations, md_lines = [], [], [f"# DefiLlama Protocols: {query}", ""]
        for p in matched[:limit]:
            tvl = round((p.get("tvl") or 0) / 1e6, 2)
            slug = p.get("slug") or ""
            url = f"https://defillama.com/protocol/{slug}"
            items.append({"name": p.get("name"), "slug": slug, "category": p.get("category"), "tvl_usd_m": tvl, "chains": (p.get("chains") or [])[:6], "url": url})
            citations.append(Citation(url=url, title=f"{p.get('name')} (${tvl}M TVL)", fetched_at=now))
            md_lines.append(f"- {p.get('name')} ({p.get('category')}): ${tvl}M TVL — {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="crypto.defillama",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="defillama",
            citations=citations,
            data={"query": query, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="crypto.defillama", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def prediction_polymarket(query: str, limit: int = 10) -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        r = httpx.get("https://gamma-api.polymarket.com/markets", params={"closed": "false", "limit": 100, "order": "volume24hr", "ascending": "false"}, timeout=15.0)
        r.raise_for_status()
        ql = query.strip().lower()
        mkts = [m for m in r.json() if not ql or ql in (m.get("question") or "").lower() or ql in (m.get("description") or "").lower()][:limit]
        scope = "searched the top 100 open markets by 24h volume only — lower-volume markets are not covered"
        items, citations, md_lines = [], [], [f"# Polymarket Active Markets: {query or 'Top Volume'}", f"Scope: {scope}.", ""]
        for m in mkts:
            q = sanitize_text(m.get("question") or "")[0]
            slug = m.get("slug") or ""
            url = f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com"
            vol = round(float(m.get("volumeNum") or m.get("volume") or 0), 0)
            prices = m.get("outcomePrices")
            items.append({"question": q, "volume_usd": vol, "outcome_prices": prices, "url": url})
            citations.append(Citation(url=url, title=q, fetched_at=now))
            md_lines.append(f"- {q} | Vol: ${vol:,.0f} | Prices: {prices} — {url}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="prediction.polymarket",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="polymarket_gamma",
            citations=citations,
            data={"query": query, "count": len(items), "items": items, "scope": scope},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="prediction.polymarket", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
