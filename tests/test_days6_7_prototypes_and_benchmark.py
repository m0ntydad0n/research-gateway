"""Regression and acceptance tests for Days 6-7: Prototypes, alternate name blocks, Day 7 benchmark, manifest rollback, and study freeze."""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from rgw.core.models import Envelope
from rgw.core.router import Gateway
from rgw.fusion.benchmark import (
    freeze_study_protocol,
    rollback_manifest,
    run_day7_benchmark,
    update_manifest_pointer,
)
from rgw.fusion.prototypes import (
    benchmark_alternate_name_blocks,
    deduplicate_award_forms,
    fetch_datacite_doi,
    fetch_hal_works,
    fetch_hf_revision_card,
    fetch_ntrs_records,
    fetch_osf_preprints,
    fetch_osti_records,
    verify_nsf_usaspending_award,
)


def _fake_resp(url: str, *, status: int = 200, json_body: Any = None, text: str = "") -> Any:
    raw_text = json.dumps(json_body) if json_body is not None else text
    return SimpleNamespace(status_code=status, url=url, headers={}, content=raw_text.encode("utf-8"), text=raw_text)


def test_day6_datacite_preserves_is_cited_by_and_dryad_gate(monkeypatch: pytest.MonkeyPatch):
    def fake_fetch(url: str, **kw):
        return _fake_resp(url, json_body={
            "data": {"attributes": {
                "doi": "10.5061/dryad.hx3ffbgjj",
                "titles": [{"title": "Dryad Dataset"}],
                "publisher": "Dryad",
                "publicationYear": 2023,
                "types": {"resourceTypeGeneral": "Dataset"},
                "url": "https://datadryad.org/stash/dataset/doi:10.5061/dryad.hx3ffbgjj",
                "rightsList": [{"rights": "CC0 1.0", "rightsIdentifier": "CC0-1.0"}],
                "relatedIdentifiers": [{"relationType": "IsCitedBy", "relatedIdentifier": "10.1111/gcb.16608", "relatedIdentifierType": "DOI", "resourceTypeGeneral": "JournalArticle"}],
            }}
        })
    monkeypatch.setattr("rgw.fusion.prototypes.safe_fetch", fake_fetch)
    res = fetch_datacite_doi("10.5061/dryad.hx3ffbgjj")
    assert res["ok"] is True
    assert res["download_gate"] == "dryad_bearer_401_required"
    assert len(res["is_cited_by"]) == 1
    assert res["is_cited_by"][0]["identifier"] == "10.1111/gcb.16608"
    assert res["is_cited_by"][0]["not_proof_of_use"] is True


def test_day6_osti_deduplicates_award_forms_and_ntrs_preserves_missing_file(monkeypatch: pytest.MonkeyPatch):
    ded = deduplicate_award_forms(["DE-AC05-76RL01830", "AC05-76RL01830", "AC0576RL01830"])
    assert ded["raw_count"] == 3 and ded["canonical_count"] == 1 and ded["duplicates_collapsed"] == 2
    assert ded["awards"][0]["is_duplicate_representation"] is True

    def fake_fetch(url: str, **kw):
        if "osti.gov" in url:
            return _fake_resp(url, json_body=[{
                "osti_id": "3630799",
                "doi": "10.2172/3630799",
                "title": "Grid Modernization Report",
                "product_type": "Technical Report",
                "doe_contract_number": "AC05-76RL01830; DE-AC05-76RL01830",
                "links": [{"rel": "fulltext", "href": "https://www.osti.gov/servlets/purl/3630799"}],
            }])
        return _fake_resp(url, json_body={
            "results": [
                {"id": 1, "title": "Solar Report", "distribution": "PUBLIC", "copyright": {"determinationType": "GOV_PUBLIC_USE_PERMITTED"}, "downloads": [{"links": {"pdf": "/api/citations/1/downloads/1.pdf", "fulltext": "/api/citations/1/downloads/1.txt"}}]},
                {"id": 2, "title": "No Download Record", "distribution": "PUBLIC", "downloads": []},
            ]
        })
    monkeypatch.setattr("rgw.fusion.prototypes.safe_fetch", fake_fetch)
    osti = fetch_osti_records(osti_id="3630799")
    assert osti["ok"] and osti["items"][0]["award_dedup"]["canonical_count"] == 1
    assert osti["items"][0]["award_dedup"]["duplicates_collapsed"] == 1
    ntrs = fetch_ntrs_records(query="solar", page_size=2)
    assert ntrs["ok"] and ntrs["items"][0]["missing_file"] is False and ntrs["items"][0]["ocr_note"] is not None
    assert ntrs["items"][1]["missing_file"] is True and ntrs["items"][1]["file_unavailable_reason"] == "no_downloads_attached"


