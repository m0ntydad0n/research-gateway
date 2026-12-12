"""Day 4 verification controls + Day 5 two-wave Bank & Grant Exception Dossiers.

All workflows operate strictly at $0.00 paid spend, keep live NAS tables read-only,
persist receipts/artifacts/claims/diffs/review cards to the local DuckDB FusionStore,
and trace every decision card back to a receipt and span with explicit falsifiers.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
import urllib.parse
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable

from rgw.core.coverage import annotate_envelope_coverage
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.ssrf import safe_fetch
from rgw.fusion.mini_lake import run_mini_sql
from rgw.fusion.store import (
    FusionStore,
    audit_join,
    benjamini_yekutieli,
    compare_claims,
    dedupe_origin_families,
    ebh_select,
    split_conformal_quantile,
    verify_accounting_identity,
)

if TYPE_CHECKING:
    from rgw.core.router import Gateway


# Dated CFPB Regulation C (12 CFR 1003) asset-size exemption thresholds (in $ thousands)
HMDA_EXEMPTION_THRESHOLDS_K: dict[int, dict[str, Any]] = {
    2024: {
        "threshold_k": 56_000,
        "asset_as_of_repdte": "20231231",
        "cfr_citation": "12 CFR 1003.2(g)(1)(i)",
        "fr_doc": "2023-28079",
        "fr_url": "https://www.federalregister.gov/documents/2023/12/21/2023-28079/home-mortgage-disclosure-regulation-c-adjustment-to-asset-size-exemption-threshold",
        "ecfr_url": "https://www.ecfr.gov/on/2024-12-31/title-12/section-1003.4",
    },
    2025: {
        "threshold_k": 58_000,
        "asset_as_of_repdte": "20241231",
        "cfr_citation": "12 CFR 1003.2(g)(1)(i)",
        "fr_doc": "2024-30117",
        "fr_url": "https://www.federalregister.gov/documents/2024/12/20/2024-30117/home-mortgage-disclosure-regulation-c-adjustment-to-asset-size-exemption-threshold",
    },
    2026: {
        "threshold_k": 59_000,
        "asset_as_of_repdte": "20251231",
        "cfr_citation": "12 CFR 1003.2(g)(1)(i)",
        "fr_doc": "2026-00087",
        "fr_url": "https://www.federalregister.gov/documents/2026/01/07/2026-00087/home-mortgage-disclosure-regulation-c-adjustment-to-asset-size-exemption-threshold",
    },
}

_CORE_GRANT_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,2}\d[A-Z]{2}\d{6})\b")


def _normalize_core_grant_id(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _CORE_GRANT_RE.search(str(raw).upper().replace(" ", "").replace("-", ""))
    return m.group(1) if m else None


def _fetch_fdic_year_end_assets(repdte: str) -> tuple[list[dict[str, Any]], str, str]:
    """Fetch FDIC year-end asset snapshot (in $ thousands) via public $0 FDIC API."""
    url = (
        "https://api.fdic.gov/banks/financials?"
        + urllib.parse.urlencode({
            "filters": f"REPDTE:{repdte}",
            "fields": "CERT,REPDTE,ASSET,NAME",
            "limit": "10000",
        })
    )
    resp = safe_fetch(url, headers={"Accept": "application/json"}, timeout=30.0, max_bytes=16 * 1024 * 1024)
    if resp.status_code != 200:
        raise RuntimeError(f"FDIC financials API returned HTTP {resp.status_code}")
    payload = json.loads(resp.text)
    rows = [r.get("data") or {} for r in (payload.get("data") or []) if isinstance(r, dict)]
    sha = hashlib.sha256(resp.content).hexdigest()
    return rows, url, sha


def run_lender_exception_dossier(
    gw: "Gateway",
    *,
    report_year: int = 2024,
    db_path: pathlib.Path | str | None = None,
    no_cache: bool = False,
    run_id: str | None = None,
    sql_runner: Callable[[str], dict[str, Any]] | None = None,
    fdic_assets_override: list[dict[str, Any]] | None = None,
) -> Envelope:
    """Two-wave HMDA/FDIC/GLEIF lender exemption exception queue ($0, read-only Mini NAS).

    Wave 1: Dated Reg C threshold + FDIC year-end assets + strict Mini NAS FDIC/GLEIF/HMDA screen
            + shifted-CERT negative control + date-parse audit.
    Wave 2: Live exact GLEIF LEI verification (authority RA000744, previous names, registration dates)
            for every at-or-below-threshold lender with HMDA LAR rows.
    Surfaces exceptions strictly as coverage questions with falsifiers (never violations).
    """
    t0 = time.monotonic()
    now = utc_now_iso()
    rule = HMDA_EXEMPTION_THRESHOLDS_K.get(int(report_year))
    if not rule:
        env = Envelope(
            ok=False,
            source="recipe.lender_exception_queue",
            stage="param_error",
            fetched_at=now,
            error=f"Unsupported report_year={report_year}; supported: {sorted(HMDA_EXEMPTION_THRESHOLDS_K)}",
        ).finalize()
        return annotate_envelope_coverage(env)

    threshold_k = int(rule["threshold_k"])
    repdte = str(rule["asset_as_of_repdte"])
    hmda_table = f"@hmda_lar_{report_year}.parquet"
    citations: list[Citation] = [
        Citation(url=rule["fr_url"], title=f"Reg C {report_year} threshold ({rule['fr_doc']})", source="gov.federal_register", fetched_at=now),
    ]

    # Wave 1A: FDIC year-end historical assets (never use current fdic_institutions snapshot as historical assets!)
    if fdic_assets_override is not None:
        fdic_rows = list(fdic_assets_override)
        fdic_url = f"https://api.fdic.gov/banks/financials?filters=REPDTE%3A{repdte}"
        fdic_sha = hashlib.sha256(json.dumps(fdic_rows, sort_keys=True).encode("utf-8")).hexdigest()
    else:
        fdic_rows, fdic_url, fdic_sha = _fetch_fdic_year_end_assets(repdte)
    citations.append(Citation(url=fdic_url, title=f"FDIC year-end assets ({repdte})", source="finance.fdic", fetched_at=now))

    asset_pairs: list[tuple[int, int]] = []
    for r in fdic_rows:
        try:
            c_int = int(r["CERT"])
            a_int = int(round(float(r["ASSET"])))
            asset_pairs.append((c_int, a_int))
        except (KeyError, TypeError, ValueError):
            continue
    if not asset_pairs:
        env = Envelope(ok=False, source="recipe.lender_exception_queue", fetched_at=now, error="No valid FDIC year-end asset rows").finalize()
        return annotate_envelope_coverage(env)

    values_sql = ",".join(f"({c},{a})" for c, a in asset_pairs)

    # Wave 1B: Mini NAS read-only screen — strict match + shifted-CERT negative control + band summary + exceptions
    panel_sql = f"""
    WITH past(cert_ref, asset_k) AS (VALUES {values_sql}),
    strict_match AS (
        SELECT f.CERT, f.NAME AS fdic_name, f.CITY AS fdic_city, g.lei, g.legal_name AS gleif_name
        FROM '@fdic_institutions.parquet' f
        JOIN '@gleif_lei_entities.parquet' g
          ON f.CERT = g.reg_auth_id
         AND UPPER(TRIM(f.NAME)) = UPPER(TRIM(g.legal_name))
         AND UPPER(TRIM(f.CITY)) = UPPER(TRIM(g.city))
        WHERE f.ACTIVE = '1'
          AND g.country = 'US'
          AND g.entity_status = 'ACTIVE'
        QUALIFY COUNT(*) OVER (PARTITION BY f.CERT) = 1
    ),
    hmda AS (
        SELECT lei, COUNT(*) AS lar_rows
        FROM '{hmda_table}'
        GROUP BY lei
    ),
    joined AS (
        SELECT s.CERT, s.fdic_name, s.fdic_city, s.lei, past.asset_k, COALESCE(h.lar_rows, 0) AS lar_rows,
               CASE
                   WHEN past.cert_ref IS NULL THEN 'unmatched'
                   WHEN past.asset_k <= {threshold_k} THEN 'at_or_below'
                   ELSE 'above'
               END AS asset_band
        FROM strict_match s
        LEFT JOIN past ON CAST(s.CERT AS INTEGER) = past.cert_ref
        LEFT JOIN hmda h USING (lei)
    )
    SELECT asset_band, COUNT(*) AS certs, COUNTIF(lar_rows > 0) AS with_lar, SUM(lar_rows) AS lar_rows
    FROM joined
    GROUP BY asset_band
    ORDER BY asset_band
    """
    exc_sql = f"""
    WITH past(cert_ref, asset_k) AS (VALUES {values_sql}),
    strict_match AS (
        SELECT f.CERT, f.NAME AS fdic_name, f.CITY AS fdic_city, g.lei, g.legal_name AS gleif_name
        FROM '@fdic_institutions.parquet' f
        JOIN '@gleif_lei_entities.parquet' g
          ON f.CERT = g.reg_auth_id
         AND UPPER(TRIM(f.NAME)) = UPPER(TRIM(g.legal_name))
         AND UPPER(TRIM(f.CITY)) = UPPER(TRIM(g.city))
        WHERE f.ACTIVE = '1'
          AND g.country = 'US'
          AND g.entity_status = 'ACTIVE'
        QUALIFY COUNT(*) OVER (PARTITION BY f.CERT) = 1
    ),
    hmda AS (
        SELECT lei, COUNT(*) AS lar_rows
        FROM '{hmda_table}'
        GROUP BY lei
    )
    SELECT s.CERT, s.fdic_name, s.fdic_city, s.lei, past.asset_k, h.lar_rows
    FROM strict_match s
    JOIN past ON CAST(s.CERT AS INTEGER) = past.cert_ref
    JOIN hmda h USING (lei)
    WHERE past.asset_k <= {threshold_k}
    ORDER BY h.lar_rows DESC, CAST(s.CERT AS INTEGER) ASC
    """
    shifted_sql = """
    WITH f AS (SELECT CERT, UPPER(TRIM(NAME)) AS nm, UPPER(TRIM(CITY)) AS ct FROM '@fdic_institutions.parquet' WHERE ACTIVE='1'),
         g AS (SELECT lei, reg_auth_id, UPPER(TRIM(legal_name)) AS nm, UPPER(TRIM(city)) AS ct FROM '@gleif_lei_entities.parquet' WHERE country='US' AND entity_status='ACTIVE')
    SELECT COUNT(*) AS accidental_numeric_edges, COUNTIF(f.nm = g.nm AND f.ct = g.ct) AS strict_passes
    FROM f JOIN g ON CAST(CAST(f.CERT AS INTEGER) + 1 AS VARCHAR) = g.reg_auth_id
    """

    panel_res = run_mini_sql(panel_sql, runner=sql_runner)
    if not panel_res["ok"]:
        env = Envelope(ok=False, source="recipe.lender_exception_queue", fetched_at=now, error=f"Mini NAS panel query failed: {panel_res['error']}").finalize()
        return annotate_envelope_coverage(env)
    exc_res = run_mini_sql(exc_sql, runner=sql_runner)
    shifted_res = run_mini_sql(shifted_sql, runner=sql_runner)

    bands: dict[str, dict[str, int]] = {}
    for row in panel_res["rows"]:
        bands[str(row[0])] = {"certs": int(row[1]), "with_lar": int(row[2]), "lar_rows": int(row[3] or 0)}

    shifted_numeric = int(shifted_res["rows"][0][0]) if shifted_res["ok"] and shifted_res["rows"] else None
    shifted_strict = int(shifted_res["rows"][0][1]) if shifted_res["ok"] and shifted_res["rows"] else None

    # Wave 2: Live GLEIF exact LEI verification for every exception candidate
    store_target = db_path if db_path is not None else (gw.cache.state_dir / "fusion.duckdb")
    exceptions: list[dict[str, Any]] = []
    card_ids: list[str] = []

    with FusionStore(store_target) as store:
        fdic_rcpt, _ = store.stage_receipt(
            source="finance.fdic_financials",
            request_key=f"REPDTE:{repdte}",
            content_sha256=fdic_sha,
            raw_path=fdic_url,
            coverage={"disposition": "run", "repdte": repdte, "row_count": len(asset_pairs)},
            observed_at=now,
        )
        panel_rcpt, _ = store.stage_receipt(
            source="mini_nas.lender_screen",
            request_key=f"hmda_{report_year}_threshold_{threshold_k}",
            content_sha256=panel_res["content_sha256"],
            coverage={"disposition": "run", "tables": panel_res["tables"]},
            observed_at=now,
        )
        panel_art = store.add_artifact(
            namespace="mini_nas",
            canonical_id=f"hmda_fdic_gleif_screen_{report_year}",
            artifact_role="screen_summary",
            locator=f"mini:{hmda_table}",
            retrieval_status="verified",
            receipt_id=panel_rcpt,
            content_sha256=panel_res["content_sha256"],
            reuse_rights="public_data_internal_audit",
            metadata={"bands": bands, "shifted_cert_control": {"accidental_numeric_edges": shifted_numeric, "strict_passes": shifted_strict}},
        )

        for row in exc_res.get("rows") or []:
            cert = str(row[0])
            fdic_name = str(row[1])
            fdic_city = str(row[2])
            lei = str(row[3])
            asset_k = int(row[4])
            lar_rows = int(row[5])

            gleif_env = gw.call("kyb.gleif_lei", {"lei": lei}, no_cache=no_cache, run_id=run_id)
            ent = (gleif_env.data or {}).get("entity") if gleif_env.ok and isinstance(gleif_env.data, dict) else {}
            ent = ent if isinstance(ent, dict) else {}
            reg_auth = ent.get("registration_authority_id")
            reg_entity_id = ent.get("registration_number") or ent.get("registration_authority_entity_id")
            gleif_legal = ent.get("legal_name") or fdic_name
            gleif_url = f"https://search.gleif.org/#/record/{lei}"
            citations.append(Citation(url=gleif_url, title=f"GLEIF LEI {lei} (CERT {cert})", source="kyb.gleif_lei", fetched_at=now))

            authority_verified = (reg_auth == "RA000744" and str(reg_entity_id or "").lstrip("0") == cert.lstrip("0"))
            gleif_sha = hashlib.sha256(json.dumps(ent, sort_keys=True, default=str).encode("utf-8")).hexdigest()
            gleif_rcpt, _ = store.stage_receipt(
                source="kyb.gleif_lei",
                request_key=f"lei={lei}",
                content_sha256=gleif_sha,
                raw_path=gleif_url,
                coverage=gleif_env.coverage,
                observed_at=now,
            )
            gleif_art = store.add_artifact(
                namespace="gleif",
                canonical_id=lei,
                artifact_role="entity_record",
                locator=gleif_url,
                retrieval_status="verified" if gleif_env.ok else "failed",
                receipt_id=gleif_rcpt,
                content_sha256=gleif_sha,
                reuse_rights="cc0_gleif_open_data",
                metadata={"registration_authority_id": reg_auth, "registration_authority_entity_id": reg_entity_id},
            )
            entity_id = f"lender:cert:{cert}"
            store.add_entity_alias(
                entity_id=entity_id,
                namespace="FDIC_CERT",
                authority="RA000744",
                raw_value=cert,
                normalized_value=cert.lstrip("0") or "0",
                receipt_id=gleif_rcpt,
                valid_from=f"{report_year - 1}-12-31",
                evidence_span=f"reg_auth={reg_auth}, reg_id={reg_entity_id}",
                status="verified" if authority_verified else "unverified_authority",
            )
            store.add_entity_alias(
                entity_id=entity_id,
                namespace="LEI",
                authority="GLEIF",
                raw_value=lei,
                normalized_value=lei.upper(),
                receipt_id=gleif_rcpt,
                valid_from=ent.get("registration_initial_date"),
                evidence_span=f"legal_name={gleif_legal}",
                status="verified" if gleif_env.ok else "candidate",
            )
            span_desc = f"CERT={cert} ASSET={asset_k}k (REPDTE={repdte}) <= {threshold_k}k; HMDA_{report_year}={lar_rows} rows; GLEIF_AUTH={reg_auth}/{reg_entity_id}"
            store.add_claim(
                subject_id=entity_id,
                predicate="hmda_lar_row_count_under_asset_exemption_threshold",
                origin_family="mini_nas_hmda_fdic_gleif",
                artifact_id=panel_art,
                receipt_id=panel_rcpt,
                valid_from=f"{report_year}-01-01",
                valid_to=f"{report_year + 1}-01-01",
                published_at=now,
                seen_at=now,
                ready_at=now,
                numeric_value=lar_rows,
                unit="lar_rows",
                population=f"hmda_{report_year}_reporting_lenders",
                basis=f"fdic_assets_{repdte}_thousands_le_{threshold_k}",
                period=str(report_year),
                span_text=span_desc,
                content_sha256=panel_res["content_sha256"],
            )
            card_id = store.add_review_card(
                queue_kind="lender_exemption_coverage_question",
                seed_id=entity_id,
                priority_score=float(lar_rows) + (20.0 if authority_verified else 0.0),
                headline=f"CERT {cert} ({gleif_legal}): {lar_rows} HMDA {report_year} rows at ${asset_k:,}k assets (<= ${threshold_k:,}k threshold)",
                summary=(
                    f"Coverage question (NOT a violation — exempt institutions may still report voluntarily or meet another Reg C criterion): "
                    f"FDIC {repdte} assets ${asset_k:,}k vs ${threshold_k:,}k ({rule['cfr_citation']}, FR {rule['fr_doc']}); "
                    f"{lar_rows} HMDA {report_year} rows; GLEIF authority {reg_auth}/{reg_entity_id} "
                    f"({'verified' if authority_verified else 'unverified'})."
                ),
                entity_refs=[{"cert": cert, "lei": lei, "fdic_name": fdic_name, "gleif_name": gleif_legal, "city": fdic_city}],
                receipt_ids=[fdic_rcpt, panel_rcpt, gleif_rcpt],
                span_refs=[{"artifact_id": panel_art, "span_text": span_desc}, {"artifact_id": gleif_art, "locator": gleif_url}],
                falsifier="Authority mismatch (not RA000744/CERT), successor/merger event, wrong asset date or rule year, or voluntary reporting status.",
                next_discriminating_doc=f"{report_year} HMDA Transmittal Sheet + FDIC Q4 {report_year - 1} Call Report Schedule RC for CERT {cert}.",
            )
            card_ids.append(card_id)
            exceptions.append({
                "cert": cert,
                "fdic_name": fdic_name,
                "gleif_legal_name": gleif_legal,
                "city": fdic_city,
                "lei": lei,
                "asset_k": asset_k,
                "threshold_k": threshold_k,
                "hmda_rows": lar_rows,
                "gleif_authority_id": reg_auth,
                "gleif_authority_entity_id": reg_entity_id,
                "authority_verified": authority_verified,
                "registration_initial_date": ent.get("registration_initial_date"),
                "registration_last_update": ent.get("registration_last_update"),
                "gleif_url": gleif_url,
                "card_id": card_id,
                "classification": "coverage_question_not_violation",
            })
        store_counts = store.summary_counts()

    total_exc_rows = sum(e["hmda_rows"] for e in exceptions)
    md_lines = [
        f"# Lender Exemption Coverage Queue ({report_year} HMDA vs {repdte} FDIC Assets)",
        f"Rule: {rule['cfr_citation']} (FR {rule['fr_doc']}) — threshold <= ${threshold_k:,}k as of {repdte}.",
        f"Shifted-CERT negative control (`CERT+1`): {shifted_numeric} accidental numeric edges, {shifted_strict} strict passes.",
        f"Exceptions surfaced as coverage questions (never violations): **{len(exceptions)} lenders, {total_exc_rows} HMDA rows**.",
        "",
    ]
    for e in exceptions:
        md_lines.append(
            f"- **CERT {e['cert']}** ({e['gleif_legal_name']}, {e['city']}) — LEI `{e['lei']}` | "
            f"Assets `${e['asset_k']:,}k` | HMDA `{e['hmda_rows']}` rows | "
            f"GLEIF authority `{e['gleif_authority_id']}/{e['gleif_authority_entity_id']}` (verified={e['authority_verified']})"
        )

    env = Envelope(
        ok=True,
        source="recipe.lender_exception_queue",
        tier="tier1_free",
        fetched_at=now,
        cost_usd=0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="two_wave_lender_queue",
        citations=citations,
        data={
            "report_year": report_year,
            "rule": rule,
            "bands": bands,
            "shifted_cert_control": {"accidental_numeric_edges": shifted_numeric, "strict_passes": shifted_strict},
            "exception_count": len(exceptions),
            "exception_total_hmda_rows": total_exc_rows,
            "exceptions": exceptions,
            "card_ids": card_ids,
            "store_path": str(store_target),
            "store_counts": store_counts,
        },
        markdown="\n".join(md_lines),
    ).finalize()
    return annotate_envelope_coverage(env)


def run_grant_exception_dossier(
    gw: "Gateway",
    *,
    org_name: str = "BROAD INSTITUTE, INC.",
    query: str = "Broad Institute",
    ein: str | None = "263428781",
    extra_cores: str = "U24HG006834",
    limit: int = 10,
    resolve_pubmed: bool = True,
    db_path: pathlib.Path | str | None = None,
    no_cache: bool = False,
    run_id: str | None = None,
    sql_runner: Callable[[str], dict[str, Any]] | None = None,
) -> Envelope:
    """Two-wave Grant Exception Queue ($0, read-only Mini NAS): follow the funding family, not one FY filename.

    Wave 1: USAspending grants (preserving null UEI + reason; NEVER inferring UEI from EIN/ZIP+4)
            + Mini NAS adjacent-year NIH RePORTER (2024 vs 2025) collapsing subprojects to parent cores.
    Wave 2: PubMed `[Grant Number]` search + PMC Cloud/Europe PMC XML resolution for clean license href & span.
    """
    t0 = time.monotonic()
    now = utc_now_iso()
    citations: list[Citation] = []

    # Wave 1A: USAspending grants (FY25 activity window) + optional ProPublica EIN check
    spend_env = gw.call(
        "gov.usaspending",
        {"query": query, "award_type": "grants", "start_date": "2024-10-01", "end_date": "2025-09-30", "limit": min(max(int(limit), 1), 25)},
        no_cache=no_cache,
        run_id=run_id,
    )
    award_items = list((spend_env.data or {}).get("items") or []) if spend_env.ok and isinstance(spend_env.data, dict) else []
    award_cores: list[str] = []
    uei_audit: list[dict[str, Any]] = []
    for it in award_items:
        core = _normalize_core_grant_id(it.get("award_id")) or _normalize_core_grant_id(it.get("generated_internal_id"))
        if core and core not in award_cores:
            award_cores.append(core)
        uei_audit.append({
            "award_id": it.get("award_id"),
            "core_project_num": core,
            "recipient": it.get("recipient"),
            "recipient_uei": it.get("recipient_uei"),
            "recipient_uei_unavailable_reason": it.get("recipient_uei_unavailable_reason"),
            "uei_inferred": False,
        })

    extra_list = [_normalize_core_grant_id(c) for c in str(extra_cores or "").split(",") if c.strip()]
    extra_clean = [c for c in extra_list if c]
    all_cores = list(dict.fromkeys(award_cores + extra_clean))

    # Wave 1B: Mini NAS adjacent-year NIH RePORTER scan (2024 vs 2025, parent vs subproject separated)
    escaped_org = org_name.replace("'", "''")
    fy_summary_sql = f"""
    SELECT fy, COUNT(*) AS total_rows, COUNT(DISTINCT CORE_PROJECT_NUM) AS distinct_cores,
           COUNTIF(SUBPROJECT_ID IS NULL) AS parent_rows, COUNT(DISTINCT ORG_ZIPCODE) AS distinct_zips
    FROM read_parquet(['@nih_reporter_2024.parquet', '@nih_reporter_2025.parquet'], union_by_name=true)
    WHERE UPPER(TRIM(ORG_NAME)) = UPPER(TRIM('{escaped_org}'))
    GROUP BY fy
    ORDER BY fy
    """
    fy_summary_res = run_mini_sql(fy_summary_sql, runner=sql_runner)

    core_rows_res: dict[str, Any] = {"ok": True, "rows": [], "tables": [], "content_sha256": hashlib.sha256(b"[]").hexdigest()}
    if all_cores:
        in_list = ",".join(f"'{c}'" for c in all_cores)
        core_sql = f"""
        SELECT CORE_PROJECT_NUM, fy, COUNT(*) AS rows_in_fy,
               COUNTIF(SUBPROJECT_ID IS NULL) AS parent_rows,
               COUNTIF(SUBPROJECT_ID IS NOT NULL) AS subproject_rows,
               ANY_VALUE(ORG_NAME) AS org_name,
               ANY_VALUE(ORG_ZIPCODE) AS org_zip
        FROM read_parquet(['@nih_reporter_2024.parquet', '@nih_reporter_2025.parquet'], union_by_name=true)
        WHERE CORE_PROJECT_NUM IN ({in_list})
        GROUP BY CORE_PROJECT_NUM, fy
        ORDER BY CORE_PROJECT_NUM, fy
        """
        core_rows_res = run_mini_sql(core_sql, runner=sql_runner)

    by_core: dict[str, dict[str, Any]] = {}
    for row in core_rows_res.get("rows") or []:
        core = str(row[0])
        fy_val = str(row[1])
        rec = by_core.setdefault(core, {"core_project_num": core, "by_fy": {}, "in_award_sample": core in award_cores, "org_name": str(row[5] or ""), "org_zip": str(row[6] or "")})
        rec["by_fy"][fy_val] = {"rows": int(row[2]), "parent_rows": int(row[3]), "subproject_rows": int(row[4])}

    award_in_2025 = [c for c in award_cores if "2025" in (by_core.get(c, {}).get("by_fy") or {})]
    award_only_2024 = [c for c in award_cores if "2024" in (by_core.get(c, {}).get("by_fy") or {}) and "2025" not in (by_core.get(c, {}).get("by_fy") or {})]

    # Wave 2: PubMed grant verification + XML license/body span check on top recovered core & extra core
    pubmed_checks: dict[str, Any] = {}
    if resolve_pubmed:
        probe_cores = list(dict.fromkeys((award_only_2024[:1] or award_cores[:1]) + extra_clean[:1]))
        for idx_c, core in enumerate(probe_cores):
            if idx_c > 0:
                time.sleep(0.4)
            pm_env = gw.call("research.pubmed", {"query": f"{core}[Grant Number]", "limit": 5}, no_cache=no_cache, run_id=run_id)
            pm_items = list((pm_env.data or {}).get("items") or []) if pm_env.ok and isinstance(pm_env.data, dict) else []
            verified_articles: list[dict[str, Any]] = []
            for it in pm_items[:3]:
                pmid = it.get("pmid")
                pmcid = it.get("pmcid")
                art_rec: dict[str, Any] = {"pmid": pmid, "pmcid": pmcid, "doi": it.get("doi"), "title": it.get("title"), "grant_matched": False}
                if pmcid:
                    res_env = gw.resolve_work(pmcid=pmcid, fetch_full_text=True, max_chars=24000)
                    if res_env.ok and isinstance(res_env.data, dict):
                        f_obj = res_env.data.get("file") or {}
                        r_obj = res_env.data.get("rights") or {}
                        w_obj = res_env.data.get("work") or {}
                        grants_list = w_obj.get("grants") or []
                        norm_grants = {str(g.get("grant_id") or "").upper().replace(" ", "").replace("-", "") for g in grants_list if isinstance(g, dict)}
                        art_rec["grant_matched"] = any(core in g for g in norm_grants) or (core in (f_obj.get("text_preview") or "").upper().replace(" ", ""))
                        art_rec["doi"] = w_obj.get("doi") or art_rec["doi"]
                        art_rec["license_url"] = r_obj.get("license_url")
                        art_rec["reuse_allowed"] = r_obj.get("reuse_allowed")
                        art_rec["paragraph_count"] = f_obj.get("paragraph_count")
                        art_rec["xml_source"] = f_obj.get("source")
                        if w_obj.get("pmcid"):
                            citations.append(Citation(url=f"https://pmc.ncbi.nlm.nih.gov/articles/{w_obj['pmcid']}/", title=str(w_obj.get("title") or pmcid), source="research.pubmed", fetched_at=now))
                elif pmid:
                    time.sleep(0.35)
                    art_env = gw.call("research.pubmed", {"pmid": str(pmid), "xml_fallback": False}, no_cache=no_cache, run_id=run_id)
                    if art_env.ok and isinstance(art_env.data, dict):
                        grants_list = art_env.data.get("grants") or []
                        norm_grants = {str(g.get("grant_id") or "").upper().replace(" ", "").replace("-", "") for g in grants_list if isinstance(g, dict)}
                        art_rec["grant_matched"] = any(core in g for g in norm_grants)
                        art_rec["grants_found"] = len(grants_list)
                        art_rec["doi"] = art_env.data.get("doi") or art_rec["doi"]
                        found_pmcid = art_env.data.get("pmcid")
                        if found_pmcid:
                            art_rec["pmcid"] = found_pmcid
                            res_env = gw.resolve_work(pmcid=found_pmcid, fetch_full_text=True, max_chars=24000)
                            if res_env.ok and isinstance(res_env.data, dict):
                                f_obj = res_env.data.get("file") or {}
                                r_obj = res_env.data.get("rights") or {}
                                art_rec["license_url"] = r_obj.get("license_url")
                                art_rec["reuse_allowed"] = r_obj.get("reuse_allowed")
                                art_rec["paragraph_count"] = f_obj.get("paragraph_count")
                                art_rec["xml_source"] = f_obj.get("source")
                verified_articles.append(art_rec)
            pubmed_checks[core] = {"ok": pm_env.ok, "hit_count": len(pm_items), "articles": verified_articles, "error": pm_env.error}

    store_target = db_path if db_path is not None else (gw.cache.state_dir / "fusion.duckdb")
    card_ids: list[str] = []
    with FusionStore(store_target) as store:
        spend_sha = hashlib.sha256(json.dumps(uei_audit, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        spend_rcpt, _ = store.stage_receipt(
            source="gov.usaspending",
            request_key=f"grants:{query}:FY25",
            content_sha256=spend_sha,
            coverage=spend_env.coverage,
            observed_at=now,
        )
        nih_rcpt, _ = store.stage_receipt(
            source="mini_nas.nih_reporter_adjacent",
            request_key=f"org={org_name}:cores={','.join(all_cores)}",
            content_sha256=core_rows_res["content_sha256"],
            coverage={"disposition": "run", "tables": core_rows_res.get("tables") or []},
            observed_at=now,
        )
        nih_art = store.add_artifact(
            namespace="mini_nas",
            canonical_id=f"nih_adjacent_{org_name.lower().replace(' ', '_')}",
            artifact_role="grant_family_panel",
            locator="mini:@nih_reporter_2024.parquet,@nih_reporter_2025.parquet",
            retrieval_status="verified" if core_rows_res["ok"] else "failed",
            receipt_id=nih_rcpt,
            content_sha256=core_rows_res["content_sha256"],
            reuse_rights="us_gov_public_domain",
        )
        for core in award_only_2024:
            info = by_core.get(core, {})
            fy24 = (info.get("by_fy") or {}).get("2024") or {}
            span_text = f"CORE={core} absent in nih_reporter_2025; found in nih_reporter_2024: {fy24.get('rows', 0)} rows ({fy24.get('parent_rows', 0)} parent, {fy24.get('subproject_rows', 0)} subprojects)"
            store.add_claim(
                subject_id=f"grant:core:{core}",
                predicate="present_in_adjacent_fy_only",
                origin_family="mini_nas_nih_reporter",
                artifact_id=nih_art,
                receipt_id=nih_rcpt,
                valid_from="2024-01-01",
                valid_to="2026-01-01",
                published_at=now,
                seen_at=now,
                ready_at=now,
                numeric_value=fy24.get("parent_rows", 0),
                unit="parent_rows",
                population="nih_reporter_2024_2025",
                basis="core_project_num_collapsed_subprojects_never_summed",
                period="FY2024-FY2025",
                span_text=span_text,
                content_sha256=core_rows_res["content_sha256"],
            )
            cid = store.add_review_card(
                queue_kind="grant_adjacent_fy_disappearance",
                seed_id=f"grant:core:{core}",
                priority_score=50.0 + float(fy24.get("rows", 0)),
                headline=f"Grant {core} ({org_name}): missing in NIH FY2025 file, present in FY2024 ({fy24.get('rows', 0)} rows / {fy24.get('parent_rows', 0)} parent)",
                summary=(
                    f"Found under FY25 USAspending activity window but absent from nih_reporter_2025.parquet; "
                    f"recovered in nih_reporter_2024.parquet ({fy24.get('parent_rows', 0)} parent rows, {fy24.get('subproject_rows', 0)} subprojects). "
                    f"Award dollars are NOT summed across subprojects; UEI is NOT inferred from EIN/ZIP+4."
                ),
                entity_refs=[{"core_project_num": core, "org_name": org_name, "ein": ein, "uei_inferred": False}],
                receipt_ids=[spend_rcpt, nih_rcpt],
                span_refs=[{"artifact_id": nih_art, "span_text": span_text}],
                falsifier="Different funding activity year, non-NIH awarding agency, or dated SAM.gov UEI crosswalk showing distinct legal recipient.",
                next_discriminating_doc=f"USAspending award page https://www.usaspending.gov/award/ASST_NON_{core}_075 + NIH RePORTER project history for {core}.",
            )
            card_ids.append(cid)
        store_counts = store.summary_counts()

    md_lines = [
        f"# Grant Funding-Family Exception Queue ({org_name})",
        f"EIN anchor (unlinked to UEI without dated crosswalk): `{ein}` | USAspending FY25 cores checked: `{len(award_cores)}`",
        f"Found in NIH FY2025: `{len(award_in_2025)}/{len(award_cores)}` | Recovered in adjacent NIH FY2024 only: **`{len(award_only_2024)}/{len(award_cores)}`**",
        "Rules enforced: subprojects never summed into award totals; UEI never inferred from EIN or ZIP+4; publication grant acknowledgments never treated as exclusive funding.",
        "",
    ]
    for core in award_only_2024:
        fy24 = (by_core.get(core, {}).get("by_fy") or {}).get("2024") or {}
        md_lines.append(f"- **{core}**: FY24 rows={fy24.get('rows', 0)} (parents={fy24.get('parent_rows', 0)}, subprojects={fy24.get('subproject_rows', 0)}), FY25=0")
    if pubmed_checks:
        md_lines.append("")
        md_lines.append("## Wave 2 PubMed / PMC XML Verification")
        for core, info in pubmed_checks.items():
            md_lines.append(f"- **{core}**: {info['hit_count']} PubMed hits, {sum(1 for a in info['articles'] if a.get('grant_matched'))}/{len(info['articles'])} sampled verified")

    env = Envelope(
        ok=True,
        source="recipe.grant_exception_queue",
        tier="tier1_free",
        fetched_at=now,
        cost_usd=0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="two_wave_grant_queue",
        citations=citations,
        data={
            "org_name": org_name,
            "ein": ein,
            "uei_inferred": False,
            "award_cores_checked": award_cores,
            "award_in_2025": award_in_2025,
            "award_only_2024": award_only_2024,
            "uei_audit": uei_audit,
            "nih_by_core": by_core,
            "nih_fy_summary": fy_summary_res.get("rows") or [],
            "pubmed_checks": pubmed_checks,
            "card_ids": card_ids,
            "store_path": str(store_target),
            "store_counts": store_counts,
        },
        markdown="\n".join(md_lines),
    ).finalize()
    return annotate_envelope_coverage(env)


def run_day4_controls(
    *,
    db_path: pathlib.Path | str = ":memory:",
    include_mini: bool = True,
    sql_runner: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute Day 4 join-inflation, revision-first clock, replay-idempotency, masked-EIN, and four-control checks."""
    out: dict[str, Any] = {"observed_at": utc_now_iso(), "local_checks": {}, "mini_checks": {}}

    with FusionStore(db_path) as store:
        # 1. Local DuckDB join-inflation reproduction + grain conservation audit
        store.con.execute("CREATE TEMP TABLE _t_loans(loan_id INT, lei VARCHAR, county VARCHAR, amount DECIMAL(18,2))")
        store.con.execute("INSERT INTO _t_loans VALUES (1,'L1','06037',100),(2,'L1','06037',200),(3,'L2','36061',300),(4,'L3','17031',400)")
        store.con.execute("CREATE TEMP TABLE _t_rel(child_lei VARCHAR, parent_lei VARCHAR, rel_type VARCHAR)")
        store.con.execute("INSERT INTO _t_rel VALUES ('L1','P1','DIRECT'),('L1','P1','ULTIMATE'),('L2','P2','DIRECT')")
        store.con.execute("CREATE TEMP TABLE _t_fema(county VARCHAR, disaster_id VARCHAR)")
        store.con.execute("INSERT INTO _t_fema VALUES ('06037','DR-1'),('06037','DR-2'),('36061','DR-3')")

        naive_rel = audit_join(
            store.con,
            label="local_naive_gleif_rel_fanout",
            base_sql="SELECT loan_id, amount FROM _t_loans",
            joined_sql="SELECT l.loan_id, l.amount FROM _t_loans l LEFT JOIN _t_rel r ON l.lei = r.child_lei",
            key_col="loan_id",
            sum_col="amount",
        )
        conserved_fema = audit_join(
            store.con,
            label="local_collapsed_fema_conserved",
            base_sql="SELECT loan_id, amount FROM _t_loans",
            joined_sql="SELECT l.loan_id, l.amount FROM _t_loans l LEFT JOIN (SELECT county, COUNT(DISTINCT disaster_id) AS dr_n FROM _t_fema GROUP BY county) f USING (county)",
            key_col="loan_id",
            sum_col="amount",
        )
        out["local_checks"]["join_audits"] = {"naive_rel": naive_rel.to_dict(), "conserved_fema": conserved_fema.to_dict()}

        # 2. Adversarial bitemporal clock: revision-first replay (changed valid_from, unknown seen_at, withdrawal) + idempotency
        rcpt1, is_new_1 = store.stage_receipt(source="test.clock", request_key="k1", content_sha256="sha1", observed_at="2026-01-01T00:00:00Z")
        rcpt1_replay, is_new_2 = store.stage_receipt(source="test.clock", request_key="k1", content_sha256="sha1", observed_at="2026-01-02T00:00:00Z")
        art1 = store.add_artifact(namespace="test", canonical_id="doc1", artifact_role="paper", locator="https://example.org/1", retrieval_status="ok", receipt_id=rcpt1)
        # v1 valid [2024-01-01, 2024-12-31) known at t=04
        _, c1_new = store.add_claim(subject_id="e1", predicate="val", origin_family="famA", artifact_id=art1, receipt_id=rcpt1, version=1, numeric_value="10", valid_from="2024-01-01", valid_to="2024-12-31", published_at="2024-02-01", seen_at="2024-03-01", ready_at="2024-04-01", content_sha256="sha1")
        # Replay identical claim -> MUST NOT duplicate
        _, c1_dup = store.add_claim(subject_id="e1", predicate="val", origin_family="famA", artifact_id=art1, receipt_id=rcpt1_replay, version=1, numeric_value="10", valid_from="2024-01-01", valid_to="2024-12-31", published_at="2024-02-01", seen_at="2024-03-01", ready_at="2024-04-01", content_sha256="sha1")
        # v2 narrows valid_from forward to 2024-07-01, known at 2024-06-01 -> at as_of=2024-06-15, v1 MUST NOT revive!
        store.add_claim(subject_id="e1", predicate="val", origin_family="famA", artifact_id=art1, receipt_id=rcpt1, version=2, numeric_value="11", valid_from="2024-07-01", valid_to="2024-12-31", published_at="2024-05-01", seen_at="2024-05-15", ready_at="2024-06-01", content_sha256="sha2")
        # v3 withdrawn at 2024-08-01
        store.add_claim(subject_id="e1", predicate="val", origin_family="famA", artifact_id=art1, receipt_id=rcpt1, version=3, numeric_value=None, valid_from="2024-07-01", valid_to="2024-12-31", published_at="2024-08-01", seen_at="2024-08-01", ready_at="2024-08-01", withdrawn=True, content_sha256="sha3")
        # Unknown capture (seen_at=None) -> MUST NEVER appear
        store.add_claim(subject_id="e2", predicate="val", origin_family="famB", artifact_id=art1, receipt_id=rcpt1, version=1, numeric_value="30", valid_from="2024-01-01", published_at="2024-02-01", seen_at=None, ready_at="2024-03-01", content_sha256="sha4")

        at_may = store.as_of_claims("2024-05-01")
        at_jun15 = store.as_of_claims("2024-06-15")  # v2 visible, valid_from=2024-07-01 -> MUST be empty (no v1 revival!)
        at_jul15 = store.as_of_claims("2024-07-15")  # v2 valid -> val 11
        at_aug15 = store.as_of_claims("2024-08-15")  # v3 withdrawn -> MUST be empty
        out["local_checks"]["bitemporal_clock"] = {
            "receipt_replay_idempotent": (is_new_1 is True and is_new_2 is False and rcpt1 == rcpt1_replay),
            "claim_replay_idempotent": (c1_new is True and c1_dup is False),
            "at_2024_05_01": [(r["subject_id"], r["version"], r["numeric_value"]) for r in at_may],
            "at_2024_06_15_no_stale_revival": len(at_jun15) == 0,
            "at_2024_07_15": [(r["subject_id"], r["version"], r["numeric_value"]) for r in at_jul15],
            "at_2024_08_15_withdrawn_hidden": len(at_aug15) == 0,
            "unknown_capture_hidden": all(r["subject_id"] != "e2" for r in (at_may + at_jun15 + at_jul15 + at_aug15)),
        }

        # 3. Four controls (Population WDI vs OWID, CPI-U vs SA / CPI-W, Debt scale & accounting identity, Origin dedup)
        pop_cmp = compare_claims(
            {"subject_id": "JPN", "role": "country", "predicate": "population", "unit": "persons", "basis": "wdi_midyear", "population": "total", "period": "2024", "numeric_value": "123975371", "origin_family": "worldbank"},
            {"subject_id": "JPN", "role": "country", "predicate": "population", "unit": "persons", "basis": "owid_un_wpp", "population": "total", "period": "2024", "numeric_value": "123753041", "origin_family": "owid"},
        )
        cpi_cmp = compare_claims(
            {"subject_id": "US", "role": "macro", "predicate": "cpi", "unit": "index_1982_84", "basis": "unadjusted", "population": "CPI-U", "period": "2024-01", "numeric_value": "308.417", "origin_family": "bls"},
            {"subject_id": "US", "role": "macro", "predicate": "cpi", "unit": "index_1982_84", "basis": "seasonally_adjusted", "population": "CPI-U", "period": "2024-01", "numeric_value": "309.698", "origin_family": "fred"},
        )
        debt_id_check = verify_accounting_identity("36218605311689.91", ["28848809096993.83", "7369796214696.08"])
        debt_scale_check = compare_claims(
            {"subject_id": "US", "role": "macro", "predicate": "gross_federal_debt", "unit": "usd_millions", "basis": "end_of_period", "population": "federal", "period": "2024-Q4", "numeric_value": str(round(Decimal("36218605311689.91") / Decimal("1000000"))), "origin_family": "treasury"},
            {"subject_id": "US", "role": "macro", "predicate": "gross_federal_debt", "unit": "usd_millions", "basis": "end_of_period", "population": "federal", "period": "2024-Q4", "numeric_value": "36218605", "origin_family": "fred_gfdebtn"},
        )
        origin_dedup = dedupe_origin_families([
            {"claim_id": "c1", "origin_family": "trial:NCT03574597", "content_sha256": "h1"},
            {"claim_id": "c2", "origin_family": "trial:NCT03574597", "content_sha256": "h2"},
            {"claim_id": "c3", "origin_family": "wire:reuters_1", "content_sha256": "h_copy"},
            {"claim_id": "c4", "origin_family": "syndicate:yahoo", "content_sha256": "h_copy"},
        ])
        out["local_checks"]["four_controls"] = {
            "population_wdi_vs_owid": pop_cmp,
            "cpi_unadjusted_vs_sa": cpi_cmp,
            "debt_accounting_identity": debt_id_check,
            "debt_eop_scale_match": debt_scale_check,
            "origin_dedup": origin_dedup,
        }

        # 4. Statistical firewall controls (62 x 203 = 12,586 slots BY threshold, e-BH, split conformal)
        by_demo = benjamini_yekutieli([1.0] * 12586, q=0.05)
        ebh_demo = ebh_select([250000.0, 1.0, 0.5], q=0.05)
        conf_q = split_conformal_quantile([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9], alpha=0.10)
        out["local_checks"]["statistical_firewalls"] = {
            "by_62x203_rank1_threshold": by_demo["rank1_threshold"],
            "by_expected_null_fp": by_demo["expected_nominal_false_positives_if_all_null"],
            "ebh_rejected_count": ebh_demo["rejected_count"],
            "split_conformal_q90_n9": conf_q,
        }
        out["local_checks"]["store_counts"] = store.summary_counts()

    if include_mini:
        # Live read-only Mini NAS reproduction of both join-inflation traps + masked EIN benchmark
        trap1_sql = """
        WITH base AS (SELECT COUNT(*) AS base_n FROM '@hmda_lar_2024.parquet'),
             naive AS (
                 SELECT COUNT(*) AS naive_n
                 FROM '@hmda_lar_2024.parquet' h
                 LEFT JOIN '@gleif_lei_relationships.parquet' r ON h.lei = r."Relationship.StartNode.NodeID"
             )
        SELECT base.base_n, naive.naive_n, naive.naive_n - base.base_n AS extra,
               ROUND(100.0 * (naive.naive_n - base.base_n) / base.base_n, 2) AS inflation_pct
        FROM base, naive
        """
        trap2_sql = """
        WITH fema24 AS (
                 SELECT lpad(CAST(fipsStateCode AS VARCHAR), 2, '0') || lpad(CAST(fipsCountyCode AS VARCHAR), 3, '0') AS fips, disasterNumber
                 FROM '@openfema_disasters.parquet'
                 WHERE declarationType = 'DR' AND year(CAST(declarationDate AS TIMESTAMP)) = 2024
             ),
             fema_collapsed AS (SELECT fips, COUNT(DISTINCT disasterNumber) AS dr_cnt FROM fema24 GROUP BY fips),
             base AS (
                 SELECT COUNT(*) AS base_n
                 FROM '@hmda_lar_2024.parquet' h
                 JOIN fema_collapsed f ON h.county_code = f.fips
             ),
             naive AS (
                 SELECT COUNT(*) AS naive_n
                 FROM '@hmda_lar_2024.parquet' h
                 JOIN fema24 f ON h.county_code = f.fips
             )
        SELECT base.base_n, naive.naive_n, naive.naive_n - base.base_n AS extra,
               ROUND(100.0 * (naive.naive_n - base.base_n) / base.base_n, 2) AS inflation_pct
        FROM base, naive
        """
        t1 = run_mini_sql(trap1_sql, runner=sql_runner)
        t2 = run_mini_sql(trap2_sql, runner=sql_runner)
        out["mini_checks"]["gleif_rel_inflation_trap"] = t1
        out["mini_checks"]["fema_disaster_inflation_trap"] = t2

    return out
