"""Atomic SQLite micro-USD spend ledger and HTTP 402 circuit breaker.

Caps (daily and per-run) are host-side configuration only — never raised by
LLM tool arguments. Reservations execute inside BEGIN IMMEDIATE transactions
so concurrent subagents cannot overshoot caps.

Run-cap scope is the run_id: one per CLI process (unless RGW_RUN_ID or --run-id is set), per
daemon request when the client passes run_id (else the daemon's lifetime), and the whole server
lifetime for the MCP server (its run cap is cumulative until restart; the run sum has no day filter).
"""
from __future__ import annotations

import contextlib
import datetime
import os
import pathlib
import sqlite3
from typing import Any

from rgw.core.cache import DEFAULT_STATE_DIR

MICROS_PER_USD = 1_000_000


class BudgetExceededError(RuntimeError):
    """Raised when a paid call would exceed daily or per-run spend caps."""


class ProviderCircuitOpenError(RuntimeError):
    """Raised when a provider circuit breaker has tripped (e.g. HTTP 402)."""


def usd_to_micros(usd: float) -> int:
    return int(round(max(0.0, usd) * MICROS_PER_USD))


def micros_to_usd(micros: int) -> float:
    return round(micros / MICROS_PER_USD, 6)


class SpendLedger:
    def __init__(
        self,
        state_dir: pathlib.Path | None = None,
        *,
        daily_cap_usd: float | None = None,
        run_cap_usd: float | None = None,
    ) -> None:
        self.state_dir = pathlib.Path(state_dir) if state_dir else DEFAULT_STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "state.db"
        self.daily_cap_micros = usd_to_micros(
            daily_cap_usd if daily_cap_usd is not None else float(os.environ.get("RGW_DAILY_CAP_USD", "2.00"))
        )
        self.run_cap_micros = usd_to_micros(
            run_cap_usd if run_cap_usd is not None else float(os.environ.get("RGW_RUN_CAP_USD", "0.50"))
        )
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        """Autocommit connection; callers close it (``with closing(...)`` or ``finally``)."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spend_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    reserved_micros INT NOT NULL,
                    settled_micros INT NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    http_status INT,
                    created_at TEXT NOT NULL,
                    day_utc TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_spend_day ON spend_ledger(day_utc, status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_spend_run ON spend_ledger(run_id, status);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_circuit (
                    provider TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    tripped_reason TEXT,
                    tripped_at TEXT
                )
                """
            )

    def is_circuit_open(self, provider: str) -> tuple[bool, str]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT state, tripped_reason FROM provider_circuit WHERE provider = ?",
                (provider,),
            ).fetchone()
        if row and row[0] == "OPEN":
            return True, row[1] or "circuit open"
        return False, ""

    def trip_circuit(self, provider: str, reason: str) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO provider_circuit (provider, state, tripped_reason, tripped_at)
                    VALUES (?, 'OPEN', ?, ?)
                    """,
                    (provider, reason, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def reset_circuit(self, provider: str) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("DELETE FROM provider_circuit WHERE provider = ?", (provider,))

    def reserve(
        self,
        *,
        run_id: str,
        source: str,
        provider: str,
        tier: str,
        estimated_usd: float,
        allow_paid: bool = False,
    ) -> int:
        est_micros = usd_to_micros(estimated_usd)
        if tier == "tier2_paid" and not allow_paid:
            raise BudgetExceededError(
                f"Source {source!r} is tier2_paid (${estimated_usd:.4f}); pass --allow-paid to authorize paid spend"
            )

        now = datetime.datetime.now(datetime.timezone.utc)
        day_utc = now.strftime("%Y-%m-%d")
        now_iso = now.isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            circ = conn.execute(
                "SELECT state, tripped_reason FROM provider_circuit WHERE provider = ?",
                (provider,),
            ).fetchone()
            if circ and circ[0] == "OPEN":
                conn.execute("ROLLBACK")
                raise ProviderCircuitOpenError(
                    f"Provider {provider!r} circuit is OPEN ({circ[1]}). Resolve and reset before retrying."
                )

            if est_micros > 0:
                day_used = conn.execute(
                    """
                    SELECT COALESCE(SUM(CASE WHEN status='RESERVED' THEN reserved_micros ELSE settled_micros END), 0)
                    FROM spend_ledger WHERE day_utc = ? AND status IN ('RESERVED', 'SETTLED')
                    """,
                    (day_utc,),
                ).fetchone()[0]
                if day_used + est_micros > self.daily_cap_micros:
                    conn.execute("ROLLBACK")
                    raise BudgetExceededError(
                        f"Daily cap exceeded: used=${micros_to_usd(day_used):.4f} + est=${estimated_usd:.4f} > cap=${micros_to_usd(self.daily_cap_micros):.4f}"
                    )

                run_used = conn.execute(
                    """
                    SELECT COALESCE(SUM(CASE WHEN status='RESERVED' THEN reserved_micros ELSE settled_micros END), 0)
                    FROM spend_ledger WHERE run_id = ? AND status IN ('RESERVED', 'SETTLED')
                    """,
                    (run_id,),
                ).fetchone()[0]
                if run_used + est_micros > self.run_cap_micros:
                    conn.execute("ROLLBACK")
                    raise BudgetExceededError(
                        f"Run cap exceeded for {run_id!r}: used=${micros_to_usd(run_used):.4f} + est=${estimated_usd:.4f} > cap=${micros_to_usd(self.run_cap_micros):.4f}"
                    )

            cur = conn.execute(
                """
                INSERT INTO spend_ledger
                (run_id, source, provider, tier, reserved_micros, settled_micros, status, created_at, day_utc)
                VALUES (?, ?, ?, ?, ?, 0, 'RESERVED', ?, ?)
                """,
                (run_id, source, provider, tier, est_micros, now_iso, day_utc),
            )
            res_id = cur.lastrowid
            if res_id is None:
                raise RuntimeError("Reservation insert returned no identifier")
            conn.execute("COMMIT")
            return res_id
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def settle(
        self,
        reservation_id: int,
        *,
        actual_usd: float,
        http_status: int | None = None,
        release: bool = False,
    ) -> None:
        settled_micros = 0 if release else usd_to_micros(actual_usd)
        status = "RELEASED" if release else "SETTLED"
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE spend_ledger SET settled_micros = ?, status = ?, http_status = ? WHERE id = ?",
                    (settled_micros, status, http_status, reservation_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def summary(self, run_id: str | None = None) -> dict[str, Any]:
        """Spend report. ``*_spent_usd`` is what counts against the cap: settled spend plus
        unsettled reservations (failed paid calls that may have been billed stay reserved,
        fail-closed). ``*_settled_usd`` / ``*_reserved_unsettled_usd`` split the two."""
        day_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        split_sql = """
            SELECT COALESCE(SUM(CASE WHEN status='SETTLED' THEN settled_micros ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN status='RESERVED' THEN reserved_micros ELSE 0 END), 0)
            FROM spend_ledger WHERE {col} = ?
        """
        with contextlib.closing(self._connect()) as conn:
            day_settled, day_reserved = conn.execute(split_sql.format(col="day_utc"), (day_utc,)).fetchone()
            total_calls = conn.execute("SELECT COUNT(*) FROM spend_ledger WHERE day_utc = ?", (day_utc,)).fetchone()[0]
            circuits = conn.execute("SELECT provider, state, tripped_reason, tripped_at FROM provider_circuit").fetchall()
            run_settled = run_reserved = 0
            if run_id:
                run_settled, run_reserved = conn.execute(split_sql.format(col="run_id"), (run_id,)).fetchone()
        day_micros = day_settled + day_reserved
        run_usd = (lambda micros: micros_to_usd(micros) if run_id else None)
        return {
            "day_utc": day_utc,
            "daily_spent_usd": micros_to_usd(day_micros),
            "daily_settled_usd": micros_to_usd(day_settled),
            "daily_reserved_unsettled_usd": micros_to_usd(day_reserved),
            "daily_cap_usd": micros_to_usd(self.daily_cap_micros),
            "daily_remaining_usd": micros_to_usd(max(0, self.daily_cap_micros - day_micros)),
            "run_cap_usd": micros_to_usd(self.run_cap_micros),
            "run_spent_usd": run_usd(run_settled + run_reserved),
            "run_settled_usd": run_usd(run_settled),
            "run_reserved_unsettled_usd": run_usd(run_reserved),
            "calls_today": total_calls,
            "open_circuits": [{"provider": c[0], "reason": c[2], "at": c[3]} for c in circuits if c[1] == "OPEN"],
        }
