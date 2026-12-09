"""Local Markdown recall with explicit project buckets and context-deny rules.

This is an application filter, not an OS security boundary. Separate state
directories and filesystem permissions are required for mutually untrusted users.
"""
from __future__ import annotations

import os
import contextlib
import json
import pathlib
import re
import sqlite3
import time
from typing import Any

from rgw.core.cache import DEFAULT_STATE_DIR

DEFAULT_PROJECTS_ROOT = pathlib.Path.home() / "projects"

TARGET_FILENAMES = {
    "RESEARCH.md",
    "PLAN.md",
    "SYNTHESIS.md",
    "RESEARCH-SYNTHESIS.md",
    "IMPLEMENTATION-PLAN.md",
    "VERIFIED-CORRECTIONS.md",
    "DECISIONS.md",
    "BRIEF.md",
}

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "backups",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".next",
}

SECRET_NAME_TOKENS = (".env", "secret", "credential", "token", "password", "keychain", "private_key")

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{1,}")


class VentureFirewallError(PermissionError):
    """A local recall policy denied access to a bucket."""


def _load_policy() -> dict:
    filename = os.environ.get("RGW_RECALL_POLICY", "").strip()
    if not filename:
        return {"projects": {}, "deny": []}
    try:
        policy = json.loads(pathlib.Path(filename).expanduser().read_text())
        projects = policy.get("projects", {})
        denies = policy.get("deny", [])
        if not isinstance(projects, dict) or not isinstance(denies, list):
            raise ValueError("projects must be an object; deny must be a list")
        if any(not isinstance(k, str) or not isinstance(v, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", v) for k, v in projects.items()):
            raise ValueError("invalid project/bucket mapping")
        for rule in denies:
            if not isinstance(rule, dict) or any(not isinstance(rule.get(k), list) or not rule[k] or any(not isinstance(x, str) or not x for x in rule[k]) for k in ("contexts", "buckets")):
                raise ValueError("deny rules require nonempty contexts and buckets lists")
        return {"projects": projects, "deny": denies}
    except (ValueError, OSError, AttributeError) as exc:
        raise VentureFirewallError(f"Recall policy could not be loaded: {exc}") from exc


def classify_venture(project_name: str) -> str:
    """Exact folder mapping only; unmapped projects are excluded by default."""
    return _load_policy()["projects"].get(project_name, "unclassified")


def _denied_buckets(policy: dict, cwd=None, hermes_home=None) -> set[str]:
    context = str(pathlib.Path(cwd or os.getcwd()).resolve()).lower() + "\n" + str(hermes_home if hermes_home is not None else os.environ.get("HERMES_HOME", "")).lower()
    return {bucket for rule in policy["deny"] if any(marker.lower() in context for marker in rule["contexts"]) for bucket in rule["buckets"]}


def _staleness_flag(age_days: float) -> str:
    if age_days <= 14.0:
        return "fresh"
    if age_days <= 60.0:
        return "aging"
    return "stale"


def _should_index_file(path: pathlib.Path, proj_root: pathlib.Path) -> bool:
    try:
        rel_parts = path.relative_to(proj_root).parts
    except ValueError:
        return False
    if len(rel_parts) > 3:
        return False
    if any(part in SKIP_DIRS for part in rel_parts):
        return False
    low_name = path.name.lower()
    if any(tok in low_name for tok in SECRET_NAME_TOKENS):
        return False
    return path.name in TARGET_FILENAMES or "research" in low_name


def _chunk_markdown(text: str, default_heading: str, max_chunk_chars: int = 1200) -> list[tuple[str, str]]:
    """Split Markdown by ## / ### headings into compact FTS5 chunks."""
    chunks: list[tuple[str, str]] = []
    cur_heading = default_heading
    buf: list[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len
        body = "\n".join(buf).strip()
        if body:
            # Split overly long sections cleanly into bounded windows
            if len(body) <= max_chunk_chars:
                chunks.append((cur_heading, body))
            else:
                for start in range(0, len(body), max_chunk_chars):
                    part = body[start : start + max_chunk_chars].strip()
                    if part:
                        chunks.append((cur_heading, part))
        buf = []
        buf_len = 0

    for ln in text.splitlines():
        m = _HEADING_RE.match(ln.strip())
        if m:
            flush()
            cur_heading = m.group(2).strip()[:160]
            continue
        buf.append(ln)
        buf_len += len(ln) + 1
        if buf_len >= max_chunk_chars * 2:
            flush()
    flush()
    return chunks


def _build_fts_query(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return ""
    # Safe quoted OR-friendly FTS5 matching with BM25 weighting
    escaped = [f'"{t.replace(chr(34), "")}"' for t in tokens[:10]]
    return " OR ".join(escaped)


class RecallIndex:
    def __init__(
        self,
        state_dir: pathlib.Path | None = None,
        projects_root: pathlib.Path | None = None,
    ) -> None:
        self.state_dir = pathlib.Path(state_dir) if state_dir else DEFAULT_STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "recall.db"
        env_root = (os.environ.get("RGW_PROJECTS_ROOT") or "").strip()
        self.projects_root = pathlib.Path(projects_root) if projects_root else (pathlib.Path(env_root).expanduser() if env_root else DEFAULT_PROJECTS_ROOT)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS indexed_files (
                    path TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    venture TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    size INT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS research_fts USING fts5(
                    path UNINDEXED,
                    project,
                    venture UNINDEXED,
                    heading,
                    body,
                    mtime UNINDEXED,
                    tokenize='porter unicode61'
                )
                """
            )

    def sync_index(self, *, rebuild: bool = False) -> dict[str, Any]:
        """Incrementally index (or rebuild) research Markdown files under projects_root."""
        t0 = time.monotonic()
        if not self.projects_root.exists():
            return {"ok": False, "error": f"Projects root does not exist: {self.projects_root}"}

        discovered: dict[str, tuple[str, str, float, int]] = {}
        for proj in sorted(self.projects_root.iterdir()):
            if proj.is_symlink() or not proj.is_dir() or proj.name.startswith(".") or proj.name in SKIP_DIRS:
                continue
            venture = classify_venture(proj.name)
            base_depth = len(proj.parts)
            for dirpath, dirnames, filenames in os.walk(proj):
                cur = pathlib.Path(dirpath)
                depth = len(cur.parts) - base_depth
                # Prune heavy/hidden directories BEFORE descending (prevents scanning node_modules/.venv)
                if depth >= 2:
                    dirnames[:] = []
                else:
                    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".") and not (cur / d).is_symlink()]
                for fname in filenames:
                    if not fname.endswith(".md"):
                        continue
                    p = cur / fname
                    if p.is_symlink() or not _should_index_file(p, proj):
                        continue
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if st.st_size > 2 * 1024 * 1024:
                        continue
                    discovered[str(p)] = (proj.name, venture, float(st.st_mtime), int(st.st_size))

        added_or_updated = 0
        removed = 0
        chunks_written = 0

        with contextlib.closing(self._connect()) as conn, conn:
            if rebuild:
                conn.execute("DELETE FROM indexed_files")
                conn.execute("DELETE FROM research_fts")

            existing = {
                row[0]: (row[1], row[2], row[3])
                for row in conn.execute("SELECT path, mtime, size, venture FROM indexed_files").fetchall()
            }

            # Remove deleted files
            stale_paths = [p for p in existing if p not in discovered]
            for sp in stale_paths:
                conn.execute("DELETE FROM indexed_files WHERE path = ?", (sp,))
                conn.execute("DELETE FROM research_fts WHERE path = ?", (sp,))
                removed += 1

            # Insert / update changed files
            for fpath, (proj_name, venture, mtime, size) in discovered.items():
                prev = existing.get(fpath)
                if not rebuild and prev and abs(prev[0] - mtime) < 1e-6 and prev[1] == size and prev[2] == venture:
                    continue
                try:
                    text = pathlib.Path(fpath).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                conn.execute("DELETE FROM research_fts WHERE path = ?", (fpath,))
                chunks = _chunk_markdown(text, default_heading=pathlib.Path(fpath).name)
                for heading, body in chunks:
                    conn.execute(
                        "INSERT INTO research_fts (path, project, venture, heading, body, mtime) VALUES (?, ?, ?, ?, ?, ?)",
                        (fpath, proj_name, venture, heading, body, mtime),
                    )
                    chunks_written += 1
                conn.execute(
                    "INSERT OR REPLACE INTO indexed_files (path, project, venture, mtime, size) VALUES (?, ?, ?, ?, ?)",
                    (fpath, proj_name, venture, mtime, size),
                )
                added_or_updated += 1

            total_files = conn.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0]
            total_chunks = conn.execute("SELECT COUNT(*) FROM research_fts").fetchone()[0]

        return {
            "ok": True,
            "db_path": str(self.db_path),
            "projects_root": str(self.projects_root),
            "total_files": int(total_files),
            "total_chunks": int(total_chunks),
            "updated_files": added_or_updated,
            "removed_files": removed,
            "chunks_written": chunks_written,
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    def search(
        self,
        query: str,
        *,
        venture: str | None = None,
        max_age_days: int | None = None,
        limit: int = 8,
        auto_sync: bool = True,
        cwd: str | pathlib.Path | None = None,
        hermes_home: str | None = None,
    ) -> dict[str, Any]:
        """Search prior research chunks with strict venture/client firewall enforcement."""
        t0 = time.monotonic()
        policy = _load_policy()
        denied = _denied_buckets(policy, cwd, hermes_home)
        req_venture = (venture or "").strip().lower() or None
        if req_venture in denied:
            raise VentureFirewallError(f"Recall policy blocks bucket {req_venture!r} in this context")
        if auto_sync:
            self.sync_index()

        fts_q = _build_fts_query(query)
        if not fts_q:
            return {"ok": True, "query": query, "count": 0, "items": [], "latency_ms": 0}

        now_ts = time.time()
        where_clauses = ["research_fts MATCH ?"]
        sql_params: list[Any] = [fts_q]

        if req_venture:
            where_clauses.append("venture = ?")
            sql_params.append(req_venture)
        else:
            # Default: exclude ALL client_* buckets to prevent accidental cross-client leakage
            where_clauses.append("venture NOT GLOB 'client_*' AND venture != 'unclassified'")

        for bucket in sorted(denied):
            where_clauses.append("venture != ?")
            sql_params.append(bucket)

        if max_age_days is not None and max_age_days > 0:
            cutoff = now_ts - (max_age_days * 86400.0)
            where_clauses.append("mtime >= ?")
            sql_params.append(cutoff)

        capped = min(max(int(limit or 8), 1), 25)
        # Dedupe (path, heading) in SQL BEFORE the LIMIT: a long section split into many
        # windows must not fill every row.  SQLite bare columns with MIN() come from the
        # best-ranked window of each group; snippet() then runs only for those winners.
        # MATERIALIZED keeps the FTS5 auxiliary function out of the aggregate.
        sql = f"""
            WITH hits AS MATERIALIZED (
                SELECT rowid AS rid, path, heading, mtime, bm25(research_fts, 1.0, 2.0, 0.0, 3.0, 1.0, 0.0) AS rank
                FROM research_fts
                WHERE {' AND '.join(where_clauses)}
            ),
            best AS (
                SELECT rid, MIN(rank) AS rank FROM hits GROUP BY path, heading ORDER BY rank ASC, mtime DESC LIMIT ?
            )
            SELECT path, project, venture, heading, snippet(research_fts, 4, '[', ']', ' ... ', 28), mtime, best.rank
            FROM research_fts JOIN best ON research_fts.rowid = best.rid
            WHERE research_fts MATCH ?
            ORDER BY best.rank ASC, mtime DESC
        """
        sql_params += [capped, fts_q]

        with contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, sql_params).fetchall()

        items: list[dict[str, Any]] = []
        for fpath, project, vbucket, heading, snip, mtime, rank in rows:
            # Extra code-level defense against any unexpected leakage
            if vbucket in denied:
                continue
            if not req_venture and (str(vbucket).startswith("client_") or vbucket == "unclassified"):
                continue
            age_days = max(0.0, (now_ts - float(mtime)) / 86400.0)
            items.append(
                {
                    "project": project,
                    "venture": vbucket,
                    "path": fpath,
                    "heading": heading,
                    "age_days": round(age_days, 1),
                    "staleness": _staleness_flag(age_days),
                    "score": round(float(rank), 4),
                    "snippet": " ".join(str(snip or "").split())[:320],
                }
            )
            if len(items) >= capped:
                break

        return {
            "ok": True,
            "query": query,
            "venture_filter": req_venture or "non_client_default",
            "context_filter_active": bool(denied),
            "count": len(items),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "items": items,
        }
