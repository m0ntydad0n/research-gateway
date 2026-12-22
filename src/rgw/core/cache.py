"""SQLite WAL response cache + raw artifact disk store."""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import sqlite3
from typing import Any

DEFAULT_STATE_DIR = pathlib.Path(os.environ.get("RGW_STATE_DIR", pathlib.Path.home() / ".local" / "share" / "rgw"))


# Earlier handlers could cache upstream errors as successful empty results.
# Only invalidate the affected free responses; never cause a paid retry.
_VALIDATED_REPLIES = {
    "research.wikidata", "books.openlibrary", "web.google_intel", "health.fda_trials",
    "gov.census_legal", "research.datacite", "social.bluesky", "news.gdelt", "hn.search",
    "media.podcasts", "org.nonprofit_990", "security.cve_osv_kev",
}


_PAGE_REPLIES = {"web.google_intel", "research.wikidata", "news.gdelt", "media.podcasts",
                 "gov.census_legal", "books.openlibrary", "social.bluesky"}


def make_cache_key(source: str, params: dict[str, Any]) -> str:
    payload: dict[str, Any] = {"s": source, "p": params}
    if source in _VALIDATED_REPLIES:
        payload["reply_version"] = 3 if source in _PAGE_REPLIES else 2
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CacheStore:
    def __init__(self, state_dir: pathlib.Path | None = None) -> None:
        self.state_dir = pathlib.Path(state_dir) if state_dir else DEFAULT_STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir = self.state_dir / "artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "state.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    cache_key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    status INT NOT NULL,
                    payload_json TEXT NOT NULL,
                    artifact_path TEXT,
                    fetched_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at);")

    def write_artifact(self, content: str, *, suffix: str = ".txt", prefix: str = "art") -> str:
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        day_dir = self.artifacts_dir / day
        day_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:16]
        path = day_dir / f"{prefix}-{digest}{suffix}"
        path.write_text(content, encoding="utf-8")
        return str(path)

    def get(self, cache_key: str) -> dict[str, Any] | None:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT payload_json, artifact_path, fetched_at, expires_at, status
                FROM cache_entries
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if not row:
            return None
        payload_json, artifact_path, fetched_at, expires_at, status = row
        if expires_at <= now_iso:
            return None
        data = json.loads(payload_json)
        data["cached"] = True
        data["cost_usd"] = 0.0  # a hit spends nothing; totals and receipts must not re-count it
        data["latency_ms"] = 1
        data["fetched_at"] = fetched_at
        if artifact_path and not data.get("raw_artifact_path"):
            data["raw_artifact_path"] = artifact_path
        return data

    def set(
        self,
        cache_key: str,
        source: str,
        payload: dict[str, Any],
        *,
        ttl_s: int,
        status: int = 200,
        artifact_path: str | None = None,
        content_hash: str = "",
    ) -> None:
        if ttl_s <= 0:
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        fetched_at = payload.get("fetched_at") or now.isoformat()
        expires_at = (now + datetime.timedelta(seconds=ttl_s)).isoformat()
        payload_json = json.dumps(payload, ensure_ascii=False)
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cache_entries
                (cache_key, source, status, payload_json, artifact_path, fetched_at, expires_at, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cache_key, source, status, payload_json, artifact_path, fetched_at, expires_at, content_hash),
            )

    def stats(self) -> dict[str, Any]:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with contextlib.closing(self._connect()) as conn:
            total = conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM cache_entries WHERE expires_at > ?", (now_iso,)).fetchone()[0]
            by_source = conn.execute(
                "SELECT source, COUNT(*) FROM cache_entries WHERE expires_at > ? GROUP BY source ORDER BY COUNT(*) DESC",
                (now_iso,),
            ).fetchall()
        return {"db_path": str(self.db_path), "total_entries": total, "active_entries": active, "by_source": dict(by_source)}

    def purge_expired(self) -> int:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with contextlib.closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM cache_entries WHERE expires_at <= ?", (now_iso,))
            return cur.rowcount
