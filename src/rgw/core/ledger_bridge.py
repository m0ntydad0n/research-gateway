"""Direct rgw -> grounded-citations ledger bridge (schema v1 compatible).

Writes verified URLs, titles, timestamps, source_tier and retrieved_body into the
citation ledger.json, reusing rgw.research.sources' URL normalization, O_EXCL lockfile,
load/save and max(id)+1 id rule.  ``artifact_path``/``content_hash`` are written only
for a page whose body was actually read (``web.read`` with a non-thin body), so
``sources.py quote`` can bind a quote to the exact bytes that source id read.
"""
from __future__ import annotations

import os
import pathlib
from typing import Any, TypeGuard

from rgw.core.models import Envelope, utc_now_iso
from rgw.core.source_tiers import classify_source_tier
from rgw.research.sources import _LedgerLock, load_ledger, normalize_url, save_ledger

# Sources whose citations represent directly fetched full bodies (not mere search snippets)
BODY_RETRIEVAL_SOURCES = {"web.read"}
# Listings of other documents (search results, feeds, aggregators, recipes that combine them):
# an entry first known from one of these was seen as a title/snippet, not read.
LISTING_SOURCES = {
    "news.gdelt", "hn.search", "qa.stackexchange", "forum.discourse", "media.podcasts",
    "books.openlibrary", "web.feed_read", "github.search", "social.bluesky",
    "social.reddit_public", "social.reddit_search", "social.youtube_search",
}


def _is_snippet_source(source: str) -> bool:
    return source.startswith(("search.", "recipe.")) or source in LISTING_SOURCES


def _load_ledger(path: pathlib.Path) -> dict[str, Any]:
    # sources.load_ledger exits the process on a corrupt ledger (CLI semantics); library
    # callers (router, daemon, MCP server) get an ordinary exception instead.
    try:
        return load_ledger(path)
    except SystemExit as exc:
        raise ValueError(str(exc)) from None


def resolve_rgw_ledger_path(explicit: pathlib.Path | str | None = None) -> pathlib.Path | None:
    """Resolve ledger path from explicit --ledger flag or RGW_CITATION_LEDGER env var.

    Deliberately does NOT read HERMES_CITATION_LEDGER implicitly so ad-hoc CLI calls
    never pollute an unrelated session's ledger unless explicitly opted in.
    """
    if explicit:
        return pathlib.Path(explicit).expanduser()
    env = (os.environ.get("RGW_CITATION_LEDGER") or "").strip()
    if env:
        return pathlib.Path(env).expanduser()
    return None


def _is_web_url(u: Any) -> TypeGuard[str]:
    return isinstance(u, str) and (u.startswith("http://") or u.startswith("https://"))


def register_envelope_to_ledger(
    env: Envelope,
    ledger_path: pathlib.Path | str,
    *,
    retrieved_body: bool | None = None,
) -> list[dict[str, Any]]:
    """Register an Envelope's citations into a grounded-citations ledger.json.

    Returns list of {"id": int, "url": str, "title": str, "retrieved_body": bool}.
    """
    if not env.ok:
        return []

    path = pathlib.Path(ledger_path).expanduser()
    data = env.data if isinstance(env.data, dict) else {}
    # A thin/empty read (login wall, app shell, redirect stub) is not a read body.
    is_body = retrieved_body if retrieved_body is not None else (
        env.source in BODY_RETRIEVAL_SOURCES
        and bool(env.raw_artifact_path)
        and not data.get("thin_or_empty_warning")
    )

    # Build candidate records from citations (deduplicated by normalized URL)
    candidates: list[dict[str, Any]] = []
    seen_norm: set[str] = set()
    for c in env.citations:
        norm = normalize_url(c.url)
        if not norm or not (norm.startswith("http://") or norm.startswith("https://") or norm.startswith("file://")):
            continue
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        candidates.append(
            {
                "url": norm,
                "title": (c.title or "").strip(),
                "source_tier": c.source_tier or classify_source_tier(env.source, norm),
                "fetched_at": c.fetched_at or env.fetched_at or utc_now_iso(),
            }
        )

    # Fallback for web.read / single-URL envelopes if citations list was empty
    if not candidates:
        u = data.get("final_url") or data.get("url")
        if _is_web_url(u):
            norm = normalize_url(u)
            candidates.append(
                {
                    "url": norm,
                    "title": str(data.get("title") or "").strip(),
                    "source_tier": env.source_tier or classify_source_tier(env.source, norm),
                    "fetched_at": env.fetched_at or utc_now_iso(),
                }
            )

    if not candidates:
        return []

    # A read that redirected: the id the agent already holds is the requested URL's.
    requested = data.get("requested_url") if env.source in BODY_RETRIEVAL_SOURCES else None
    redirected_from = normalize_url(requested) if _is_web_url(requested) else None
    if redirected_from in seen_norm:
        redirected_from = None

    assigned: list[dict[str, Any]] = []

    def _upgrade(existing: dict[str, Any], cand: dict[str, Any]) -> None:
        # Upgrade metadata without changing assigned ID
        current = existing.get("title") or ""
        placeholder = str(current).startswith("[untitled]")
        if cand["title"] and (not current or (placeholder and not cand["title"].startswith("[untitled]"))):
            existing["title"] = cand["title"]
        if cand["source_tier"] and not existing.get("source_tier"):
            existing["source_tier"] = cand["source_tier"]
        if is_body:
            existing["retrieved_body"] = True
            existing.pop("snippet_only", None)
            if env.raw_artifact_path:
                existing["artifact_path"] = env.raw_artifact_path
            if env.content_hash:
                existing["content_hash"] = env.content_hash
        assigned.append(
            {
                "id": int(existing["id"]),
                "url": existing["url"],
                "title": existing.get("title", ""),
                "retrieved_body": bool(existing.get("retrieved_body", False)),
            }
        )

    with _LedgerLock(path):
        ledger = _load_ledger(path)
        sources: list[dict[str, Any]] = ledger["sources"]
        by_url = {s["url"]: s for s in sources}
        next_id = max((int(s.get("id", 0)) for s in sources), default=0) + 1

        if redirected_from and redirected_from in by_url:
            _upgrade(by_url[redirected_from], candidates[0])
            if is_body:
                by_url[redirected_from]["read_url"] = candidates[0]["url"]  # what was actually read

        for cand in candidates:
            url = cand["url"]
            existing = by_url.get(url)
            if existing is not None:
                _upgrade(existing, cand)
                if redirected_from and is_body:
                    existing.setdefault("redirected_from", redirected_from)
                continue
            rec: dict[str, Any] = {
                "id": next_id,
                "url": url,
                "title": cand["title"],
                "added_at": cand["fetched_at"],
                "source_tier": cand["source_tier"],
                "retrieved_body": bool(is_body),
            }
            if is_body:
                if env.raw_artifact_path:
                    rec["artifact_path"] = env.raw_artifact_path
                if env.content_hash:
                    rec["content_hash"] = env.content_hash
                if redirected_from:
                    rec["redirected_from"] = redirected_from
            elif _is_snippet_source(env.source):
                rec["snippet_only"] = True
            sources.append(rec)
            by_url[url] = rec
            assigned.append({"id": next_id, "url": url, "title": rec["title"], "retrieved_body": rec["retrieved_body"]})
            next_id += 1

        save_ledger(path, ledger)

    return assigned