def test_day6_hf_revision_card_separates_card_vs_null_license_and_nsf_usaspending_no_future_spend(monkeypatch: pytest.MonkeyPatch):
    def fake_fetch(url: str, **kw):
        if "huggingface.co/api/datasets/rajpurkar/squad" in url:
            return _fake_resp(url, json_body={"sha": "7b6d24c440a36b6815f21b70d25016731768db1f", "gated": False, "tags": [], "cardData": {}})
        if "/raw/7b6d24c440a36b6815f21b70d25016731768db1f/README.md" in url:
            return _fake_resp(url, text="---\nlicense: cc-by-sa-4.0\n---\n# SQuAD")
        if "huggingface.co/api/datasets/org/unlicensed" in url:
            return _fake_resp(url, json_body={"sha": "abc123", "gated": True, "tags": [], "cardData": {}})
        if "/raw/abc123/README.md" in url:
            return _fake_resp(url, text="# No YAML license")
        if "api.nsf.gov" in url:
            return _fake_resp(url, json_body={"response": {"award": [{"id": "2611922", "ueiNumber": "NTLHJXM55KZ6", "awardeeName": "Arizona State University", "startDate": "01/01/2027"}]}})
        if "api.usaspending.gov" in url:
            return _fake_resp(url, json_body={"fain": "2611922", "recipient": {"recipient_uei": "NTLHJXM55KZ6", "recipient_name": "ARIZONA STATE UNIVERSITY"}, "period_of_performance": {"start_date": "2027-01-01"}})
        raise AssertionError(url)
    monkeypatch.setattr("rgw.fusion.prototypes.safe_fetch", fake_fetch)

    squad = fetch_hf_revision_card("rajpurkar/squad", revision="7b6d24c440a36b6815f21b70d25016731768db1f")
    assert squad["ok"] and squad["api_license"] is None and squad["card_frontmatter_license"] == "cc-by-sa-4.0" and squad["license_quarantined"] is False
    unlic = fetch_hf_revision_card("org/unlicensed")
    assert unlic["ok"] and unlic["gated"] is True and unlic["effective_license"] is None and unlic["license_quarantined"] is True

    nsf = verify_nsf_usaspending_award("2611922", today="2026-12-12")
    assert nsf["ok"] and nsf["fain_match"] is True and nsf["uei_match"] is True
    assert nsf["future_performance_period"] is True and nsf["future_spending_inferred"] is False


