"""Day 7 Decision Benchmark, Manifest Pointer Rollback, and Study Pre-Registration Freeze.

Compares the $0 free-academia waterfall + fusion queue against a single-source baseline
on fresh balanced DOI seeds and a separate issuer panel, enforces strict release gates
(zero paid calls, zero known wrong versions, zero unexplained fan-out, zero leaked revisions),
and writes immutable manifest pointers with deterministic rollback.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import time
from typing import TYPE_CHECKING, Any, Callable

from rgw.core.models import utc_now_iso
from rgw.fusion.dossiers import run_day4_controls
from rgw.fusion.macro_issuers import recipe_macro_issuers
from rgw.fusion.prototypes import (
    fetch_datacite_doi,
    fetch_hf_revision_card,
    fetch_ntrs_records,
    fetch_osti_records,
    verify_nsf_usaspending_award,
)
from rgw.fusion.store import benjamini_yekutieli

if TYPE_CHECKING:
    from rgw.core.router import Gateway


# Fresh balanced DOI seeds (distinct from Seat 1's benchmark, spanning biomedical/CS/econ/energy/data)
FRESH_BALANCED_DOIS: list[dict[str, str]] = [
    {"field": "biomed", "doi": "10.1371/journal.pmed.0020124", "note": "Ioannidis 2005 PLOS Medicine (CC-BY, PMC)"},
    {"field": "biomed", "doi": "10.1038/s41586-021-03819-2", "note": "AlphaFold2 Nature OA (PMC)"},
    {"field": "cs", "doi": "10.18653/v1/N19-1423", "note": "BERT NAACL 2019 (ACL Anthology CC-BY)"},
    {"field": "cs", "doi": "10.18653/v1/2020.emnlp-demos.6", "note": "HuggingFace Transformers EMNLP 2020 (ACL Anthology)"},
    {"field": "econ", "doi": "10.1257/aer.20180338", "note": "AER trade/tariff paper (check paywall vs OA repository)"},
    {"field": "energy", "doi": "10.2172/3630799", "note": "DOE/OSTI PNNL-39164 grid report"},
    {"field": "data", "doi": "10.5061/dryad.hx3ffbgjj", "note": "Dryad dataset with DataCite IsCitedBy relation (gated download)"},
]


def _git_head_sha(cwd: pathlib.Path | None = None) -> str:
    try:
        proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=5, check=False)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return "unknown"


def freeze_study_protocol(
    *,
    study_id: str,
    question: str,
    exposure_path: str,
    outcome_grain: str,
    admissible_clock: str,
    controls: list[str],
    horizons: list[str],
    exclusions: list[str],
    effect_floor: str,
    dependence_unit: str,
    null_simulation: str,
    test_family_size: int,
    q_fdr: float = 0.05,
    stopping_rule: str,
    holdout_period: str,
    unseen_entity_families: list[str],
    data_hashes: dict[str, str] | None = None,
    out_path: pathlib.Path | None = None,
    repo_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Freeze a preregistered study protocol before any statistical run and seal with SHA-256."""
    by_info = benjamini_yekutieli([1.0] * max(1, int(test_family_size)), q=q_fdr)
    protocol = {
        "schema_version": "rgw.study_freeze.v1",
        "frozen_at": utc_now_iso(),
        "study_id": study_id,
        "question": question,
        "exposure_path": exposure_path,
        "outcome_grain": outcome_grain,
        "admissible_clock": admissible_clock,
        "controls": controls,
        "horizons": horizons,
        "exclusions": exclusions,
        "effect_floor": effect_floor,
        "dependence_unit": dependence_unit,
        "null_simulation": null_simulation,
        "test_family": {
            "m": int(test_family_size),
            "q_fdr": float(q_fdr),
            "by_rank1_threshold": by_info["rank1_threshold"],
            "expected_null_false_positives": by_info["expected_nominal_false_positives_if_all_null"],
        },
        "stopping_rule": stopping_rule,
        "holdout_period": holdout_period,
        "unseen_entity_families": unseen_entity_families,
        "code_git_sha": _git_head_sha(repo_dir),
        "data_hashes": dict(sorted((data_hashes or {}).items())),
    }
    canonical = json.dumps(protocol, sort_keys=True, separators=(",", ":"))
    protocol["protocol_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(protocol, indent=2, ensure_ascii=False) + "\n")
    return protocol


def update_manifest_pointer(
    manifest_path: pathlib.Path,
    *,
    run_id: str,
    receipt_path: pathlib.Path,
    receipt_sha256: str,
    gate_passed: bool,
    metrics: dict[str, Any],
) -> dict[str, Any]:
    """Update manifest pointer only if release gates pass; otherwise preserve previous active pointer."""
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text())
        except Exception:
            existing = {}
    prev_active = existing.get("active_run_id")
    history = list(existing.get("history") or [])
    entry = {
        "run_id": run_id,
        "recorded_at": utc_now_iso(),
        "receipt_path": str(receipt_path),
        "receipt_sha256": receipt_sha256,
        "gate_passed": bool(gate_passed),
        "metrics": metrics,
    }
    history.append(entry)
    if gate_passed:
        manifest = {
            "schema_version": "rgw.manifest.v1",
            "active_run_id": run_id,
            "previous_run_id": prev_active,
            "active_receipt_path": str(receipt_path),
            "active_receipt_sha256": receipt_sha256,
            "promoted": True,
            "history": history[-20:],
        }
    else:
        manifest = {
            "schema_version": "rgw.manifest.v1",
            "active_run_id": prev_active,
            "previous_run_id": existing.get("previous_run_id"),
            "active_receipt_path": existing.get("active_receipt_path"),
            "active_receipt_sha256": existing.get("active_receipt_sha256"),
            "promoted": False,
            "rejected_run_id": run_id,
            "history": history[-20:],
        }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    return manifest


