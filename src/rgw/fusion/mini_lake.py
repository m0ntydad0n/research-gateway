"""Read-only Mini NAS DuckDB Parquet query runner.

Executes allowlisted SELECT/WITH queries in DuckDB `:memory:` over SSH against
`/Volumes/archive/pdw/lake/*.parquet` on host `mini` (configurable via `RGW_MINI_SSH_HOST`).
Strictly read-only: rejects DDL/DML/COPY/ATTACH keywords and any table outside the lake dir.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from typing import Any, Callable

from rgw.core.models import utc_now_iso

_DEFAULT_SSH_HOST = "mini"
_DEFAULT_LAKE_DIR = "/Volumes/archive/pdw/lake"
_DEFAULT_MINI_PYTHONS = (
    "/Users/monty/projects/aeo-ops/.venv/bin/python",
    "python3",
)

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|COPY|EXPORT|IMPORT|ATTACH|DETACH|INSTALL|LOAD|PRAGMA|CALL)\b",
    re.IGNORECASE,
)
_TABLE_REF_RE = re.compile(r"@([A-Za-z0-9_.-]+\.parquet)")


def expand_lake_sql(sql: str, lake_dir: str = _DEFAULT_LAKE_DIR) -> tuple[str, list[str]]:
    """Validate read-only SQL and expand `@table.parquet` references to allowlisted lake paths."""
    cleaned = (sql or "").strip().rstrip(";")
    if not cleaned:
        raise ValueError("Empty SQL query")
    if _FORBIDDEN_SQL_RE.search(cleaned):
        raise ValueError("Read-only violation: forbidden SQL keyword detected")
    head = cleaned.lstrip().split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH"):
        raise ValueError(f"Read-only violation: query must start with SELECT or WITH (got {head})")
    if ";" in cleaned:
        raise ValueError("Read-only violation: multi-statement SQL is not allowed")

    tables: list[str] = []
    base_dir = lake_dir.rstrip("/")

    def _sub(match: re.Match[str]) -> str:
        fname = match.group(1)
        if ".." in fname or "/" in fname or "\\" in fname:
            raise ValueError(f"Invalid parquet filename: {fname}")
        tables.append(fname)
        return f"{base_dir}/{fname}"

    expanded = _TABLE_REF_RE.sub(_sub, cleaned)
    return expanded, sorted(set(tables))


def run_mini_sql(
    sql: str,
    *,
    ssh_host: str | None = None,
    lake_dir: str | None = None,
    timeout_s: int = 90,
    runner: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a validated read-only DuckDB query on Mini against `/Volumes/archive/pdw/lake`.

    Returns {ok, columns, rows, row_count, tables, sql_sha256, content_sha256, observed_at, error}.
    """
    observed_at = utc_now_iso()
    host = ssh_host or os.environ.get("RGW_MINI_SSH_HOST", _DEFAULT_SSH_HOST)
    ldir = lake_dir or os.environ.get("RGW_MINI_LAKE_DIR", _DEFAULT_LAKE_DIR)
    expanded_sql, tables = expand_lake_sql(sql, lake_dir=ldir)
    sql_sha = hashlib.sha256(expanded_sql.encode("utf-8")).hexdigest()

    if runner is not None:
        res = runner(expanded_sql)
        raw_json = json.dumps(res, sort_keys=True, default=str)
        return {
            "ok": bool(res.get("ok", True)),
            "columns": list(res.get("columns") or []),
            "rows": list(res.get("rows") or []),
            "row_count": len(res.get("rows") or []),
            "tables": tables,
            "sql_sha256": sql_sha,
            "content_sha256": hashlib.sha256(raw_json.encode("utf-8")).hexdigest(),
            "observed_at": observed_at,
            "error": res.get("error"),
        }

    remote_script = (
        "import json, sys, duckdb\n"
        "sql = sys.stdin.read()\n"
        "con = duckdb.connect(':memory:', config={'temp_directory': ''})\n"
        "con.execute('SET enable_progress_bar = false')\n"
        "cur = con.execute(sql)\n"
        "cols = [d[0] for d in cur.description]\n"
        "rows = cur.fetchall()\n"
        "print('RGW_JSON:' + json.dumps({'ok': True, 'columns': cols, 'rows': rows}, default=str))\n"
    )
    b64_script = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    runner_one_liner = f"import base64; exec(base64.b64decode('{b64_script}'))"
    py_probe = " || ".join(
        f"(test -x {p} && {p} -c \"{runner_one_liner}\")"
        if p.startswith("/")
        else f"({p} -c \"{runner_one_liner}\")"
        for p in _DEFAULT_MINI_PYTHONS
    )
    cmd = ["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", host, py_probe]
    try:
        proc = subprocess.run(
            cmd,
            input=expanded_sql,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except Exception as exc:
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "tables": tables,
            "sql_sha256": sql_sha,
            "content_sha256": hashlib.sha256(str(exc).encode("utf-8")).hexdigest(),
            "observed_at": observed_at,
            "error": str(exc),
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"ssh exit {proc.returncode}").strip()
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "tables": tables,
            "sql_sha256": sql_sha,
            "content_sha256": hashlib.sha256(err.encode("utf-8")).hexdigest(),
            "observed_at": observed_at,
            "error": err[:600],
        }

    raw_out = (proc.stdout or "").strip()
    json_line = None
    for line in reversed(raw_out.splitlines()):
        if line.startswith("RGW_JSON:"):
            json_line = line[len("RGW_JSON:"):]
            break
    if json_line is None:
        json_line = raw_out
    try:
        parsed = json.loads(json_line)
    except Exception as exc:
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "tables": tables,
            "sql_sha256": sql_sha,
            "content_sha256": hashlib.sha256(raw_out.encode("utf-8")).hexdigest(),
            "observed_at": observed_at,
            "error": f"Invalid JSON from Mini DuckDB: {exc} ({raw_out[:200]})",
        }
    return {
        "ok": bool(parsed.get("ok", True)),
        "columns": list(parsed.get("columns") or []),
        "rows": list(parsed.get("rows") or []),
        "row_count": len(parsed.get("rows") or []),
        "tables": tables,
        "sql_sha256": sql_sha,
        "content_sha256": hashlib.sha256(raw_out.encode("utf-8")).hexdigest(),
        "observed_at": observed_at,
        "error": parsed.get("error"),
    }