def test_day6_osf_missing_file_hal_deposit_flag_and_alternate_blocks(monkeypatch: pytest.MonkeyPatch):
    def fake_fetch(url: str, **kw):
        if "api.osf.io" in url:
            return _fake_resp(url, json_body={"data": [{"id": "e1", "attributes": {"title": "Earth", "is_withdrawn": False, "version": 1}, "relationships": {"primary_file": {"links": {}}}, "links": {"html": "https://osf.io/e1"}}]})
        return _fake_resp(url, json_body={"response": {"docs": [{"halId_s": "hal-02120488", "title_s": ["PV"], "fileMain_s": "https://hal.science/hal-02120488/document", "licence_s": None, "version_i": 1}]}})
    monkeypatch.setattr("rgw.fusion.prototypes.safe_fetch", fake_fetch)
    osf = fetch_osf_preprints(provider="eartharxiv", limit=1)
    assert osf["ok"] and osf["items"][0]["primary_file_missing"] is True
    hal = fetch_hal_works(query="photovoltaic", rows=1)
    assert hal["ok"] and hal["items"][0]["deposit_authorization_not_cc"] is True

    bm = benchmark_alternate_name_blocks(sql_runner=lambda sql: {
        "ok": True,
        "columns": ["block_name", "true_overlap", "candidate_pairs", "block_true_hits", "reciprocal_accepted", "reciprocal_agree"],
        "rows": [
            ["baseline_norm_name_state", 13370, 8400, 8199, 8020, 7912],
            ["alt_core_name_stripped_suffix_state", 13370, 9200, 8950, 8600, 8450],
            ["union_all_three_blocks", 13370, 22000, 10200, None, None],
        ],
    })
    assert bm["ok"] and bm["blocks"][0]["block_recall_ceiling_pct"] == 61.32
    assert bm["blocks"][2]["block_recall_ceiling_pct"] > bm["blocks"][0]["block_recall_ceiling_pct"]