def rollback_manifest(manifest_path: pathlib.Path) -> dict[str, Any]:
    """Roll back the manifest pointer to `previous_run_id`."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    data = json.loads(manifest_path.read_text())
    prev_id = data.get("previous_run_id")
    if not prev_id:
        raise ValueError("No previous_run_id available to roll back to")
    history = list(data.get("history") or [])
    target = next((h for h in reversed(history) if h.get("run_id") == prev_id), None)
    if not target:
        raise ValueError(f"Previous run {prev_id!r} not found in manifest history")
    rolled = {
        "schema_version": "rgw.manifest.v1",
        "active_run_id": prev_id,
        "previous_run_id": data.get("active_run_id"),
        "active_receipt_path": target.get("receipt_path"),
        "active_receipt_sha256": target.get("receipt_sha256"),
        "promoted": False,
        "rolled_back_from": data.get("active_run_id"),
        "rolled_back_at": utc_now_iso(),
        "history": history,
    }
    manifest_path.write_text(json.dumps(rolled, indent=2, ensure_ascii=False) + "\n")
    return rolled


def run_day7_benchmark(
    gw: "Gateway",
    *,
    seeds: list[dict[str, str]] | None = None,
    out_dir: pathlib.Path | None = None,
    include_issuer_panel: bool = True,
    include_mini_controls: bool = False,
    resolver_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run Day 7 decision benchmark: fresh balanced DOI seeds + separate issuer panel vs single-source baseline."""
    t0 = time.monotonic()
    now = utc_now_iso()
    seed_list = list(seeds or FRESH_BALANCED_DOIS)
    run_id = f"day7_{hashlib.sha256(f'{now}|{len(seed_list)}'.encode()).hexdigest()[:12]}"

    paid_calls = 0
    total_cost_usd = 0.0
    known_wrong_versions = 0
    baseline_single_source_files = 0
    waterfall_verified_works = 0
    waterfall_retrieved_files = 0
    waterfall_permitted_files = 0
    misses: list[dict[str, Any]] = []
    seed_results: list[dict[str, Any]] = []

    for item in seed_list:
        doi = item["doi"]
        st0 = time.monotonic()
        if resolver_fn is not None:
            env = resolver_fn(doi=doi)
        else:
            env = gw.resolve_work(doi=doi, fetch_full_text=True, max_chars=18_000)
        elapsed = round(time.monotonic() - st0, 3)
        cost = float(getattr(env, "cost_usd", 0.0) or 0.0)
        total_cost_usd += cost
        if cost > 0.0 or getattr(env, "tier", "tier1_free") != "tier1_free":
            paid_calls += 1

        data = (env.data or {}) if isinstance(env.data, dict) else {}
        w = data.get("work") or {}
        f = data.get("file") or {}
        r = data.get("rights") or {}
        q = data.get("quarantine") or []
        route_log = data.get("route_log") or []

        # Check wrong-version acceptance: retrieved file while work DOI mismatched or retracted accepted without quarantine
        req_doi_low = doi.strip().lower()
        got_doi_low = str(w.get("doi") or "").strip().lower()
        if got_doi_low and got_doi_low != req_doi_low:
            known_wrong_versions += 1

        # Single-source baseline proxy: OpenAlex best_oa_location direct PDF only (no PMC Cloud / Europe PMC / DataCite)
        oa_hit = any(rl.get("route") == "openalex_best_oa" and rl.get("ok") and not rl.get("quarantined") for rl in route_log)
        if oa_hit:
            baseline_single_source_files += 1

        work_verified = bool(env.ok and (w.get("doi") or w.get("title")))
        file_retrieved = bool(f.get("retrieved"))
        file_permitted = bool(file_retrieved and r.get("reuse_allowed") is True)
        if work_verified:
            waterfall_verified_works += 1
        if file_retrieved:
            waterfall_retrieved_files += 1
        if file_permitted:
            waterfall_permitted_files += 1

        # If DOI not recovered via scholarly waterfall, try DataCite metadata for datasets (e.g. Dryad)
        datacite_info = None
        if not file_retrieved and doi.lower().startswith("10.5061/dryad."):
            try:
                datacite_info = fetch_datacite_doi(doi)
            except Exception:
                datacite_info = None

        if not file_retrieved:
            misses.append({
                "doi": doi,
                "field": item.get("field"),
                "reason": (datacite_info.get("download_gate") if datacite_info else None) or (q[0]["code"] if q else "no_free_full_text_route"),
            })

        seed_results.append({
            "field": item.get("field"),
            "doi": doi,
            "elapsed_s": elapsed,
            "work_verified": work_verified,
            "file_retrieved": file_retrieved,
            "file_source": f.get("source"),
            "file_permitted": file_permitted,
            "license_url": r.get("license_url"),
            "quarantine_codes": [x.get("code") for x in q if isinstance(x, dict)],
            "datacite_is_cited_by": len((datacite_info or {}).get("is_cited_by") or []),
        })

    # Separate issuer & Day-6 prototype verification panel
    issuer_panel: dict[str, Any] = {}
    if include_issuer_panel:
        macro_env = recipe_macro_issuers(gw, issuers="feds,bis,worldbank_okr", query="inflation", limit=2, inspect_workbooks=True)
        total_cost_usd += float(macro_env.cost_usd or 0.0)
        dc_dryad = fetch_datacite_doi("10.5061/dryad.hx3ffbgjj")
        osti = fetch_osti_records(osti_id="3630799")
        ntrs = fetch_ntrs_records(query="solar", page_size=2)
        hf_squad = fetch_hf_revision_card("rajpurkar/squad", kind="datasets", revision="7b6d24c440a36b6815f21b70d25016731768db1f")
        nsf_usa = verify_nsf_usaspending_award("2611922", usaspending_generated_id="ASST_NON_2611922_049")
        issuer_panel = {
            "macro_issuers_ok": macro_env.ok,
            "datacite_dryad_is_cited_by": len(dc_dryad.get("is_cited_by") or []),
            "datacite_dryad_gate": dc_dryad.get("download_gate"),
            "osti_3630799_ok": osti.get("ok"),
            "osti_3630799_award_dedup": (osti.get("items") or [{}])[0].get("award_dedup"),
            "ntrs_has_missing_file_preserved": any(it.get("missing_file") for it in (ntrs.get("items") or [])),
            "hf_squad_card_license": hf_squad.get("card_frontmatter_license"),
            "hf_squad_api_license": hf_squad.get("api_license"),
            "nsf_usaspending_match": bool(nsf_usa.get("fain_match") and nsf_usa.get("uei_match")),
            "nsf_future_period_no_spend_inferred": bool(nsf_usa.get("future_performance_period") and nsf_usa.get("future_spending_inferred") is False),
        }

    # Local Day 4 controls: confirm zero unexplained fan-out & zero leaked revisions
    controls = run_day4_controls(include_mini=include_mini_controls)
    clk = controls["local_checks"]["bitemporal_clock"]
    leaked_revisions = 0 if (clk["at_2024_06_15_no_stale_revival"] and clk["at_2024_08_15_withdrawn_hidden"] and clk["unknown_capture_hidden"]) else 1
    unexplained_fanout = 0 if (not controls["local_checks"]["join_audits"]["naive_rel"]["conserved"] and controls["local_checks"]["join_audits"]["conserved_fema"]["conserved"]) else 1

    wait_time_s = round(time.monotonic() - t0, 3)
    added_verified_works = max(0, waterfall_retrieved_files - baseline_single_source_files)
    decisions_total = waterfall_verified_works + (len(issuer_panel) if include_issuer_panel else 0)
    decisions_per_hour = round((decisions_total / wait_time_s) * 3600.0, 1) if wait_time_s > 0 else 0.0

    gates = {
        "zero_paid_calls": paid_calls == 0 and total_cost_usd == 0.0,
        "zero_known_wrong_versions": known_wrong_versions == 0,
        "zero_unexplained_fanout": unexplained_fanout == 0,
        "zero_leaked_revisions": leaked_revisions == 0,
    }
    all_gates_passed = all(gates.values())

    receipt = {
        "run_id": run_id,
        "observed_at": now,
        "gates": gates,
        "all_gates_passed": all_gates_passed,
        "metrics": {
            "seed_count": len(seed_list),
            "paid_calls": paid_calls,
            "total_cost_usd": round(total_cost_usd, 6),
            "known_wrong_versions": known_wrong_versions,
            "unexplained_fanout": unexplained_fanout,
            "leaked_revisions": leaked_revisions,
            "baseline_single_source_files": baseline_single_source_files,
            "waterfall_verified_works": waterfall_verified_works,
            "waterfall_retrieved_files": waterfall_retrieved_files,
            "added_verified_files_over_baseline": added_verified_works,
            "permitted_files": waterfall_permitted_files,
            "wait_time_s": wait_time_s,
            "decisions_per_hour": decisions_per_hour,
            "miss_count": len(misses),
        },
        "misses": misses,
        "seed_results": seed_results,
        "issuer_panel": issuer_panel,
    }
    receipt_json = json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True)
    receipt_sha = hashlib.sha256(receipt_json.encode("utf-8")).hexdigest()
    receipt["receipt_sha256"] = receipt_sha

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = out_dir / f"{run_id}.receipt.json"
        receipt_path.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
        manifest = update_manifest_pointer(
            out_dir / "manifest.json",
            run_id=run_id,
            receipt_path=receipt_path,
            receipt_sha256=receipt_sha,
            gate_passed=all_gates_passed,
            metrics=receipt["metrics"],
        )
        receipt["manifest"] = manifest

    return receipt
