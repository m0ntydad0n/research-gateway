"""Local DuckDB receipt/claim/diff store with join-inflation, clock, and statistical guards.

Implements Day 4 of the Free Academia + Whole-RGW Fusion blueprint:
  - Five separated interfaces: Entity Alias, Space/Location, Bitemporal Clock, Artifact, Claim/Diff.
  - Single-writer transactional receipt staging; replaying a receipt logs a new observation
    timestamp without duplicating claims.
  - Row and sum conservation join audits (reproducing & stopping fan-out traps).
  - Revision-first bitemporal replay (rank visible revisions BEFORE filtering valid_from/valid_to
    and withdrawal so changed intervals, unknown capture, and withdrawals never resurrect stale facts).
  - Scoped claim comparison (support | conflict | revision | incomparable | unknown; missing != zero).
  - Origin-family deduplication (count independent witnesses, not syndicated copies).
  - Multiple-testing and calibration controls: Benjamini-Yekutieli (BY), e-BH, split conformal.
"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Sequence

from rgw.core.models import utc_now_iso

try:
    import duckdb  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional extra
    duckdb = None  # type: ignore[assignment]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS receipt (
    receipt_id VARCHAR PRIMARY KEY,
    request_hash VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    observed_at VARCHAR NOT NULL,
    first_seen_at VARCHAR NOT NULL,
    raw_path VARCHAR,
    content_sha256 VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    disposition VARCHAR NOT NULL,
    coverage_json VARCHAR
);

CREATE TABLE IF NOT EXISTS receipt_observation (
    observation_id VARCHAR PRIMARY KEY,
    receipt_id VARCHAR NOT NULL,
    request_hash VARCHAR NOT NULL,
    observed_at VARCHAR NOT NULL,
    content_sha256 VARCHAR NOT NULL,
    status VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_alias (
    alias_id VARCHAR PRIMARY KEY,
    entity_id VARCHAR NOT NULL,
    namespace VARCHAR NOT NULL,
    authority VARCHAR NOT NULL,
    raw_value VARCHAR NOT NULL,
    normalized_value VARCHAR NOT NULL,
    valid_from VARCHAR,
    valid_to VARCHAR,
    receipt_id VARCHAR NOT NULL,
    evidence_span VARCHAR,
    status VARCHAR NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS location (
    location_id VARCHAR PRIMARY KEY,
    role VARCHAR NOT NULL,
    original_address VARCHAR,
    fips VARCHAR,
    boundary_vintage VARCHAR,
    iso3 VARCHAR,
    qid VARCHAR,
    lat DOUBLE,
    lon DOUBLE,
    uncertainty_m DOUBLE,
    receipt_id VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS artifact (
    artifact_id VARCHAR PRIMARY KEY,
    namespace VARCHAR NOT NULL,
    canonical_id VARCHAR NOT NULL,
    version VARCHAR NOT NULL DEFAULT '',
    parent_artifact_id VARCHAR,
    artifact_role VARCHAR NOT NULL,
    locator VARCHAR NOT NULL,
    content_sha256 VARCHAR,
    parser_version VARCHAR NOT NULL DEFAULT 'rgw-0.1',
    retrieval_status VARCHAR NOT NULL,
    reuse_rights VARCHAR NOT NULL DEFAULT 'unknown',
    receipt_id VARCHAR NOT NULL,
    metadata_json VARCHAR
);

CREATE TABLE IF NOT EXISTS edge (
    edge_id VARCHAR PRIMARY KEY,
    src_id VARCHAR NOT NULL,
    dst_id VARCHAR NOT NULL,
    predicate VARCHAR NOT NULL,
    authority VARCHAR NOT NULL DEFAULT '',
    valid_from VARCHAR,
    valid_to VARCHAR,
    receipt_id VARCHAR NOT NULL,
    evidence_span VARCHAR,
    status VARCHAR NOT NULL DEFAULT 'candidate'
);

CREATE TABLE IF NOT EXISTS claim (
    claim_id VARCHAR PRIMARY KEY,
    claim_key VARCHAR NOT NULL,
    subject_id VARCHAR NOT NULL,
    role VARCHAR NOT NULL DEFAULT 'subject',
    predicate VARCHAR NOT NULL,
    object_text VARCHAR,
    numeric_value VARCHAR,
    unit VARCHAR NOT NULL DEFAULT '',
    population VARCHAR NOT NULL DEFAULT '',
    basis VARCHAR NOT NULL DEFAULT '',
    period VARCHAR NOT NULL DEFAULT '',
    origin_family VARCHAR NOT NULL,
    artifact_id VARCHAR NOT NULL,
    receipt_id VARCHAR NOT NULL,
    span_start INTEGER,
    span_end INTEGER,
    span_text VARCHAR,
    version INTEGER NOT NULL DEFAULT 1,
    valid_from VARCHAR NOT NULL,
    valid_to VARCHAR,
    published_at VARCHAR,
    seen_at VARCHAR,
    ready_at VARCHAR,
    withdrawn BOOLEAN NOT NULL DEFAULT FALSE,
    content_sha256 VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS diff (
    diff_id VARCHAR PRIMARY KEY,
    claim_key VARCHAR NOT NULL,
    left_claim_id VARCHAR NOT NULL,
    right_claim_id VARCHAR NOT NULL,
    outcome VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    delta_decimal VARCHAR,
    created_at VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS route_log (
    log_id VARCHAR PRIMARY KEY,
    run_id VARCHAR NOT NULL,
    route_id VARCHAR NOT NULL,
    route_kind VARCHAR NOT NULL,
    disposition VARCHAR NOT NULL,
    availability VARCHAR NOT NULL,
    reason VARCHAR,
    cost_usd DOUBLE NOT NULL DEFAULT 0.0,
    recorded_at VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine (
    quarantine_id VARCHAR PRIMARY KEY,
    receipt_id VARCHAR,
    record_kind VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    detail_json VARCHAR,
    created_at VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS review_queue (
    card_id VARCHAR PRIMARY KEY,
    queue_kind VARCHAR NOT NULL,
    seed_id VARCHAR NOT NULL,
    priority_score DOUBLE NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'open',
    headline VARCHAR NOT NULL,
    summary VARCHAR NOT NULL,
    entity_refs_json VARCHAR NOT NULL,
    receipt_ids_json VARCHAR NOT NULL,
    span_refs_json VARCHAR NOT NULL,
    falsifier VARCHAR NOT NULL,
    next_discriminating_doc VARCHAR NOT NULL,
    created_at VARCHAR NOT NULL
);
"""


