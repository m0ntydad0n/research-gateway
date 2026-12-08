"""Extended Tier 1 ($0) Social adapters for Reddit (read-only OAuth2 + archive fallback)
and YouTube (InnerTube channel listing, video metadata, keyword search).

Implemented cleanly with pure `httpx` + stdlib
using pure `httpx` + stdlib so `rgw` stays dependency-light, cached, sanitized, and
citation-ledger compatible.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import sanitize_markdown as sanitize_text

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_RGW_UA = "rgw-research/0.1 (read-only social adapter)"
_POST_RE = re.compile(r"/(?:r/(?P<subreddit>[^/]+)/)?comments/(?P<post_id>[a-z0-9]+)/?", re.I)
_YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})")

# In-process Reddit app-only OAuth token cache: (client_id, token, expires_at_monotonic)
_REDDIT_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


def _utc_iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except Exception:
        return None


def _load_reddit_creds() -> tuple[str, str, str] | None:
    """Load read-only Reddit OAuth2 app credentials from env, RGW_ENV_FILE, or REDDIT_ENV_FILE."""
    cid = load_env_key("REDDIT_CLIENT_ID")
    csec = load_env_key("REDDIT_CLIENT_SECRET")
    ua = load_env_key("REDDIT_USER_AGENT") or _RGW_UA
    if cid and csec:
        return cid, csec, ua

    env_file = os.environ.get("REDDIT_ENV_FILE", "").strip()
    if env_file:
        p = pathlib.Path(env_file).expanduser()
        if p.exists():
            kv: dict[str, str] = {}
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip().strip('"').strip("'")
            cid = cid or kv.get("REDDIT_CLIENT_ID")
            csec = csec or kv.get("REDDIT_CLIENT_SECRET")
            ua = kv.get("REDDIT_USER_AGENT") or ua
            if cid and csec:
                return cid, csec, ua
    return None


def _get_reddit_oauth_token(
    cid: str,
    csec: str,
    ua: str,
    *,
    client: httpx.Client,
) -> str:
    cached = _REDDIT_TOKEN_CACHE.get(cid)
    now_m = time.monotonic()
    if cached and cached[1] > now_m + 30.0:
        return cached[0]
    r = client.post(
        "https://www.reddit.com/api/v1/access_token",
        auth=(cid, csec),
        data={"grant_type": "client_credentials"},
        headers={"User-Agent": ua},
        timeout=15.0,
    )
    r.raise_for_status()
    payload = r.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError(f"Reddit OAuth returned no access_token: {payload.get('error') or 'unknown'}")
    expires_in = float(payload.get("expires_in") or 3600)
    _REDDIT_TOKEN_CACHE[cid] = (token, now_m + expires_in)
    return token


def parse_reddit_target(target: str) -> tuple[str, str | None, str | None]:
    """Parse a Reddit URL or bare post ID into (kind, post_id, subreddit)."""
    s = target.strip()
    if not s:
        return ("unknown", None, None)
    if not s.startswith(("http://", "https://")) and "/" not in s and re.fullmatch(r"[a-z0-9]{5,10}", s, re.I):
        return ("post", s.lower(), None)
    parsed = urllib.parse.urlparse(s)
    path = parsed.path.rstrip("/") + "/"
    m = _POST_RE.search(path)
    if m:
        return ("post", m.group("post_id").lower(), m.group("subreddit"))
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0].lower() == "r":
        return ("subreddit", None, parts[1])
    return ("unknown", None, None)


def _reddit_archive_search(
    query: str,
    subreddit: str | None,
    limit: int,
    *,
    client: httpx.Client,
) -> tuple[list[dict[str, Any]], str]:
    """Fallback public search: Arctic Shift first (active open archive), then PullPush."""
    hdrs = {"User-Agent": _RGW_UA}
    # 1. Arctic Shift (requires at least subreddit or title/body/author filter)
    if subreddit or query:
        as_params: dict[str, Any] = {"limit": min(100, limit), "sort": "desc"}
        if subreddit:
            as_params["subreddit"] = subreddit
        if query:
            as_params["title"] = query
        try:
            r = client.get("https://arctic-shift.photon-reddit.com/api/posts/search", params=as_params, headers=hdrs, timeout=15.0)
            if r.status_code == 200:
                rows = (r.json().get("data") or [])[:limit]
                if rows:
                    return rows, "arctic_shift_fallback"
        except Exception:
            pass

    # 2. PullPush fallback
    pp_params: dict[str, Any] = {"size": min(25, limit), "sort": "desc", "sort_type": "score"}
    if query:
        pp_params["q"] = query
    if subreddit:
        pp_params["subreddit"] = subreddit
    r2 = client.get("https://api.pullpush.io/reddit/search/submission/", params=pp_params, headers=hdrs, timeout=15.0)
    r2.raise_for_status()
    return (r2.json().get("data") or [])[:limit], "pullpush_fallback"


def social_reddit_search(
    query: str = "",
    subreddit: str | None = None,
    sort: str = "relevance",
    time_filter: str = "all",
    limit: int = 15,
    *,
    client: httpx.Client | None = None,
) -> Envelope:
    """Read-only Reddit search or subreddit listing via official OAuth2, with archive fallback."""
    t0 = time.monotonic()
    now = utc_now_iso()
    sub = subreddit.strip().removeprefix("r/").strip("/") if subreddit else None
    q = query.strip()
    lim = max(1, min(100, int(limit)))
    creds = _load_reddit_creds()

    c = client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        rows: list[dict[str, Any]] = []
        stage = "reddit_oauth"
        auth_mode = "oauth"
        fallback_reason: str | None = None

        if creds:
            cid, csec, ua = creds
            try:
                tok = _get_reddit_oauth_token(cid, csec, ua, client=c)
                hdrs = {"Authorization": f"Bearer {tok}", "User-Agent": ua}
                if q:
                    base = f"https://oauth.reddit.com/r/{sub}/search" if sub else "https://oauth.reddit.com/search"
                    params: dict[str, Any] = {
                        "q": q,
                        "sort": sort,
                        "t": time_filter,
                        "limit": lim,
                        "raw_json": 1,
                    }
                    if sub:
                        params["restrict_sr"] = 1
                else:
                    listing = sort if sort in ("hot", "new", "top", "rising") else "hot"
                    base = f"https://oauth.reddit.com/r/{sub or 'all'}/{listing}"
                    params = {"limit": lim, "raw_json": 1}
                    if listing == "top":
                        params["t"] = time_filter
                resp = c.get(base, params=params, headers=hdrs, timeout=15.0)
                resp.raise_for_status()
                children = ((resp.json() or {}).get("data") or {}).get("children") or []
                rows = [ch.get("data") or {} for ch in children[:lim]]
            except Exception as exc:
                fallback_reason = f"oauth_error: {exc}"
                auth_mode = "public_archive_fallback"
                rows, stage = _reddit_archive_search(q, sub, lim, client=c)
        else:
            fallback_reason = "REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not configured; used public archive"
            auth_mode = "public_archive_fallback"
            rows, stage = _reddit_archive_search(q, sub, lim, client=c)

        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        heading = f"r/{sub}: {q or sort}" if sub else (q or sort)
        md_lines = [f"# Reddit Search ({stage}): {heading}", ""]
        for p in rows:
            pid = str(p.get("id") or "")
            title = sanitize_text(p.get("title") or "")[0].strip()
            perm = p.get("permalink") or ""
            link = f"https://www.reddit.com{perm}" if perm.startswith("/") else (p.get("full_link") or p.get("url") or "")
            sr = str(p.get("subreddit") or sub or "")
            score = int(p.get("score") or 0)
            cmts = int(p.get("num_comments") or 0)
            created = _utc_iso(p.get("created_utc"))
            snippet = sanitize_text((p.get("selftext") or "").replace("\n", " "))[0][:240].strip()
            items.append({
                "id": pid,
                "title": title,
                "subreddit": sr,
                "score": score,
                "comments": cmts,
                "created_utc": created,
                "snippet": snippet,
                "url": link,
            })
            if link:
                citations.append(Citation(url=link, title=f"r/{sr} ({score}p/{cmts}c): {title}", fetched_at=now, snippet=snippet))
            date_tag = f" {created[:10]}" if created else ""
            md_lines.append(f"- [r/{sr} {score}p/{cmts}c{date_tag}] {title} — {link}")
            if snippet:
                md_lines.append(f"  {snippet[:180]}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.reddit_search",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=citations,
            data={
                "query": q,
                "subreddit": sub,
                "sort": sort,
                "time_filter": time_filter,
                "auth_mode": auth_mode,
                "fallback_reason": fallback_reason,
                "count": len(items),
                "items": items,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="social.reddit_search",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    finally:
        if client is None:
            c.close()


def _walk_oauth_comments(children: list[dict[str, Any]], out: list[dict[str, Any]], limit: int, depth: int = 0) -> None:
    for ch in children:
        if len(out) >= limit:
            return
        if ch.get("kind") != "t1":
            continue
        d = ch.get("data") or {}
        body = sanitize_text((d.get("body") or "").strip())[0]
        if body and body not in ("[deleted]", "[removed]"):
            out.append({
                "id": d.get("id"),
                "author": str(d.get("author") or "[deleted]"),
                "score": int(d.get("score") or 0),
                "depth": depth,
                "created_utc": _utc_iso(d.get("created_utc")),
                "body": body[:800],
                "permalink": f"https://www.reddit.com{d.get('permalink')}" if d.get("permalink") else "",
            })
        replies = d.get("replies")
        if isinstance(replies, dict) and len(out) < limit:
            sub_children = (replies.get("data") or {}).get("children") or []
            _walk_oauth_comments(sub_children, out, limit, depth + 1)


def social_reddit_thread(
    post: str,
    comment_limit: int = 30,
    sort: str = "top",
    *,
    client: httpx.Client | None = None,
) -> Envelope:
    """Fetch a Reddit submission + comment tree via read-only OAuth2, with Arctic Shift fallback."""
    t0 = time.monotonic()
    now = utc_now_iso()
    kind, post_id, sub_hint = parse_reddit_target(post)
    if kind != "post" or not post_id:
        return Envelope(
            ok=False,
            source="social.reddit_thread",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=f"Could not parse Reddit post ID from {post!r}",
        ).finalize()

    clim = max(1, min(100, int(comment_limit)))
    creds = _load_reddit_creds()
    c = client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        post_obj: dict[str, Any] = {}
        comments: list[dict[str, Any]] = []
        stage = "reddit_oauth"
        auth_mode = "oauth"
        fallback_reason: str | None = None

        if creds:
            cid, csec, ua = creds
            try:
                tok = _get_reddit_oauth_token(cid, csec, ua, client=c)
                hdrs = {"Authorization": f"Bearer {tok}", "User-Agent": ua}
                r = c.get(
                    f"https://oauth.reddit.com/comments/{post_id}.json",
                    params={"sort": sort, "limit": clim, "depth": 5, "raw_json": 1},
                    headers=hdrs,
                    timeout=15.0,
                )
                r.raise_for_status()
                payload = r.json()
                if isinstance(payload, list) and payload:
                    p_children = ((payload[0].get("data") or {}).get("children") or [])
                    if p_children:
                        post_obj = p_children[0].get("data") or {}
                if isinstance(payload, list) and len(payload) > 1:
                    c_children = ((payload[1].get("data") or {}).get("children") or [])
                    _walk_oauth_comments(c_children, comments, clim, 0)
            except Exception as exc:
                fallback_reason = f"oauth_error: {exc}"
                auth_mode = "public_archive_fallback"
        else:
            fallback_reason = "REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not configured; used Arctic Shift archive"
            auth_mode = "public_archive_fallback"

        if auth_mode != "oauth":
            stage = "arctic_shift_fallback"
            hdrs = {"User-Agent": _RGW_UA}
            rp = c.get("https://arctic-shift.photon-reddit.com/api/posts/ids", params={"ids": post_id}, headers=hdrs, timeout=15.0)
            rp.raise_for_status()
            p_rows = (rp.json().get("data") or [])
            post_obj = p_rows[0] if p_rows else {"id": post_id, "subreddit": sub_hint or ""}
            rc = c.get(
                "https://arctic-shift.photon-reddit.com/api/comments/search",
                params={"link_id": f"t3_{post_id}", "limit": clim},
                headers=hdrs,
                timeout=15.0,
            )
            if rc.status_code == 200:
                for cd in (rc.json().get("data") or [])[:clim]:
                    body = sanitize_text((cd.get("body") or "").strip())[0]
                    if body and body not in ("[deleted]", "[removed]"):
                        comments.append({
                            "id": cd.get("id"),
                            "author": str(cd.get("author") or "[deleted]"),
                            "score": int(cd.get("score") or 0),
                            "depth": 0 if str(cd.get("parent_id") or "").startswith("t3_") else 1,
                            "created_utc": _utc_iso(cd.get("created_utc")),
                            "body": body[:800],
                            "permalink": f"https://www.reddit.com{cd.get('permalink')}" if cd.get("permalink") else "",
                        })

        title = sanitize_text(post_obj.get("title") or f"Reddit Post {post_id}")[0].strip()
        body = sanitize_text((post_obj.get("selftext") or "").strip())[0]
        sr = str(post_obj.get("subreddit") or sub_hint or "")
        perm = post_obj.get("permalink") or (f"/r/{sr}/comments/{post_id}/" if sr else f"/comments/{post_id}/")
        url = f"https://www.reddit.com{perm}" if perm.startswith("/") else perm
        score = int(post_obj.get("score") or 0)
        num_comments = int(post_obj.get("num_comments") or len(comments))
        created = _utc_iso(post_obj.get("created_utc"))

        post_norm = {
            "id": post_id,
            "title": title,
            "subreddit": sr,
            "author": str(post_obj.get("author") or "[deleted]"),
            "score": score,
            "upvote_ratio": post_obj.get("upvote_ratio"),
            "num_comments": num_comments,
            "created_utc": created,
            "body": body[:4000],
            "url": url,
        }

        md_lines = [
            f"# [r/{sr}] {title}",
            f"Source: {url} | Score: {score} | Comments: {num_comments} | Stage: {stage}",
            "",
        ]
        if body:
            md_lines.extend([body[:2500], ""])
        md_lines.append(f"## Comments ({len(comments)} returned)")
        for cm in comments:
            indent = "  " * min(4, int(cm.get("depth") or 0))
            md_lines.append(f"{indent}- ({cm['score']}p) {cm['body'].replace(chr(10), ' ')}")
        md = "\n".join(md_lines)

        return Envelope(
            ok=True,
            source="social.reddit_thread",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=[Citation(url=url, title=f"r/{sr}: {title}", fetched_at=now, snippet=body[:200])],
            data={
                "auth_mode": auth_mode,
                "fallback_reason": fallback_reason,
                "post": post_norm,
                "comments_count": len(comments),
                "comments": comments,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="social.reddit_thread",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    finally:
        if client is None:
            c.close()


def _yt_find_all(obj: Any, key: str):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from _yt_find_all(v, key)
    elif isinstance(obj, list):
        for x in obj:
            yield from _yt_find_all(x, key)


def _yt_extract_id(video_id_or_url: str) -> str:
    s = video_id_or_url.strip()
    m = _YT_ID_RE.search(s)
    return m.group(1) if m else s


def _yt_headers() -> dict[str, str]:
    return {
        "User-Agent": _BROWSER_UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "CONSENT=YES+1; SOCS=CAI",
    }


def _harvest_yt_items(data: dict[str, Any], out: list[dict[str, Any]]) -> None:
    for v in _yt_find_all(data, "videoRenderer"):
        if not isinstance(v, dict):
            continue
        vid = v.get("videoId")
        if not vid:
            continue
        title = "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs", []))
        owner = "".join(r.get("text", "") for r in (v.get("ownerText") or {}).get("runs", []))
        views = (v.get("viewCountText") or {}).get("simpleText")
        pub = (v.get("publishedTimeText") or {}).get("simpleText")
        length = (v.get("lengthText") or {}).get("simpleText")
        out.append({
            "video_id": vid,
            "title": title,
            "channel": owner or None,
            "views_text": views,
            "published_text": pub,
            "length_text": length,
        })
    for v in _yt_find_all(data, "lockupViewModel"):
        if not isinstance(v, dict):
            continue
        if v.get("contentType") in (None, "LOCKUP_CONTENT_TYPE_VIDEO"):
            vid = v.get("contentId")
            if not vid:
                continue
            title = (((v.get("metadata") or {}).get("lockupMetadataViewModel") or {}).get("title") or {}).get("content")
            out.append({"video_id": vid, "title": title or "", "views_text": None})
    for v in _yt_find_all(data, "shortsLockupViewModel"):
        if not isinstance(v, dict):
            continue
        vid = (((v.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint") or {}).get("videoId")
        if not vid:
            continue
        ov = v.get("overlayMetadata") or {}
        out.append({
            "video_id": vid,
            "title": (ov.get("primaryText") or {}).get("content") or "",
            "views_text": (ov.get("secondaryText") or {}).get("content"),
        })


def _first_continuation_token(data: dict[str, Any]) -> str | None:
    for c in _yt_find_all(data, "continuationItemRenderer"):
        if isinstance(c, dict):
            tok = ((c.get("continuationEndpoint") or {}).get("continuationCommand") or {}).get("token")
            if tok:
                return str(tok)
    return None


def social_youtube_channel(
    handle: str,
    tab: str = "videos",
    limit: int = 20,
    max_pages: int = 5,
    *,
    client: httpx.Client | None = None,
) -> Envelope:
    """List uploads from a YouTube channel tab (videos|shorts|streams) via InnerTube ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    h = handle.strip().lstrip("@")
    tab_clean = tab.strip().lower() if tab.strip().lower() in ("videos", "shorts", "streams") else "videos"
    lim = max(1, min(200, int(limit)))
    pages_cap = max(1, min(20, int(max_pages)))
    page_url = f"https://www.youtube.com/@{urllib.parse.quote(h)}/{tab_clean}?hl=en&gl=US"

    c = client or httpx.Client(timeout=25.0, follow_redirects=True)
    try:
        r = c.get(page_url, headers=_yt_headers(), timeout=25.0)
        r.raise_for_status()
        html = r.text
        m_data = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
        if not m_data:
            raise RuntimeError("ytInitialData not found in channel page (possible consent/bot gate)")
        data = json.loads(m_data.group(1))
        m_key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
        m_ver = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)

        raw_items: list[dict[str, Any]] = []
        _harvest_yt_items(data, raw_items)
        tok = _first_continuation_token(data)
        pages = 1

        while tok and pages < pages_cap and len(raw_items) < lim and m_key and m_ver:
            body = {
                "context": {"client": {"clientName": "WEB", "clientVersion": m_ver.group(1), "hl": "en", "gl": "US"}},
                "continuation": tok,
            }
            r2 = c.post(
                f"https://www.youtube.com/youtubei/v1/browse?key={m_key.group(1)}&prettyPrint=false",
                json=body,
                headers={**_yt_headers(), "Content-Type": "application/json"},
                timeout=25.0,
            )
            r2.raise_for_status()
            resp_json = r2.json()
            _harvest_yt_items(resp_json, raw_items)
            tok = _first_continuation_token(resp_json)
            pages += 1

        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        md_lines = [f"# YouTube Channel @{h} ({tab_clean})", f"Channel: https://www.youtube.com/@{h}/{tab_clean}", ""]
        for v in raw_items:
            vid = v.get("video_id")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            title = sanitize_text(v.get("title") or vid)[0].strip()
            url = f"https://www.youtube.com/watch?v={vid}"
            views_txt = v.get("views_text")
            rec = {"video_id": vid, "title": title, "views_text": views_txt, "url": url}
            items.append(rec)
            citations.append(Citation(url=url, title=f"@{h}: {title}", fetched_at=now))
            v_note = f" ({views_txt})" if views_txt else ""
            md_lines.append(f"- {title}{v_note} — {url}")
            if len(items) >= lim:
                break

        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.youtube_channel",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="youtube_innertube_browse",
            citations=citations,
            data={"handle": h, "tab": tab_clean, "pages_fetched": pages, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="social.youtube_channel",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    finally:
        if client is None:
            c.close()


def social_youtube_video(video: str, *, client: httpx.Client | None = None) -> Envelope:
    """Fetch exact YouTube video metadata (views, likes, duration, publish date) from watch page ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    vid = _yt_extract_id(video)
    url = f"https://www.youtube.com/watch?v={vid}"
    c = client or httpx.Client(timeout=25.0, follow_redirects=True)
    try:
        r = c.get(f"{url}&hl=en&gl=US", headers=_yt_headers(), timeout=25.0)
        r.raise_for_status()
        html = r.text
        m_pr = re.search(r"var ytInitialPlayerResponse = (\{.*?\});(?:var|</script>)", html, re.S)
        if not m_pr:
            raise RuntimeError("ytInitialPlayerResponse not found in watch page")
        pr = json.loads(m_pr.group(1))
        ps = pr.get("playabilityStatus") or {}
        status = str(ps.get("status") or "")
        reason = str(ps.get("reason") or "")
        if status in ("LOGIN_REQUIRED", "ERROR", "UNPLAYABLE") or "not a bot" in reason.lower():
            raise RuntimeError(f"YouTube playability blocked ({status}): {reason or 'bot/login gate'}")

        vd = pr.get("videoDetails") or {}
        mf = (pr.get("microformat") or {}).get("playerMicroformatRenderer") or {}
        like_m = re.search(r'"likeCount":"?(\d+)', html) or re.search(r"along with ([\d,]+) other people", html)
        likes = int(like_m.group(1).replace(",", "")) if like_m else None
        title = sanitize_text(vd.get("title") or vid)[0].strip()
        author = sanitize_text(vd.get("author") or "")[0].strip()
        desc = sanitize_text((vd.get("shortDescription") or "").strip())[0][:1000]
        views = int(vd.get("viewCount") or 0)
        length_s = int(vd.get("lengthSeconds") or 0)
        pub_date = mf.get("publishDate")
        up_date = mf.get("uploadDate")
        is_live = bool(vd.get("isLiveContent"))

        md_lines = [
            f"# YouTube Video: {title}",
            f"Source: {url}",
            f"Channel: {author} | Views: {views:,} | Likes: {likes if likes is not None else 'n/a'} | Length: {length_s}s | Published: {pub_date or 'n/a'}",
            "",
        ]
        if desc:
            md_lines.append(desc)
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.youtube_video",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="youtube_watch_meta",
            citations=[Citation(url=url, title=f"{title} ({author})", fetched_at=now, snippet=desc[:200])],
            data={
                "video_id": vid,
                "title": title,
                "author": author,
                "channel_id": vd.get("channelId"),
                "views": views,
                "likes": likes,
                "length_s": length_s,
                "publish_date": pub_date,
                "upload_date": up_date,
                "is_live": is_live,
                "short_description": desc,
                "url": url,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="social.youtube_video",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    finally:
        if client is None:
            c.close()


def social_youtube_search(query: str, limit: int = 10, *, client: httpx.Client | None = None) -> Envelope:
    """Keyword search on YouTube via public results page ytInitialData ($0, no API key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    q = query.strip()
    lim = max(1, min(30, int(limit)))
    search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}&hl=en&gl=US"
    c = client or httpx.Client(timeout=25.0, follow_redirects=True)
    try:
        r = c.get(search_url, headers=_yt_headers(), timeout=25.0)
        r.raise_for_status()
        html = r.text
        m_data = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
        if not m_data:
            raise RuntimeError("ytInitialData not found in YouTube search results page")
        data = json.loads(m_data.group(1))
        raw_items: list[dict[str, Any]] = []
        _harvest_yt_items(data, raw_items)

        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        md_lines = [f"# YouTube Search: {q}", ""]
        for v in raw_items:
            vid = v.get("video_id")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            title = sanitize_text(v.get("title") or vid)[0].strip()
            channel = sanitize_text(v.get("channel") or "")[0].strip()
            views_txt = v.get("views_text")
            pub_txt = v.get("published_text")
            length_txt = v.get("length_text")
            url = f"https://www.youtube.com/watch?v={vid}"
            items.append({
                "video_id": vid,
                "title": title,
                "channel": channel,
                "views_text": views_txt,
                "published_text": pub_txt,
                "length_text": length_txt,
                "url": url,
            })
            meta_bits = [b for b in (channel, views_txt, pub_txt, length_txt) if b]
            meta_str = " | ".join(meta_bits)
            citations.append(Citation(url=url, title=f"{title} ({channel or 'YouTube'})", fetched_at=now, snippet=meta_str))
            md_lines.append(f"- {title} ({meta_str}) — {url}" if meta_str else f"- {title} — {url}")
            if len(items) >= lim:
                break

        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="social.youtube_search",
            fetched_at=now,
            content_hash=sha256_text(md),
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="youtube_innertube_search",
            citations=citations,
            data={"query": q, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="social.youtube_search",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=str(exc),
        ).finalize()
    finally:
        if client is None:
            c.close()
