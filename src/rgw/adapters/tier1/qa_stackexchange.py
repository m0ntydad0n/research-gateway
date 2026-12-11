"""Tier 1 ($0) Stack Exchange API v2.3 adapter (180+ Q&A disciplines & top answerers).

Supports keyless operation (300 req/day/IP) or optional free STACKEXCHANGE_KEY (10,000/day).
Enforces mandatory API `backoff` throttling and plain-text Stack Exchange Network URL attribution.
"""
from __future__ import annotations

import html
import math
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text

_SE_API_BASE = "https://api.stackexchange.com/2.3"
_SE_UA = {"User-Agent": "rgw-research/0.1", "Accept": "application/json"}
_SITE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
_TAG_RE = re.compile(r"^[a-z0-9+#._-]{1,50}$")
_VALID_MODES = frozenset({"questions", "top_answerers"})
_VALID_PERIODS = frozenset({"all_time", "month"})
_VALID_SORTS = frozenset({"votes", "relevance", "activity", "creation"})
_MAX_INLINE_BACKOFF_S = 10.0

_STANDALONE_SITES: dict[str, str] = {
    "stackoverflow": "https://stackoverflow.com",
    "serverfault": "https://serverfault.com",
    "superuser": "https://superuser.com",
    "askubuntu": "https://askubuntu.com",
    "mathoverflow": "https://mathoverflow.net",
    "stackapps": "https://stackapps.com",
}

_BACKOFF_LOCK = threading.Lock()
_BACKOFF_UNTIL: dict[str, float] = {}
_BUCKET_LOCKS: dict[str, threading.Lock] = {}


def reset_backoff_state() -> None:
    """Clear in-memory Stack Exchange backoff state (for tests)."""
    with _BACKOFF_LOCK:
        _BACKOFF_UNTIL.clear()


def _bucket_lock(bucket: str) -> threading.Lock:
    with _BACKOFF_LOCK:
        lock = _BUCKET_LOCKS.get(bucket)
        if lock is None:
            lock = threading.Lock()
            _BUCKET_LOCKS[bucket] = lock
        return lock


def _normalize_site(site: str) -> str:
    s = site.strip().lower()
    if s.startswith("https://") or s.startswith("http://"):
        try:
            s = urllib.parse.urlparse(s).hostname or ""
        except ValueError:
            return ""
    if s.startswith("www."):
        s = s[4:]
    if s.endswith(".stackexchange.com"):
        s = s[: -len(".stackexchange.com")]
    elif s in ("stackoverflow.com", "serverfault.com", "superuser.com", "askubuntu.com", "stackapps.com"):
        s = s[: -len(".com")]
    elif s == "mathoverflow.net":
        s = "mathoverflow"
    return s


def _site_base_url(api_site: str) -> str:
    if api_site in _STANDALONE_SITES:
        return _STANDALONE_SITES[api_site]
    return f"https://{api_site}.stackexchange.com"


def _redact_key(text: str, key: str) -> str:
    out = re.sub(r"([?&]key=)[^&\s\"'<>]+", r"\1***", text)
    if key:
        out = out.replace(key, "***").replace(urllib.parse.quote(key, safe=""), "***")
    return out


def _param_error(msg: str, t0: float) -> Envelope:
    return Envelope(
        ok=False,
        source="qa.stackexchange",
        stage="param_error",
        latency_ms=int((time.monotonic() - t0) * 1000),
        error=msg,
    ).finalize()


def _clean_se_text(val: Any) -> str:
    raw = html.unescape(str(val or "")).strip()
    cleaned, _ = sanitize_text(raw)
    return " ".join(cleaned.split())


def _epoch_to_date(val: Any) -> str:
    if isinstance(val, (int, float)) and val > 0:
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return ""
    return ""


def _enforce_backoff(bucket: str) -> float:
    """Honor any prior API `backoff` window (rechecking after sleep). Returns >0 if cap exceeded."""
    waited = 0.0
    while True:
        with _BACKOFF_LOCK:
            until = _BACKOFF_UNTIL.get(bucket, 0.0)
        remaining = until - time.monotonic()
        if remaining <= 0:
            return 0.0
        if waited + remaining > _MAX_INLINE_BACKOFF_S:
            return remaining
        time.sleep(remaining)
        waited += remaining
        # Guard against mocked sleep that does not advance time.monotonic()
        if until - time.monotonic() >= remaining:
            return 0.0


