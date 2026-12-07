"""Direct rgw -> grounded-citations ledger bridge (schema v1 compatible).

Writes verified URLs, titles, timestamps, source_tier, retrieved_body, artifact_path,
and content_hash straight into grounded-citations' ledger.json using the exact same
URL normalization and O_EXCL lockfile semantics as sources.py.
"""
from __future__ import annotations

import json
import os
import pathlib
import time
from typing import Any

from rgw.core.models import Envelope, utc_now_iso
from rgw.core.source_tiers import classify_source_tier

SCHEMA_VERSION = 1

# Sources whose citations represent directly fetched full bodies (not mere search snippets)
BODY_RETRIEVAL_SOURCES = {"web.read"}


def normalize_url(url: str) -> str:
    """Match grounded-citations/scripts/sources.py normalize_url exactly."""
    u = (url or "").strip()
    if "#" in u:
        u = u.split("#", 1)[0]
    stripped = u.rstrip("/")
    return stripped or u


class _LedgerLock:
    """Cross-process O_EXCL lockfile identical to sources.py."""

    def __init__(self, path: pathlib.Path, timeout: float = 5.0) -> None:
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        self.timeout = timeout
        self.fd: int | None = None

    def __enter__(self) -> "_LedgerLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Citation ledger is locked: {self.lock_path}")
                time.sleep(0.05)

    def __exit__(self, *_exc: object) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        try:
            self.lock_path.unlink()
        except OSError:
            pass


def _load_ledger(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": SCHEMA_VERSION, "sources": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ValueError(f"Invalid citation ledger format at {path}")
    return data


def _save_ledger(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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
    is_body = retrieved_body if retrieved_body is not None else (env.source in BODY_RETRIEVAL_SOURCES and bool(env.raw_artifact_path))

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
    if not candidates and isinstance(env.data, dict):
        u = env.data.get("final_url") or env.data.get("url")
        if isinstance(u, str) and (u.startswith("http://") or u.startswith("https://")):
            norm = normalize_url(u)
            candidates.append(
                {
                    "url": norm,
                    "title": str(env.data.get("title") or "").strip(),
                    "source_tier": env.source_tier or classify_source_tier(env.source, norm),
                    "fetched_at": env.fetched_at or utc_now_iso(),
                }
            )

    if not candidates:
        return []

    assigned: list[dict[str, Any]] = []
    with _LedgerLock(path):
        ledger = _load_ledger(path)
        sources: list[dict[str, Any]] = ledger["sources"]
        by_url = {s["url"]: s for s in sources}
        next_id = max((int(s.get("id", 0)) for s in sources), default=0) + 1

        for cand in candidates:
            url = cand["url"]
            existing = by_url.get(url)
            if existing is not None:
                # Upgrade metadata without changing assigned ID
                if cand["title"] and not existing.get("title"):
                    existing["title"] = cand["title"]
                if cand["source_tier"] and not existing.get("source_tier"):
                    existing["source_tier"] = cand["source_tier"]
                if is_body:
                    existing["retrieved_body"] = True
                if env.raw_artifact_path and (is_body or not existing.get("artifact_path")):
                    existing["artifact_path"] = env.raw_artifact_path
                if env.content_hash and (is_body or not existing.get("content_hash")):
                    existing["content_hash"] = env.content_hash
                assigned.append(
                    {
                        "id": int(existing["id"]),
                        "url": url,
                        "title": existing.get("title", ""),
                        "retrieved_body": bool(existing.get("retrieved_body", False)),
                    }
                )
            else:
                rec: dict[str, Any] = {
                    "id": next_id,
                    "url": url,
                    "title": cand["title"],
                    "added_at": cand["fetched_at"],
                    "source_tier": cand["source_tier"],
                    "retrieved_body": bool(is_body),
                }
                if env.raw_artifact_path:
                    rec["artifact_path"] = env.raw_artifact_path
                if env.content_hash:
                    rec["content_hash"] = env.content_hash
                sources.append(rec)
                by_url[url] = rec
                assigned.append(
                    {
                        "id": next_id,
                        "url": url,
                        "title": rec["title"],
                        "retrieved_body": rec["retrieved_body"],
                    }
                )
                next_id += 1

        _save_ledger(path, ledger)

    return assigned