def test_day7_benchmark_gates_manifest_rollback_and_study_freeze(require_fusion, tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    seeds = [
        {"field": "biomed", "doi": "10.1371/journal.pmed.0020124"},
        {"field": "cs", "doi": "10.18653/v1/N19-1423"},
    ]

    def fake_resolver(*, doi: str):
        return Envelope(ok=True, source="rgw.resolve", tier="tier1_free", cost_usd=0.0, data={
            "work": {"doi": doi, "title": "Paper"},
            "file": {"retrieved": True, "source": "pmc_cloud_s3" if "1371" in doi else "openalex_best_oa"},
            "rights": {"license_url": "https://creativecommons.org/licenses/by/4.0/", "reuse_allowed": True},
            "quarantine": [],
            "route_log": [{"route": "pmc_cloud_s3" if "1371" in doi else "openalex_best_oa", "ok": True, "quarantined": False}],
        }).finalize()

    out_dir = tmp_path / "bench"
    r1 = run_day7_benchmark(gw, seeds=seeds, out_dir=out_dir, include_issuer_panel=False, resolver_fn=fake_resolver)
    assert r1["all_gates_passed"] is True
    assert r1["metrics"]["paid_calls"] == 0
    assert r1["metrics"]["added_verified_files_over_baseline"] == 1
    assert r1["metrics"]["permitted_files"] == 2
    assert r1["manifest"]["active_run_id"] == r1["run_id"]

    # Promote second run then roll back to r1 by manifest pointer
    mpath = out_dir / "manifest.json"
    m2 = update_manifest_pointer(mpath, run_id="day7_second", receipt_path=out_dir / "r2.json", receipt_sha256="sha2", gate_passed=True, metrics={})
    assert m2["active_run_id"] == "day7_second" and m2["previous_run_id"] == r1["run_id"]
    # Failed gate must NOT replace active pointer
    m_fail = update_manifest_pointer(mpath, run_id="day7_bad", receipt_path=out_dir / "bad.json", receipt_sha256="shab", gate_passed=False, metrics={})
    assert m_fail["active_run_id"] == "day7_second" and m_fail["promoted"] is False
    # Roll back to r1
    rolled = rollback_manifest(mpath)
    assert rolled["active_run_id"] == r1["run_id"] and rolled["rolled_back_from"] == "day7_second"

    # Preregistered study freeze
    freeze_path = tmp_path / "study_freeze.json"
    proto = freeze_study_protocol(
        study_id="test_study",
        question="q", exposure_path="e", outcome_grain="g", admissible_clock="c",
        controls=["c1"], horizons=["h1"], exclusions=["x1"], effect_floor="f",
        dependence_unit="u", null_simulation="n", test_family_size=12586,
        stopping_rule="s", holdout_period="2025", unseen_entity_families=["f1"],
        out_path=freeze_path,
    )
    assert freeze_path.is_file() and len(proto["protocol_sha256"]) == 64
    assert abs(proto["test_family"]["by_rank1_threshold"] - 3.97e-7) < 2e-8


def test_wired_day6_adapters_registered_and_invokable(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    from rgw.core.router import ADAPTER_HANDLERS, SOURCES

    for sid in ("research.datacite", "research.tech_reports", "research.preprints", "gov.nsf_awards"):
        assert sid in SOURCES and sid in ADAPTER_HANDLERS
        assert SOURCES[sid].tier == "tier1_free" and SOURCES[sid].estimated_cost_usd == 0.0

    def fake_fetch(url: str, **kw):
        if "api.datacite.org" in url:
            return _fake_resp(url, json_body={"data": {"attributes": {"doi": "10.5061/dryad.hx3ffbgjj", "titles": [{"title": "Dryad"}], "types": {"resourceTypeGeneral": "Dataset"}, "url": "https://datadryad.org/x", "rightsList": [], "relatedIdentifiers": [{"relationType": "IsCitedBy", "relatedIdentifier": "10.1111/gcb.16608"}]}}})
        if "osti.gov" in url:
            return _fake_resp(url, json_body=[{"osti_id": "3630799", "doi": "10.2172/3630799", "title": "Grid", "product_type": "Technical Report", "doe_contract_number": "AC05-76RL01830", "links": [{"rel": "fulltext", "href": "https://www.osti.gov/servlets/purl/3630799"}]}])
        if "archives-ouvertes.fr" in url:
            return _fake_resp(url, json_body={"response": {"docs": [{"halId_s": "hal-1", "title_s": ["PV"], "fileMain_s": "https://hal.science/hal-1/document", "licence_s": None}]}})
        if "api.nsf.gov" in url:
            return _fake_resp(url, json_body={"response": {"award": [{"id": "2611922", "ueiNumber": "NTLHJXM55KZ6", "awardeeName": "ASU", "startDate": "01/01/2027"}]}})
        if "api.usaspending.gov" in url:
            return _fake_resp(url, json_body={"fain": "2611922", "recipient": {"recipient_uei": "NTLHJXM55KZ6", "recipient_name": "ASU"}, "period_of_performance": {"start_date": "2027-01-01"}})
        if "huggingface.co/api/datasets/rajpurkar/squad" in url:
            return _fake_resp(url, json_body={"sha": "7b6d24", "gated": False, "tags": [], "cardData": {}})
        if "/raw/7b6d24/README.md" in url:
            return _fake_resp(url, text="---\nlicense: cc-by-sa-4.0\n---\n")
        raise AssertionError(url)

    monkeypatch.setattr("rgw.fusion.prototypes.safe_fetch", fake_fetch)
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    assert gw.call("research.datacite", {"doi": "10.5061/dryad.hx3ffbgjj"}, no_cache=True).ok
    assert gw.call("research.tech_reports", {"provider": "osti", "osti_id": "3630799"}, no_cache=True).ok
    assert gw.call("research.preprints", {"provider": "hal", "query": "pv"}, no_cache=True).ok
    nsf = gw.call("gov.nsf_awards", {"award_id": "2611922"}, no_cache=True)
    assert nsf.ok and nsf.data["fain_match"] is True and nsf.data["future_spending_inferred"] is False
    hf = gw.call("ai.huggingface", {"kind": "datasets", "repo_id": "rajpurkar/squad", "revision": "7b6d24"}, no_cache=True)
    assert hf.ok and hf.data["effective_license"] == "cc-by-sa-4.0"