def _record_backoff(bucket: str, raw: dict[str, Any]) -> int | None:
    backoff = raw.get("backoff")
    if isinstance(backoff, (int, float)) and not isinstance(backoff, bool) and backoff > 0:
        until = time.monotonic() + float(backoff)
        with _BACKOFF_LOCK:
            _BACKOFF_UNTIL[bucket] = max(_BACKOFF_UNTIL.get(bucket, 0.0), until)
        return int(math.ceil(float(backoff)))
    return None


def qa_stackexchange(
    site: str = "stackoverflow",
    mode: str = "questions",
    query: str = "",
    tag: str = "",
    period: str = "all_time",
    sort: str = "votes",
    limit: int = 10,
) -> Envelope:
    """Query Stack Exchange API v2.3 for vote-ranked questions or tag top answerers ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()

    if not isinstance(site, str) or not site.strip():
        return _param_error("site must be a non-empty Stack Exchange site name (e.g. 'stackoverflow', 'ux', 'datascience')", t0)
    if not isinstance(mode, str):
        return _param_error("mode must be 'questions' or 'top_answerers'", t0)
    if not isinstance(query, str):
        return _param_error("query must be a string", t0)
    if not isinstance(tag, str):
        return _param_error("tag must be a string", t0)
    if not isinstance(period, str):
        return _param_error("period must be 'all_time' or 'month'", t0)
    if not isinstance(sort, str):
        return _param_error("sort must be one of: votes, relevance, activity, creation", t0)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return _param_error(f"limit={limit!r} must be a positive integer", t0)

    api_site = _normalize_site(site)
    if not api_site or ".." in api_site or not _SITE_RE.match(api_site):
        return _param_error(f"Invalid Stack Exchange site: {site!r}", t0)

    mode_clean = mode.strip().lower()
    if mode_clean not in _VALID_MODES:
        return _param_error(f"Unsupported mode {mode!r}; expected one of: {', '.join(sorted(_VALID_MODES))}", t0)

    period_clean = period.strip().lower()
    if period_clean not in _VALID_PERIODS:
        return _param_error(f"Unsupported period {period!r}; expected one of: {', '.join(sorted(_VALID_PERIODS))}", t0)

    sort_clean = sort.strip().lower()
    if sort_clean not in _VALID_SORTS:
        return _param_error(f"Unsupported sort {sort!r}; expected one of: {', '.join(sorted(_VALID_SORTS))}", t0)

    query_clean = query.strip()
    raw_tag = tag.strip().lower()
    clamped_limit = min(30, limit)
    site_url = _site_base_url(api_site)

    tags_list: list[str] = []
    if raw_tag:
        if mode_clean == "top_answerers":
            if ";" in raw_tag or ".." in raw_tag or not _TAG_RE.match(raw_tag):
                return _param_error(
                    f"Invalid tag {tag!r} for top_answerers mode; provide a single tag like 'forms', 'd3.js', or 'python'",
                    t0,
                )
            tags_list = [raw_tag]
        else:
            parts = [t.strip() for t in raw_tag.split(";") if t.strip()]
            if not parts or len(parts) > 5:
                return _param_error("tag must contain 1 to 5 semicolon-separated tags", t0)
            for part in parts:
                if ".." in part or not _TAG_RE.match(part):
                    return _param_error(f"Invalid Stack Exchange tag: {part!r}", t0)
            tags_list = parts

    if mode_clean == "top_answerers" and not tags_list:
        return _param_error("top_answerers mode requires a non-empty `tag` (e.g. tag='forms' or tag='d3.js')", t0)
    if mode_clean == "questions" and not query_clean and not tags_list:
        return _param_error("questions mode requires at least one of `query` or `tag`", t0)

    bucket = "top_answerers" if mode_clean == "top_answerers" else "search_advanced"
    api_key = load_env_key("STACKEXCHANGE_KEY") or load_env_key("STACKEXCHANGE_API_KEY")
    params: dict[str, Any] = {"site": api_site, "pagesize": clamped_limit}
    if api_key:
        params["key"] = api_key

    if mode_clean == "top_answerers":
        encoded_tag = urllib.parse.quote(tags_list[0], safe="")
        endpoint = f"{_SE_API_BASE}/tags/{encoded_tag}/top-answerers/{period_clean}"
    else:
        endpoint = f"{_SE_API_BASE}/search/advanced"
        params["sort"] = sort_clean
        params["order"] = "desc"
        if query_clean:
            params["q"] = query_clean
        if tags_list:
            params["tagged"] = ";".join(tags_list)

    try:
        # Serialize per-method dispatch with backoff check/update so concurrent callers never race past a backoff.
        with _bucket_lock(bucket):
            blocked_for = _enforce_backoff(bucket)
            if blocked_for > 0:
                wait_s = int(math.ceil(blocked_for))
                return Envelope(
                    ok=False,
                    source="qa.stackexchange",
                    stage="rate_limited",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error=f"Stack Exchange API backoff active for {bucket} ({wait_s}s remaining); retry after backoff expires.",
                    data={"site": api_site, "mode": mode_clean, "backoff_remaining_s": wait_s},
                ).finalize()

            r = httpx.get(endpoint, params=params, headers=_SE_UA, timeout=15.0)
            raw: dict[str, Any] | None = None
            try:
                parsed = r.json()
                if isinstance(parsed, dict):
                    raw = parsed
            except Exception:
                raw = None

            if raw is not None:
                _record_backoff(bucket, raw)

        if r.status_code >= 400:
            if raw and raw.get("error_message"):
                err_name = _clean_se_text(raw.get("error_name") or f"http_{r.status_code}")
                err_msg = _redact_key(_clean_se_text(raw.get("error_message")), api_key)
                stage = "rate_limited" if r.status_code in (429, 502, 503) or "throttle" in err_name.lower() else "stackexchange_error"
                return Envelope(
                    ok=False,
                    source="qa.stackexchange",
                    stage=stage,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error=f"Stack Exchange API error ({r.status_code} {err_name}): {err_msg}",
                    data={"site": api_site, "mode": mode_clean, "status_code": r.status_code},
                ).finalize()
            r.raise_for_status()

        if raw is None:
            return Envelope(
                ok=False,
                source="qa.stackexchange",
                stage="stackexchange_error",
                latency_ms=int((time.monotonic() - t0) * 1000),
                error="Stack Exchange API returned non-JSON payload",
            ).finalize()

        backoff_s = int(math.ceil(float(raw["backoff"]))) if isinstance(raw.get("backoff"), (int, float)) and not isinstance(raw.get("backoff"), bool) and raw["backoff"] > 0 else None
        quota_remaining = raw.get("quota_remaining")
        quota_max = raw.get("quota_max")
        has_more = bool(raw.get("has_more"))
        raw_items = (raw.get("items") or [])[:clamped_limit]

        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        attribution = f"Source: Stack Exchange Network ({site_url}) | Content licensed under CC BY-SA"

        if mode_clean == "top_answerers":
            md_lines = [
                f"# Stack Exchange Top Answerers: {api_site} / [{tags_list[0]}] ({period_clean})",
                attribution,
                "",
            ]
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                user = entry.get("user") if isinstance(entry.get("user"), dict) else {}
                name = _clean_se_text(user.get("display_name") or "unknown")
                user_id = user.get("user_id")
                user_url = str(user.get("link") or "").strip()
                if not user_url and user_id is not None:
                    user_url = f"{site_url}/users/{user_id}"
                rep = int(user.get("reputation") or 0)
                posts = int(entry.get("post_count") or 0)
                score = int(entry.get("score") or 0)
                accept_rate = user.get("accept_rate")
                rec = {
                    "display_name": name,
                    "user_id": user_id,
                    "reputation": rep,
                    "post_count": posts,
                    "score": score,
                    "accept_rate": accept_rate,
                    "url": user_url,
                    "site": api_site,
                    "tag": tags_list[0],
                }
                items.append(rec)
                if user_url:
                    citations.append(
                        Citation(
                            url=user_url,
                            title=f"[{api_site}/{tags_list[0]}] {name} (score={score}, posts={posts}, rep={rep})",
                            fetched_at=now,
                        )
                    )
                md_lines.append(
                    f"- {name} (score={score}, {posts} answers in [{tags_list[0]}], rep={rep:,}) — {user_url or site_url}"
                )
            if not items:
                md_lines.append("- No top answerers returned for this site/tag/period.")
            stage = "stackexchange_top_answerers"
        else:
            label_parts = [p for p in (query_clean, f"tags={';'.join(tags_list)}" if tags_list else "") if p]
            md_lines = [
                f"# Stack Exchange Questions ({api_site}): {' | '.join(label_parts)}",
                attribution,
                "",
            ]
            for q in raw_items:
                if not isinstance(q, dict):
                    continue
                title = _clean_se_text(q.get("title") or "")
                qid = q.get("question_id")
                link = str(q.get("link") or "").strip()
                if not link and qid is not None:
                    link = f"{site_url}/questions/{qid}"
                score = int(q.get("score") or 0)
                ans_count = int(q.get("answer_count") or 0)
                is_ans = bool(q.get("is_answered"))
                accepted_id = q.get("accepted_answer_id")
                views = int(q.get("view_count") or 0)
                q_tags = [_clean_se_text(t) for t in (q.get("tags") or []) if t]
                owner = q.get("owner") if isinstance(q.get("owner"), dict) else {}
                owner_name = _clean_se_text(owner.get("display_name") or "")
                owner_url = str(owner.get("link") or "").strip()
                owner_rep = owner.get("reputation")
                created = _epoch_to_date(q.get("creation_date"))
                license_str = _clean_se_text(q.get("content_license") or "CC BY-SA")
                rec = {
                    "question_id": qid,
                    "title": title,
                    "url": link,
                    "score": score,
                    "answer_count": ans_count,
                    "is_answered": is_ans,
                    "accepted_answer_id": accepted_id,
                    "view_count": views,
                    "tags": q_tags,
                    "owner_name": owner_name,
                    "owner_reputation": owner_rep,
                    "owner_url": owner_url,
                    "created": created,
                    "content_license": license_str,
                }
                items.append(rec)
                if link:
                    snippet = f"tags: {', '.join(q_tags[:5])}" + (f" | asked by {owner_name}" if owner_name else "")
                    citations.append(
                        Citation(
                            url=link,
                            title=f"[{api_site}] {title} ({score}v/{ans_count}a)",
                            fetched_at=now,
                            snippet=snippet[:200],
                        )
                    )
                accepted_flag = ", accepted" if accepted_id else ""
                tag_str = f" [{', '.join(q_tags[:4])}]" if q_tags else ""
                by_str = f" (by {owner_name}: {owner_url})" if owner_name and owner_url else (f" (by {owner_name})" if owner_name else "")
                md_lines.append(
                    f"- [{score}v/{ans_count}a{accepted_flag}{f' {created}' if created else ''}] {title}{tag_str}{by_str} — {link or site_url}"
                )
            if not items:
                md_lines.append("- No matching Stack Exchange questions found.")
            stage = "stackexchange_questions"

        data: dict[str, Any] = {
            "site": api_site,
            "site_url": site_url,
            "attribution": attribution,
            "mode": mode_clean,
            "query": query_clean,
            "tag": ";".join(tags_list),
            "period": period_clean if mode_clean == "top_answerers" else None,
            "sort": sort_clean if mode_clean == "questions" else None,
            "authenticated": bool(api_key),
            "count": len(items),
            "has_more": has_more,
            "quota_remaining": quota_remaining,
            "quota_max": quota_max,
            "items": items,
        }
        if backoff_s is not None:
            data["backoff_seconds"] = backoff_s

        return Envelope(
            ok=True,
            source="qa.stackexchange",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=citations,
            data=data,
            markdown="\n".join(md_lines),
        ).finalize()
    except Exception as exc:
        return Envelope(
            ok=False,
            source="qa.stackexchange",
            latency_ms=int((time.monotonic() - t0) * 1000),
            error=_redact_key(str(exc), api_key),
        ).finalize()