def _require_duckdb() -> Any:
    if duckdb is None:
        raise RuntimeError("duckdb is required for rgw.fusion; install with `pip install 'research-gateway[fusion]'`")
    return duckdb


def _stable_id(prefix: str, *parts: Any) -> str:
    h = hashlib.sha256("|".join(str(p if p is not None else "") for p in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{h}"


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val
    if isinstance(val, bool):
        return None
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None


@dataclass
class JoinAuditResult:
    label: str
    base_rows: int
    joined_rows: int
    extra_rows: int
    inflation_pct: float
    base_distinct_keys: int | None
    joined_distinct_keys: int | None
    base_sum: str | None
    joined_sum: str | None
    sum_delta: str | None
    conserved: bool
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def audit_join(
    con: Any,
    *,
    label: str,
    base_sql: str,
    joined_sql: str,
    key_col: str | None = None,
    sum_col: str | None = None,
    allow_row_drop: bool = False,
    tolerance: Decimal = Decimal("0"),
) -> JoinAuditResult:
    """Audit row count, key cardinality, and sum conservation before and after a SQL join."""
    base_parts = ["COUNT(*) AS n"]
    join_parts = ["COUNT(*) AS n"]
    if key_col:
        base_parts.append(f"COUNT(DISTINCT {key_col}) AS dk")
        join_parts.append(f"COUNT(DISTINCT {key_col}) AS dk")
    else:
        base_parts.append("NULL AS dk")
        join_parts.append("NULL AS dk")
    if sum_col:
        base_parts.append(f"CAST(SUM(CAST({sum_col} AS DECIMAL(38,6))) AS VARCHAR) AS s")
        join_parts.append(f"CAST(SUM(CAST({sum_col} AS DECIMAL(38,6))) AS VARCHAR) AS s")
    else:
        base_parts.append("NULL AS s")
        join_parts.append("NULL AS s")

    b_row = con.execute(f"SELECT {', '.join(base_parts)} FROM ({base_sql}) AS _b").fetchone()
    j_row = con.execute(f"SELECT {', '.join(join_parts)} FROM ({joined_sql}) AS _j").fetchone()
    base_rows = int(b_row[0] or 0)
    joined_rows = int(j_row[0] or 0)
    base_dk = int(b_row[1]) if b_row[1] is not None else None
    joined_dk = int(j_row[1]) if j_row[1] is not None else None
    base_sum_d = _to_decimal(b_row[2])
    joined_sum_d = _to_decimal(j_row[2])
    sum_delta_d = (joined_sum_d - base_sum_d) if (base_sum_d is not None and joined_sum_d is not None) else None

    extra_rows = joined_rows - base_rows
    inflation_pct = round(100.0 * (extra_rows / base_rows), 2) if base_rows > 0 else (0.0 if joined_rows == 0 else float("inf"))
    reasons: list[str] = []
    if joined_rows > base_rows:
        reasons.append(f"row_fanout:+{extra_rows} (+{inflation_pct}%)")
    elif joined_rows < base_rows and not allow_row_drop:
        reasons.append(f"row_drop:{extra_rows}")
    if base_dk is not None and joined_dk is not None and joined_dk != base_dk and not allow_row_drop:
        reasons.append(f"key_cardinality_changed:{base_dk}->{joined_dk}")
    if sum_delta_d is not None and abs(sum_delta_d) > tolerance:
        reasons.append(f"sum_not_conserved:delta={sum_delta_d}")

    return JoinAuditResult(
        label=label,
        base_rows=base_rows,
        joined_rows=joined_rows,
        extra_rows=extra_rows,
        inflation_pct=inflation_pct,
        base_distinct_keys=base_dk,
        joined_distinct_keys=joined_dk,
        base_sum=str(base_sum_d) if base_sum_d is not None else None,
        joined_sum=str(joined_sum_d) if joined_sum_d is not None else None,
        sum_delta=str(sum_delta_d) if sum_delta_d is not None else None,
        conserved=len(reasons) == 0,
        reasons=reasons,
    )


def compare_claims(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    tolerance: Decimal = Decimal("0"),
) -> dict[str, Any]:
    """Compare two claims strictly on matching scope: support | conflict | revision | incomparable | unknown."""
    # Gate 1: Subject and predicate identity
    for field in ("subject_id", "role", "predicate"):
        if str(left.get(field) or "") != str(right.get(field) or ""):
            return {"outcome": "incomparable", "reason": f"{field}_mismatch", "delta_decimal": None}

    # Gate 2: Scope compatibility (unit, basis, population, period)
    for scope_field in ("unit", "basis", "population", "period"):
        lv = str(left.get(scope_field) or "").strip()
        rv = str(right.get(scope_field) or "").strip()
        if lv != rv:
            return {
                "outcome": "incomparable",
                "reason": f"scope_{scope_field}_mismatch:{lv or 'unspecified'}!={rv or 'unspecified'}",
                "delta_decimal": None,
            }

    # Gate 3: Missing is NEVER zero
    l_num = _to_decimal(left.get("numeric_value"))
    r_num = _to_decimal(right.get("numeric_value"))
    l_txt = (left.get("object_text") or "").strip() if left.get("object_text") is not None else ""
    r_txt = (right.get("object_text") or "").strip() if right.get("object_text") is not None else ""

    if (l_num is None and not l_txt) or (r_num is None and not r_txt):
        return {"outcome": "unknown", "reason": "missing_value_not_zero", "delta_decimal": None}

    same_origin = bool(left.get("origin_family") and left.get("origin_family") == right.get("origin_family"))
    lv_ver = int(left.get("version") or 1)
    rv_ver = int(right.get("version") or 1)

    if l_num is not None and r_num is not None:
        delta = l_num - r_num
        if abs(delta) <= tolerance:
            return {"outcome": "support", "reason": "numeric_within_tolerance", "delta_decimal": str(delta)}
        if same_origin and lv_ver != rv_ver:
            return {"outcome": "revision", "reason": f"same_origin_version_change:{lv_ver}->{rv_ver}", "delta_decimal": str(delta)}
        return {"outcome": "conflict", "reason": f"numeric_disjoint_beyond_tolerance:{delta}", "delta_decimal": str(delta)}

    if l_txt == r_txt:
        return {"outcome": "support", "reason": "exact_text_match", "delta_decimal": None}
    if same_origin and lv_ver != rv_ver:
        return {"outcome": "revision", "reason": f"same_origin_version_change:{lv_ver}->{rv_ver}", "delta_decimal": None}
    return {"outcome": "conflict", "reason": "text_conflict", "delta_decimal": None}


def verify_accounting_identity(
    total: Any,
    components: Sequence[Any],
    *,
    tolerance: Decimal = Decimal("0"),
) -> dict[str, Any]:
    """Verify that total == sum(components) at exact Decimal precision."""
    t = _to_decimal(total)
    comp_d = [_to_decimal(c) for c in components]
    if t is None or any(c is None for c in comp_d):
        return {"ok": False, "status": "unknown", "residual": None, "reason": "missing_numeric_component"}
    comp_sum = sum((c for c in comp_d if c is not None), Decimal("0"))
    residual = t - comp_sum
    ok = abs(residual) <= tolerance
    return {
        "ok": ok,
        "status": "consistent" if ok else "broken_accounting_identity",
        "total": str(t),
        "component_sum": str(comp_sum),
        "residual": str(residual),
    }


def dedupe_origin_families(claims: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Group claims by root origin_family (and identical payload hash) before counting independent witnesses."""
    families: dict[str, list[dict[str, Any]]] = {}
    hash_to_family: dict[str, str] = {}
    for c in claims:
        fam = str(c.get("origin_family") or "").strip() or str(c.get("artifact_id") or c.get("claim_id") or "unknown")
        sha = str(c.get("content_sha256") or "").strip()
        if sha and sha in hash_to_family:
            fam = hash_to_family[sha]
        elif sha:
            hash_to_family[sha] = fam
        families.setdefault(fam, []).append(c)
    return {
        "raw_claim_count": len(claims),
        "independent_origin_count": len(families),
        "collapsed_copies": len(claims) - len(families),
        "families": {
            fam: {
                "count": len(rows),
                "representative_claim_id": rows[0].get("claim_id"),
                "claim_ids": [r.get("claim_id") for r in rows],
            }
            for fam, rows in families.items()
        },
    }


def benjamini_yekutieli(p_values: Sequence[float], q: float = 0.05) -> dict[str, Any]:
    """Benjamini-Yekutieli FDR control under arbitrary dependence (p_(k) <= k*q / (m * H_m))."""
    m = len(p_values)
    if m == 0:
        return {"m": 0, "q": q, "harmonic": 0.0, "rank1_threshold": 0.0, "rejected_indices": [], "rejected_count": 0}
    harmonic = sum(Decimal(1) / Decimal(i) for i in range(1, m + 1))
    q_d = Decimal(str(q))
    m_d = Decimal(m)
    indexed = sorted(enumerate(p_values), key=lambda kv: kv[1])
    max_k = 0
    for rank, (_, p) in enumerate(indexed, 1):
        thresh = (Decimal(rank) * q_d) / (m_d * harmonic)
        if Decimal(str(p)) <= thresh:
            max_k = rank
    rejected = [idx for idx, _ in indexed[:max_k]]
    rank1 = q_d / (m_d * harmonic)
    return {
        "m": m,
        "q": q,
        "harmonic": float(harmonic),
        "expected_nominal_false_positives_if_all_null": float(q_d * m_d),
        "rank1_threshold": float(rank1),
        "min_plus_one_permutations_rank1": math.ceil(float(m_d * harmonic / q_d)) - 1,
        "rejected_indices": sorted(rejected),
        "rejected_count": len(rejected),
    }


def ebh_select(e_values: Sequence[float], q: float = 0.05) -> dict[str, Any]:
    """e-BH procedure for arbitrary dependence: sort e descending, largest k with e_(k) >= m/(q*k)."""
    m = len(e_values)
    if m == 0:
        return {"m": 0, "q": q, "rank1_threshold": 0.0, "rejected_indices": [], "rejected_count": 0}
    indexed = sorted(enumerate(e_values), key=lambda kv: kv[1], reverse=True)
    max_k = 0
    for rank, (_, e_val) in enumerate(indexed, 1):
        if e_val >= m / (q * rank):
            max_k = rank
    rejected = [idx for idx, _ in indexed[:max_k]]
    return {
        "m": m,
        "q": q,
        "rank1_threshold": m / q,
        "rejected_indices": sorted(rejected),
        "rejected_count": len(rejected),
    }


def split_conformal_quantile(residuals: Sequence[float], alpha: float = 0.10) -> float:
    """Exact finite-sample split conformal quantile: ceil((n+1)(1-alpha))-th order statistic (inf if > n)."""
    n = len(residuals)
    if n == 0:
        return float("inf")
    k = math.ceil((n + 1) * (1.0 - alpha))
    if k > n:
        return float("inf")
    if k <= 0:
        return float(min(residuals))
    return float(sorted(residuals)[k - 1])


class FusionStore:
    """Single-writer local DuckDB store for receipts, entities, locations, artifacts, claims, diffs, and review cards."""

    def __init__(self, db_path: pathlib.Path | str = ":memory:") -> None:
        ddb = _require_duckdb()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            p = pathlib.Path(self.db_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self.con = ddb.connect(self.db_path)
        else:
            self.con = ddb.connect(":memory:", config={"temp_directory": ""})
        self.con.execute(SCHEMA_SQL)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> "FusionStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Receipts (immutable raw staging + idempotent replay observations)
    # ------------------------------------------------------------------ #
    def stage_receipt(
        self,
        *,
        source: str,
        request_key: str,
        content_sha256: str,
        status: str = "ok",
        disposition: str = "run",
        raw_path: str | None = None,
        coverage: dict[str, Any] | None = None,
        observed_at: str | None = None,
    ) -> tuple[str, bool]:
        """Stage a receipt. Replaying the same request_key + content_sha256 logs a new observation
        timestamp without creating a duplicate receipt row. Returns (receipt_id, is_new)."""
        now = observed_at or utc_now_iso()
        req_hash = hashlib.sha256(f"{source}|{request_key}".encode("utf-8")).hexdigest()
        receipt_id = _stable_id("rcpt", req_hash, content_sha256)
        existing = self.con.execute("SELECT receipt_id FROM receipt WHERE receipt_id = ?", [receipt_id]).fetchone()
        obs_id = _stable_id("obs", receipt_id, now, status)
        self.con.execute("BEGIN TRANSACTION")
        try:
            is_new = existing is None
            if is_new:
                self.con.execute(
                    "INSERT INTO receipt (receipt_id, request_hash, source, observed_at, first_seen_at, raw_path, content_sha256, status, disposition, coverage_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [receipt_id, req_hash, source, now, now, raw_path, content_sha256, status, disposition, json.dumps(coverage or {}, sort_keys=True)],
                )
            else:
                self.con.execute(
                    "UPDATE receipt SET observed_at = ? WHERE receipt_id = ?",
                    [now, receipt_id],
                )
            self.con.execute(
                "INSERT OR IGNORE INTO receipt_observation (observation_id, receipt_id, request_hash, observed_at, content_sha256, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [obs_id, receipt_id, req_hash, now, content_sha256, status],
            )
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return receipt_id, is_new

    def record_route_log(
        self,
        *,
        run_id: str,
        route_id: str,
        route_kind: str,
        disposition: str,
        availability: str,
        reason: str | None = None,
        cost_usd: float = 0.0,
        recorded_at: str | None = None,
    ) -> str:
        now = recorded_at or utc_now_iso()
        log_id = _stable_id("rlog", run_id, route_id, disposition, now)
        self.con.execute(
            "INSERT OR IGNORE INTO route_log (log_id, run_id, route_id, route_kind, disposition, availability, reason, cost_usd, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [log_id, run_id, route_id, route_kind, disposition, availability, reason, float(cost_usd), now],
        )
        return log_id

    def record_quarantine(
        self,
        *,
        record_kind: str,
        reason: str,
        detail: dict[str, Any] | None = None,
        receipt_id: str | None = None,
    ) -> str:
        now = utc_now_iso()
        qid = _stable_id("quar", receipt_id or "", record_kind, reason, json.dumps(detail or {}, sort_keys=True))
        self.con.execute(
            "INSERT OR IGNORE INTO quarantine (quarantine_id, receipt_id, record_kind, reason, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [qid, receipt_id, record_kind, reason, json.dumps(detail or {}, sort_keys=True), now],
        )
        return qid

    def add_entity_alias(
        self,
        *,
        entity_id: str,
        namespace: str,
        authority: str,
        raw_value: str,
        normalized_value: str,
        receipt_id: str,
        valid_from: str | None = None,
        valid_to: str | None = None,
        evidence_span: str | None = None,
        status: str = "active",
    ) -> str:
        """Register a scoped identifier alias while preserving leading zeros and authority namespace."""
        alias_id = _stable_id("als", entity_id, namespace, authority, raw_value, valid_from or "")
        self.con.execute(
            "INSERT OR IGNORE INTO entity_alias (alias_id, entity_id, namespace, authority, raw_value, normalized_value, valid_from, valid_to, receipt_id, evidence_span, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [alias_id, entity_id, namespace, authority, raw_value, normalized_value, valid_from, valid_to, receipt_id, evidence_span, status],
        )
        return alias_id

    def add_artifact(
        self,
        *,
        namespace: str,
        canonical_id: str,
        artifact_role: str,
        locator: str,
        retrieval_status: str,
        receipt_id: str,
        version: str = "",
        parent_artifact_id: str | None = None,
        content_sha256: str | None = None,
        parser_version: str = "rgw-0.1",
        reuse_rights: str = "unknown",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        artifact_id = _stable_id("art", namespace, canonical_id, version, artifact_role, locator)
        self.con.execute(
            "INSERT OR IGNORE INTO artifact (artifact_id, namespace, canonical_id, version, parent_artifact_id, artifact_role, locator, content_sha256, parser_version, retrieval_status, reuse_rights, receipt_id, metadata_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                artifact_id, namespace, canonical_id, version, parent_artifact_id, artifact_role, locator,
                content_sha256, parser_version, retrieval_status, reuse_rights, receipt_id,
                json.dumps(metadata or {}, sort_keys=True),
            ],
        )
        return artifact_id

    def add_claim(
        self,
        *,
        subject_id: str,
        predicate: str,
        origin_family: str,
        artifact_id: str,
        receipt_id: str,
        valid_from: str,
        content_sha256: str,
        role: str = "subject",
        object_text: str | None = None,
        numeric_value: Any = None,
        unit: str = "",
        population: str = "",
        basis: str = "",
        period: str = "",
        span_start: int | None = None,
        span_end: int | None = None,
        span_text: str | None = None,
        version: int = 1,
        valid_to: str | None = None,
        published_at: str | None = None,
        seen_at: str | None = None,
        ready_at: str | None = None,
        withdrawn: bool = False,
    ) -> tuple[str, bool]:
        """Insert a typed bitemporal claim idempotently (replaying a receipt creates no duplicate claim)."""
        claim_key = f"{subject_id}|{role}|{predicate}|{unit}|{basis}|{population}|{period}"
        num_str = str(_to_decimal(numeric_value)) if numeric_value is not None else None
        claim_id = _stable_id(
            "clm",
            claim_key,
            version,
            origin_family,
            artifact_id,
            receipt_id,
            content_sha256,
            valid_from,
            valid_to or "",
            withdrawn,
        )
        exists = self.con.execute("SELECT 1 FROM claim WHERE claim_id = ?", [claim_id]).fetchone()
        if exists is not None:
            return claim_id, False
        self.con.execute(
            "INSERT INTO claim (claim_id, claim_key, subject_id, role, predicate, object_text, numeric_value, unit, population, basis, period, "
            "origin_family, artifact_id, receipt_id, span_start, span_end, span_text, version, valid_from, valid_to, published_at, seen_at, ready_at, withdrawn, content_sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                claim_id, claim_key, subject_id, role, predicate, object_text, num_str, unit, population, basis, period,
                origin_family, artifact_id, receipt_id, span_start, span_end, span_text, int(version), valid_from, valid_to,
                published_at, seen_at, ready_at, bool(withdrawn), content_sha256,
            ],
        )
        return claim_id, True

    def as_of_claims(self, as_of: str, *, subject_id: str | None = None, predicate: str | None = None) -> list[dict[str, Any]]:
        """Revision-first bitemporal replay:
        1. Require published_at, seen_at, ready_at ALL non-null (unknown capture fails safely).
        2. Filter GREATEST(published_at, seen_at, ready_at) <= as_of.
        3. Rank visible revisions FIRST (latest version per claim_key).
        4. ONLY THEN filter NOT withdrawn AND valid_from <= as_of AND (valid_to IS NULL OR as_of < valid_to).
        """
        where_extra = []
        params: list[Any] = [as_of, as_of, as_of]
        if subject_id is not None:
            where_extra.append("subject_id = ?")
            params.insert(0, subject_id)
        if predicate is not None:
            where_extra.append("predicate = ?")
            params.insert(1 if subject_id is not None else 0, predicate)
        extra_sql = (" AND " + " AND ".join(where_extra)) if where_extra else ""
        sql = f"""
        WITH visible_ranked AS (
            SELECT *
            FROM claim
            WHERE published_at IS NOT NULL
              AND seen_at IS NOT NULL
              AND ready_at IS NOT NULL
              {extra_sql}
              AND GREATEST(published_at, seen_at, ready_at) <= ?
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY claim_key, origin_family
                ORDER BY version DESC, GREATEST(published_at, seen_at, ready_at) DESC
            ) = 1
        )
        SELECT claim_id, claim_key, subject_id, role, predicate, object_text, numeric_value,
               unit, population, basis, period, origin_family, artifact_id, receipt_id,
               span_start, span_end, span_text, version, valid_from, valid_to,
               published_at, seen_at, ready_at, withdrawn
        FROM visible_ranked
        WHERE NOT withdrawn
          AND valid_from <= ?
          AND (valid_to IS NULL OR ? < valid_to)
        ORDER BY subject_id, predicate, period, origin_family
        """
        cur = self.con.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def record_diff(
        self,
        left_claim_id: str,
        right_claim_id: str,
        *,
        tolerance: Decimal = Decimal("0"),
    ) -> dict[str, Any]:
        """Compare two stored claims by ID and persist the diff record."""
        cur = self.con.execute("SELECT * FROM claim WHERE claim_id IN (?, ?)", [left_claim_id, right_claim_id])
        cols = [d[0] for d in cur.description]
        rows = {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}
        if left_claim_id not in rows or right_claim_id not in rows:
            raise KeyError("Both claim IDs must exist in store")
        left, right = rows[left_claim_id], rows[right_claim_id]
        cmp_res = compare_claims(left, right, tolerance=tolerance)
        now = utc_now_iso()
        diff_id = _stable_id("dif", left_claim_id, right_claim_id, cmp_res["outcome"], cmp_res["reason"])
        self.con.execute(
            "INSERT OR REPLACE INTO diff (diff_id, claim_key, left_claim_id, right_claim_id, outcome, reason, delta_decimal, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [diff_id, left["claim_key"], left_claim_id, right_claim_id, cmp_res["outcome"], cmp_res["reason"], cmp_res["delta_decimal"], now],
        )
        return {"diff_id": diff_id, "left_claim_id": left_claim_id, "right_claim_id": right_claim_id, **cmp_res}

    def add_review_card(
        self,
        *,
        queue_kind: str,
        seed_id: str,
        priority_score: float,
        headline: str,
        summary: str,
        entity_refs: list[dict[str, Any]],
        receipt_ids: list[str],
        span_refs: list[dict[str, Any]],
        falsifier: str,
        next_discriminating_doc: str,
        status: str = "open",
    ) -> str:
        """Persist a ranked discrepancy review card traced to receipts and exact spans."""
        card_id = _stable_id("card", queue_kind, seed_id, headline)
        now = utc_now_iso()
        self.con.execute(
            "INSERT OR REPLACE INTO review_queue (card_id, queue_kind, seed_id, priority_score, status, headline, summary, entity_refs_json, receipt_ids_json, span_refs_json, falsifier, next_discriminating_doc, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                card_id, queue_kind, seed_id, float(priority_score), status, headline, summary,
                json.dumps(entity_refs, ensure_ascii=False),
                json.dumps(receipt_ids, ensure_ascii=False),
                json.dumps(span_refs, ensure_ascii=False),
                falsifier, next_discriminating_doc, now,
            ],
        )
        return card_id

    def list_review_queue(self, *, queue_kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if queue_kind:
            cur = self.con.execute(
                "SELECT card_id, queue_kind, seed_id, priority_score, status, headline, summary, entity_refs_json, receipt_ids_json, span_refs_json, falsifier, next_discriminating_doc, created_at "
                "FROM review_queue WHERE queue_kind = ? ORDER BY priority_score DESC, created_at DESC LIMIT ?",
                [queue_kind, int(limit)],
            )
        else:
            cur = self.con.execute(
                "SELECT card_id, queue_kind, seed_id, priority_score, status, headline, summary, entity_refs_json, receipt_ids_json, span_refs_json, falsifier, next_discriminating_doc, created_at "
                "FROM review_queue ORDER BY priority_score DESC, created_at DESC LIMIT ?",
                [int(limit)],
            )
        out = []
        for row in cur.fetchall():
            out.append({
                "card_id": row[0],
                "queue_kind": row[1],
                "seed_id": row[2],
                "priority_score": row[3],
                "status": row[4],
                "headline": row[5],
                "summary": row[6],
                "entity_refs": json.loads(row[7] or "[]"),
                "receipt_ids": json.loads(row[8] or "[]"),
                "span_refs": json.loads(row[9] or "[]"),
                "falsifier": row[10],
                "next_discriminating_doc": row[11],
                "created_at": row[12],
            })
        return out

    def summary_counts(self) -> dict[str, int]:
        tables = ["receipt", "receipt_observation", "entity_alias", "location", "artifact", "edge", "claim", "diff", "route_log", "quarantine", "review_queue"]
        return {t: int(self.con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}
