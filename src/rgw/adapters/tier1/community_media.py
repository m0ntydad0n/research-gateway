"""Tier 1 ($0 no-key) Practitioner Community Forums (Discourse) & Podcast Discovery adapters.

Adapters (2):
  - forum.discourse  (SSRF-hardened generic Discourse JSON API: search, topic thread, latest across hundreds of forums)
  - media.podcasts   (Apple iTunes Search API: podcast shows & episodes with RSS feed URLs for web.feed_read)
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any

import httpx
from bs4 import BeautifulSoup

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.replies import SearchPage, web_link
from rgw.core.sanitizer import sanitize_text
from rgw.core.ssrf import SSRFBlockedError, safe_fetch

_UA = {"User-Agent": "rgw-research/0.1 (read-only community adapter)", "Accept": "application/json"}
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_VALID_DISCOURSE_MODES = frozenset({"search", "topic", "latest"})

# Verified public Discourse practitioner communities (users can also pass any public Discourse hostname)
DISCOURSE_PRESETS: dict[str, str] = {
    "rust": "users.rust-lang.org",
    "python": "discuss.python.org",
    "pytorch": "discuss.pytorch.org",
    "openai": "community.openai.com",
    "huggingface": "discuss.huggingface.co",
    "cloudflare": "community.cloudflare.com",
    "homeassistant": "community.home-assistant.io",
    "obsidian": "forum.obsidian.md",
    "kubernetes": "discuss.kubernetes.io",
    "blender": "devtalk.blender.org",
    "julia": "discourse.julialang.org",
    "grafana": "community.grafana.com",
    "discourse": "meta.discourse.org",
}


def _clean(val: Any) -> str:
    return " ".join(sanitize_text(str(val or ""))[0].split())


def _strip_html(val: Any) -> str:
    raw = str(val or "")
    if "<" in raw and ">" in raw:
        raw = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    return _clean(raw)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _resolve_discourse_host(forum: str) -> str:
    raw = forum.strip().lower()
    if raw in DISCOURSE_PRESETS:
        return DISCOURSE_PRESETS[raw]
    if raw.startswith("https://") or raw.startswith("http://"):
        try:
            host = (urllib.parse.urlparse(raw).hostname or "").strip().lower()
        except ValueError:
            return ""
    else:
        host = raw.split("/")[0].strip()
    if not host or not _HOST_RE.match(host):
        return ""
    return host


def forum_discourse(
    forum: str = "rust",
    mode: str = "search",
    query: str = "",
    topic_id: int | None = None,
    limit: int = 10,
) -> Envelope:
    """Search or read threads on any public Discourse practitioner forum ($0 no-key, SSRF-hardened)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "forum.discourse"

    if not isinstance(forum, str) or not forum.strip():
        return Envelope(ok=False, source=src, stage="param_error", error="forum must be a preset name or public Discourse hostname").finalize()
    if not isinstance(mode, str) or mode.strip().lower() not in _VALID_DISCOURSE_MODES:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported mode {mode!r}; expected search, topic, or latest").finalize()
    if not isinstance(query, str):
        return Envelope(ok=False, source=src, stage="param_error", error="query must be a string").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()
    if topic_id is not None and (not _is_strict_int(topic_id) or topic_id < 1):
        return Envelope(ok=False, source=src, stage="param_error", error=f"topic_id={topic_id!r} must be a positive integer").finalize()

    host = _resolve_discourse_host(forum)
    if not host:
        return Envelope(ok=False, source=src, stage="param_error", error=f"Invalid Discourse forum preset or hostname: {forum!r}").finalize()

    m = mode.strip().lower()
    q_clean = query.strip()
    clamped = min(25, limit)
    base = f"https://{host}"

    if m == "search" and not q_clean:
        return Envelope(ok=False, source=src, stage="param_error", error="search mode requires a non-empty query").finalize()
    if m == "topic" and topic_id is None:
        return Envelope(ok=False, source=src, stage="param_error", error="topic mode requires a positive integer topic_id").finalize()

    if m == "search":
        url = f"{base}/search.json?" + urllib.parse.urlencode({"q": q_clean})
    elif m == "topic":
        url = f"{base}/t/{topic_id}.json"
    else:
        url = f"{base}/latest.json"

    try:
        resp = safe_fetch(url, headers=_UA, timeout=15.0, max_bytes=4 * 1024 * 1024)
        if resp.status_code >= 400:
            return Envelope(
                ok=False,
                source=src,
                stage="discourse_http_error",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error=f"Discourse {host} returned HTTP {resp.status_code}",
            ).finalize()
        ct = (resp.headers.get("content-type") or "").lower()
        if "html" in ct:
            return Envelope(
                ok=False,
                source=src,
                stage="discourse_not_json",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error=f"{host} returned HTML instead of Discourse JSON (forum may require login or not use Discourse)",
            ).finalize()
        raw = json.loads(resp.content.decode("utf-8", errors="replace"))
        if not isinstance(raw, dict):
            raise ValueError("Discourse response was not a JSON object")

        items: list[dict[str, Any]] = []
        citations: list[Citation] = []

        if m == "search":
            topic_by_id: dict[int, dict[str, Any]] = {
                int(t["id"]): t for t in (raw.get("topics") or []) if isinstance(t, dict) and t.get("id") is not None
            }
            md_lines = [f"# Discourse Search ({host}): {q_clean}", ""]
            for post in (raw.get("posts") or [])[:clamped]:
                if not isinstance(post, dict):
                    continue
                tid = post.get("topic_id")
                topic = topic_by_id.get(int(tid), {}) if isinstance(tid, int) else {}
                title = _clean(topic.get("title") or post.get("topic_slug") or f"Topic {tid}")
                slug = str(topic.get("slug") or post.get("topic_slug") or "topic")
                post_num = post.get("post_number") or 1
                post_url = f"{base}/t/{urllib.parse.quote(slug, safe='')}/{tid}/{post_num}" if tid else base
                author = _clean(post.get("username") or post.get("name"))
                blurb = _clean(post.get("blurb"))[:260]
                likes = int(post.get("like_count") or 0)
                created = str(post.get("created_at") or "")[:10]
                rec = {
                    "topic_id": tid,
                    "post_number": post_num,
                    "title": title,
                    "author": author,
                    "likes": likes,
                    "created": created,
                    "blurb": blurb,
                    "url": post_url,
                }
                items.append(rec)
                citations.append(Citation(url=post_url, title=f"[{host}] {title} (@{author})", fetched_at=now, snippet=blurb[:200]))
                md_lines.append(f"- [{created}, {likes} likes] {title} (@{author}) — {post_url}\n  {blurb}")
            if not items:
                md_lines.append("- No matching Discourse posts found.")
            stage = "discourse_search"
        elif m == "topic":
            title = _clean(raw.get("title") or f"Topic {topic_id}")
            slug = str(raw.get("slug") or "topic")
            topic_url = f"{base}/t/{urllib.parse.quote(slug, safe='')}/{topic_id}"
            posts = ((raw.get("post_stream") or {}).get("posts") or [])[:clamped]
            md_lines = [f"# Discourse Thread ({host}): {title}", f"URL: {topic_url}", ""]
            citations.append(Citation(url=topic_url, title=f"[{host}] {title}", fetched_at=now))
            for p in posts:
                if not isinstance(p, dict):
                    continue
                author = _clean(p.get("username") or p.get("name"))
                pnum = p.get("post_number")
                created = str(p.get("created_at") or "")[:10]
                body = _strip_html(p.get("cooked") or p.get("raw"))[:900]
                rec = {
                    "post_number": pnum,
                    "author": author,
                    "created": created,
                    "body": body,
                    "url": f"{topic_url}/{pnum}" if pnum else topic_url,
                }
                items.append(rec)
                md_lines.append(f"### #{pnum} @{author} ({created})\n{body}\n")
            stage = "discourse_topic"
        else:
            topics = ((raw.get("topic_list") or {}).get("topics") or [])[:clamped]
            md_lines = [f"# Discourse Latest Topics ({host})", ""]
            for t in topics:
                if not isinstance(t, dict):
                    continue
                tid = t.get("id")
                slug = str(t.get("slug") or "topic")
                title = _clean(t.get("title"))
                turl = f"{base}/t/{urllib.parse.quote(slug, safe='')}/{tid}" if tid else base
                posts_count = int(t.get("posts_count") or 0)
                views = int(t.get("views") or 0)
                likes = int(t.get("like_count") or 0)
                created = str(t.get("created_at") or "")[:10]
                rec = {
                    "topic_id": tid,
                    "title": title,
                    "posts_count": posts_count,
                    "views": views,
                    "likes": likes,
                    "created": created,
                    "url": turl,
                }
                items.append(rec)
                citations.append(Citation(url=turl, title=f"[{host}] {title} ({posts_count}p/{likes}L)", fetched_at=now))
                md_lines.append(f"- [{created}, {posts_count} posts, {likes} likes] {title} — {turl}")
            stage = "discourse_latest"

        return Envelope.success(
            src, stage, started=t0, fetched_at=now,
            citations=citations,
            data={"forum": host, "mode": m, "query": q_clean, "topic_id": topic_id, "count": len(items), "items": items},
            markdown="\n".join(md_lines),
        ).finalize()
    except SSRFBlockedError as exc:
        return Envelope(
            ok=False,
            source=src,
            stage="ssrf_guard",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()


def media_podcasts(query: str, mode: str = "shows", limit: int = 10) -> Envelope:
    """Discover domain podcasts & episodes via Apple iTunes Search API with RSS feed URLs ($0 no-key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    src = "media.podcasts"
    if not isinstance(query, str) or not query.strip():
        return Envelope(ok=False, source=src, stage="param_error", error="query must be a non-empty string").finalize()
    if not isinstance(mode, str) or mode.strip().lower() not in ("shows", "episodes"):
        return Envelope(ok=False, source=src, stage="param_error", error=f"Unsupported mode {mode!r}; expected 'shows' or 'episodes'").finalize()
    if not _is_strict_int(limit) or limit < 1:
        return Envelope(ok=False, source=src, stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()

    q_clean = query.strip()
    m = mode.strip().lower()
    clamped = min(25, limit)
    entity = "podcast" if m == "shows" else "podcastEpisode"

    try:
        r = httpx.get(
            "https://itunes.apple.com/search",
            params={"term": q_clean, "media": "podcast", "entity": entity, "limit": clamped},
            headers=_UA,
            timeout=15.0,
        )
        r.raise_for_status()
        raw = r.json()
        page = SearchPage(raw, "results", clamped)
        # Apple counts this response, not all matching podcasts.
        if not page.received and raw.get("resultCount") not in (None, 0):
            raise ValueError("Inconsistent empty podcast page")
        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        md_lines = [f"# Podcast {m.title()} Search: {q_clean}", ""]
        for row in page.rows:
            feed_url = web_link(row.get("feedUrl"))
            apple_url = web_link(row.get("collectionViewUrl"), row.get("trackViewUrl"))
            if m == "shows":
                label = page.label(row.get("collectionName") or row.get("trackName"), apple_url or feed_url)
                if not label:
                    continue
                name = _clean(label)
                host = _clean(row.get("artistName"))
                genre = _clean(row.get("primaryGenreName"))
                ep_count = row.get("trackCount")
                rec = {
                    "name": name,
                    "host": host,
                    "genre": genre,
                    "episode_count": ep_count,
                    "feed_url": feed_url,
                    "url": apple_url or feed_url,
                }
                items.append(rec)
                if rec["url"]:
                    citations.append(Citation(url=rec["url"], title=f"{name} ({host})", fetched_at=now, snippet=f"RSS: {feed_url}" if feed_url else ""))
                feed_note = f" | RSS: {feed_url}" if feed_url else ""
                md_lines.append(f"- {name} by {host} ({genre}, {ep_count} eps){feed_note} — {rec['url']}")
            else:
                ep_url = web_link(row.get("trackViewUrl"), apple_url)
                label = page.label(row.get("trackName"), ep_url or feed_url)
                if not label:
                    continue
                title = _clean(label)
                show = _clean(row.get("collectionName"))
                pub = str(row.get("releaseDate") or "")[:10]
                dur_ms = row.get("trackTimeMillis")
                dur_min = round(dur_ms / 60000.0, 1) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None
                desc = _clean(row.get("shortDescription") or row.get("description"))[:220]
                rec = {
                    "title": title,
                    "show": show,
                    "published": pub,
                    "duration_min": dur_min,
                    "description": desc,
                    "feed_url": feed_url,
                    "url": ep_url or feed_url,
                }
                items.append(rec)
                if rec["url"]:
                    citations.append(Citation(url=rec["url"], title=f"{show}: {title} ({pub})", fetched_at=now, snippet=desc[:180]))
                dur_s = f", {dur_min}m" if dur_min is not None else ""
                md_lines.append(f"- [{pub}{dur_s}] {show} — {title} | {rec['url']}")
                if desc:
                    md_lines.append(f"  {desc}")
        if not items:
            md_lines.append("- No matching podcasts found.")
        return Envelope.success(
            src, f"itunes_podcasts_{m}", started=t0, fetched_at=now,
            citations=citations,
            data={"query": q_clean, "mode": m, **page.summary(items, md_lines)},
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source=src, latency_ms=int((time.monotonic() - t0) * 1000), error=_clean(exc)).finalize()