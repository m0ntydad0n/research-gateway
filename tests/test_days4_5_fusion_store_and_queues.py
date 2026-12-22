"""Regression and acceptance tests for Days 4-5: DuckDB fusion store, controls, macro issuers, and exception queues."""
from __future__ import annotations

import io
import pathlib
import zipfile
from decimal import Decimal
from typing import Any

import pytest

from rgw.adapters.tier1 import feeds_ai
from rgw.core.models import Envelope
from rgw.core.router import RECIPES, Gateway
from rgw.fusion.dossiers import ( 
    run_day4_controls,
    run_grant_exception_dossier,
    run_lender_exception_dossier,
)
from rgw.fusion.macro_issuers import ( 
    classify_artifact_role,
    inspect_xlsx_sheets,
    recipe_macro_issuers,
)
from rgw.fusion.mini_lake import expand_lake_sql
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


# ---------------------------------------------------------------------------
# Day 4: Local DuckDB receipt/claim/diff store, join audit, revision-first clock
# ---------------------------------------------------------------------------

def test_day4_join_audit_catches_fanout_and_verifies_conserved_grain(require_fusion):
    with FusionStore(":memory:") as store:
        store.con.execute("CREATE TEMP TABLE loans(id INT, lei VARCHAR, county VARCHAR, amt DECIMAL(18,2))")
        store.con.execute("INSERT INTO loans VALUES (1,'A','06037',100),(2,'A','06037',250),(3,'B','36061',400)")
        store.con.execute("CREATE TEMP TABLE rels(lei VARCHAR, parent VARCHAR)")
        store.con.execute("INSERT INTO rels VALUES ('A','P1'),('A','P2'),('B','P3')")

        inflated = audit_join(
            store.con,
            label="naive_rel",
            base_sql="SELECT id, amt FROM loans",
            joined_sql="SELECT l.id, l.amt FROM loans l LEFT JOIN rels r USING (lei)",
            key_col="id",
            sum_col="amt",
        )
        assert not inflated.conserved
        assert inflated.base_rows == 3
        assert inflated.joined_rows == 5
        assert inflated.extra_rows == 2
        assert any(r.startswith("row_fanout:") for r in inflated.reasons)
        assert any(r.startswith("sum_not_conserved:") for r in inflated.reasons)

        conserved = audit_join(
            store.con,
            label="collapsed_rel",
            base_sql="SELECT id, amt FROM loans",
            joined_sql="SELECT l.id, l.amt FROM loans l LEFT JOIN (SELECT lei, COUNT(*) AS n_rel FROM rels GROUP BY lei) r USING (lei)",
            key_col="id",
            sum_col="amt",
        )
        assert conserved.conserved
        assert conserved.extra_rows == 0
        assert conserved.sum_delta == "0.000000"


def test_day4_revision_first_clock_prevents_stale_revival_and_hides_unknown_and_withdrawn(require_fusion):
    with FusionStore(":memory:") as store:
        r1, new1 = store.stage_receipt(source="s", request_key="k", content_sha256="sha1", observed_at="2026-01-01T00:00:00Z")
        r1_again, new2 = store.stage_receipt(source="s", request_key="k", content_sha256="sha1", observed_at="2026-01-02T00:00:00Z")
        assert new1 is True and new2 is False and r1 == r1_again
        assert store.summary_counts()["receipt"] == 1
        assert store.summary_counts()["receipt_observation"] == 2

        a1 = store.add_artifact(namespace="n", canonical_id="id1", artifact_role="paper", locator="https://ex/1", retrieval_status="ok", receipt_id=r1)
        c1, c1_new = store.add_claim(subject_id="e1", predicate="p", origin_family="o1", artifact_id=a1, receipt_id=r1, version=1, numeric_value="10", valid_from="2024-01-01", valid_to="2024-12-31", published_at="2024-02-01", seen_at="2024-03-01", ready_at="2024-04-01", content_sha256="sha1")
        c1_dup, c1_dup_new = store.add_claim(subject_id="e1", predicate="p", origin_family="o1", artifact_id=a1, receipt_id=r1_again, version=1, numeric_value="10", valid_from="2024-01-01", valid_to="2024-12-31", published_at="2024-02-01", seen_at="2024-03-01", ready_at="2024-04-01", content_sha256="sha1")
        assert c1 == c1_dup and c1_new is True and c1_dup_new is False
        assert store.summary_counts()["claim"] == 1

        # Version 2 shifts valid_from forward to 2024-07-01 (known at 2024-06-01)
        store.add_claim(subject_id="e1", predicate="p", origin_family="o1", artifact_id=a1, receipt_id=r1, version=2, numeric_value="11", valid_from="2024-07-01", valid_to="2024-12-31", published_at="2024-05-01", seen_at="2024-05-15", ready_at="2024-06-01", content_sha256="sha2")
        # Version 3 withdraws the claim at 2024-08-01
        store.add_claim(subject_id="e1", predicate="p", origin_family="o1", artifact_id=a1, receipt_id=r1, version=3, numeric_value=None, valid_from="2024-07-01", valid_to="2024-12-31", published_at="2024-08-01", seen_at="2024-08-01", ready_at="2024-08-01", withdrawn=True, content_sha256="sha3")
        # Unknown capture (seen_at=None) must fail closed
        store.add_claim(subject_id="e2", predicate="p", origin_family="o2", artifact_id=a1, receipt_id=r1, version=1, numeric_value="99", valid_from="2024-01-01", published_at="2024-02-01", seen_at=None, ready_at="2024-03-01", content_sha256="sha4")

        assert [(r["subject_id"], r["version"], r["numeric_value"]) for r in store.as_of_claims("2024-05-01")] == [("e1", 1, "10")]
        # Crucial revision-first test: at 2024-06-15, v2 is visible and invalid yet -> v1 MUST NOT revive!
        assert store.as_of_claims("2024-06-15") == []
        assert [(r["subject_id"], r["version"], r["numeric_value"]) for r in store.as_of_claims("2024-07-15")] == [("e1", 2, "11")]
        assert store.as_of_claims("2024-08-15") == []


def test_day4_scoped_comparisons_origin_dedup_and_statistical_firewalls():
    # Population WDI vs OWID different basis -> incomparable (never silently combined)
    pop = compare_claims(
        {"subject_id": "JPN", "role": "country", "predicate": "pop", "unit": "persons", "basis": "wdi", "population": "all", "period": "2024", "numeric_value": "123975371", "origin_family": "wb"},
        {"subject_id": "JPN", "role": "country", "predicate": "pop", "unit": "persons", "basis": "owid", "population": "all", "period": "2024", "numeric_value": "123753041", "origin_family": "owid"},
    )
    assert pop["outcome"] == "incomparable"

    # Missing is NEVER zero
    miss = compare_claims(
        {"subject_id": "US", "role": "macro", "predicate": "cpi", "unit": "idx", "basis": "nsa", "population": "CPI-W", "period": "2025-10", "numeric_value": None, "origin_family": "bls"},
        {"subject_id": "US", "role": "macro", "predicate": "cpi", "unit": "idx", "basis": "nsa", "population": "CPI-W", "period": "2025-10", "numeric_value": "0", "origin_family": "other"},
    )
    assert miss["outcome"] == "unknown"

    # Exact decimal accounting identity
    acct = verify_accounting_identity("36218605311689.91", ["28848809096993.83", "7369796214696.08"])
    assert acct["ok"] is True and acct["residual"] == "0.00"

    # Origin family + payload hash deduplication
    ded = dedupe_origin_families([
        {"claim_id": "1", "origin_family": "trial:NCT1", "content_sha256": "a"},
        {"claim_id": "2", "origin_family": "trial:NCT1", "content_sha256": "b"},
        {"claim_id": "3", "origin_family": "wire:r", "content_sha256": "same_hash"},
        {"claim_id": "4", "origin_family": "repost:y", "content_sha256": "same_hash"},
    ])
    assert ded["raw_claim_count"] == 4 and ded["independent_origin_count"] == 2

    # Benjamini-Yekutieli on 62 x 203 = 12,586 slots matches synthesis (~3.97e-7, 629.3 null FPs)
    by = benjamini_yekutieli([1.0] * 12586, q=0.05)
    assert abs(by["expected_nominal_false_positives_if_all_null"] - 629.3) < 1e-6
    assert abs(by["rank1_threshold"] - 3.97e-7) < 2e-8

    ebh = ebh_select([30.0, 1.0], q=0.05)
    assert ebh["rejected_count"] == 0
    assert split_conformal_quantile([1.0, 2.0, 3.0, 4.0, 5.0], alpha=0.10) == float("inf")
    assert split_conformal_quantile([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0], alpha=0.10) == 9.0


def test_day4_duckdb_replay_controls(require_fusion):
    local_report = run_day4_controls(include_mini=False)
    assert local_report["local_checks"]["bitemporal_clock"]["at_2024_06_15_no_stale_revival"] is True
    assert local_report["local_checks"]["bitemporal_clock"]["receipt_replay_idempotent"] is True
    assert local_report["local_checks"]["bitemporal_clock"]["claim_replay_idempotent"] is True


def test_remote_lake_uses_configured_mount_and_remote_python(monkeypatch):
    from types import SimpleNamespace
    from rgw.fusion import mini_lake

    calls = []

    def fake_run(cmd, **options):
        calls.append((cmd, options["input"]))
        return SimpleNamespace(returncode=0, stdout='RGW_JSON:{"ok":true,"columns":[],"rows":[]}', stderr="")

    monkeypatch.setenv("RGW_MINI_LAKE_DIR", "/srv/example")
    monkeypatch.setattr(mini_lake.subprocess, "run", fake_run)
    result = mini_lake.run_mini_sql("SELECT count(*) FROM '@sample.parquet'", ssh_host="example.invalid")
    assert result["ok"] and len(calls) == 1
    cmd, sql = calls[0]
    assert cmd[-2] == "example.invalid" and cmd[-1].startswith("python3 -c ")
    assert sql == "SELECT count(*) FROM '/srv/example/sample.parquet'"


def test_day4_mini_lake_sql_read_only_guard():
    expanded, tables = expand_lake_sql("SELECT COUNT(*) FROM '@hmda_lar_2024.parquet'")
    assert "/data/lake/hmda_lar_2024.parquet" in expanded
    assert tables == ["hmda_lar_2024.parquet"]
    for bad in (
        "DROP TABLE x",
        "SELECT * FROM '@a.parquet'; DELETE FROM x",
        "COPY (SELECT 1) TO '/tmp/x.parquet'",
        "ATTACH '/tmp/x.db'",
    ):
        with pytest.raises(ValueError):
            expand_lake_sql(bad)


# ---------------------------------------------------------------------------
# Day 5: RDF feed fix (BIS), workbook sheet parser, macro issuers, lender & grant queues
# ---------------------------------------------------------------------------

def test_day5_rdf_feed_parser_and_xlsx_sheet_inspector():
    bis_rdf = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
      <channel rdf:about="https://www.bis.org/doclist/wppubls.rss"><title>BIS Working Papers</title></channel>
      <item rdf:about="https://www.bis.org/publ/work1000.htm">
        <title>Dollar beta and stock returns</title>
        <link>https://www.bis.org/publ/work1000.htm</link>
        <dc:date>2022-02-01</dc:date>
      </item>
    </rdf:RDF>"""
    ftype, ftitle, items = feeds_ai._parse_feed_xml(bis_rdf, "https://www.bis.org/doclist/wppubls.rss", limit=5)
    assert ftype == "rdf"
    assert ftitle == "BIS Working Papers"
    assert len(items) == 1 and items[0]["url"] == "https://www.bis.org/publ/work1000.htm"

    # Build a synthetic 10-sheet xlsx workbook in memory
    buf = io.BytesIO()
    sheet_names = [f"Sheet_{i}" for i in range(1, 11)]
    wb_xml = "<?xml version='1.0'?><workbook><sheets>" + "".join(f"<sheet name='{s}' sheetId='{i}'/>" for i, s in enumerate(sheet_names, 1)) + "</sheets></workbook>"
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
    assert inspect_xlsx_sheets(buf.getvalue()) == sheet_names
    assert classify_artifact_role(url="https://atlantafed.org/19-online-appendix.pdf") == "appendix"
    assert classify_artifact_role(filename="CMO-Historical-Data-Annual.xlsx") == "workbook"
    assert classify_artifact_role(url="https://federalreserve.gov/feds/2026076pap.pdf") == "paper"


def test_day5_lender_exception_dossier_reproduces_51_rows_with_cards_and_falsifiers(require_fusion, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")

    def fake_sql(sql: str) -> dict[str, Any]:
        if "accidental_numeric_edges" in sql:
            return {"ok": True, "columns": ["accidental_numeric_edges", "strict_passes"], "rows": [[611, 0]]}
        if "GROUP BY asset_band" in sql:
            return {"ok": True, "columns": ["asset_band", "certs", "with_lar", "lar_rows"], "rows": [["above", 2502, 2021, 3038692], ["at_or_below", 17, 2, 51], ["unmatched", 8, 0, 0]]}
        return {
            "ok": True,
            "columns": ["CERT", "fdic_name", "fdic_city", "lei", "asset_k", "lar_rows"],
            "rows": [
                ["12893", "FIRST STATE BANK OF DECATUR", "DECATUR", "254900PF1ET8TU7AX329", 53011, 34],
                ["29449", "FIRST FEDERAL BANK", "LAKE CITY", "254900S293MIVH34PR45", 40542, 17],
            ],
        }

    def fake_call(source_id: str, params=None, **kwargs):
        assert source_id == "kyb.gleif_lei"
        lei = params["lei"]
        cert = "12893" if lei == "254900PF1ET8TU7AX329" else "29449"
        name = "First State Bank of Michigan" if cert == "12893" else "First Federal Bank"
        return Envelope(ok=True, source=source_id, data={"entity": {
            "lei": lei, "legal_name": name, "registration_authority_id": "RA000744",
            "registration_authority_entity_id": cert, "registration_initial_date": "2020-01-01",
            "registration_last_update": "2025-09-01",
        }}).finalize()

    monkeypatch.setattr(gw, "call", fake_call)
    db = tmp_path / "fusion.duckdb"
    env = run_lender_exception_dossier(
        gw,
        report_year=2024,
        db_path=db,
        sql_runner=fake_sql,
        fdic_assets_override=[{"CERT": 12893, "ASSET": 53011}, {"CERT": 29449, "ASSET": 40542}],
    )
    assert env.ok and env.cost_usd == 0.0
    assert env.data["exception_count"] == 2
    assert env.data["exception_total_hmda_rows"] == 51
    assert env.data["shifted_cert_control"] == {"accidental_numeric_edges": 611, "strict_passes": 0}
    assert all(e["authority_verified"] is True and e["classification"] == "coverage_question_not_violation" for e in env.data["exceptions"])
    with FusionStore(db) as store:
        cards = store.list_review_queue(queue_kind="lender_exemption_coverage_question")
        assert len(cards) == 2
        assert cards[0]["receipt_ids"] and cards[0]["span_refs"] and "RA000744" in cards[0]["falsifier"]


def test_day5_grant_exception_dossier_recovers_six_adjacent_cores_and_never_infers_uei(require_fusion, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    cores_6 = ["U19AI110818", "U01HG011755", "UM1HG008895", "R01MH109903", "U54DK105566", "P50HG006193"]

    def fake_call(source_id: str, params=None, **kwargs):
        if source_id == "gov.usaspending":
            return Envelope(ok=True, source=source_id, data={"items": [
                {"award_id": c, "recipient": "BROAD INSTITUTE", "recipient_uei": None, "recipient_uei_unavailable_reason": "not_present_in_award_row"}
                for c in cores_6
            ]}).finalize()
        if source_id == "research.pubmed":
            return Envelope(ok=True, source=source_id, data={"items": [{"pmid": "42776142", "pmcid": "PMC13659245", "doi": "10.1002/pd.70246", "title": "Grant Paper"}]}).finalize()
        raise AssertionError(f"Unexpected call: {source_id}")

    def fake_resolve(**kwargs):
        return Envelope(ok=True, source="rgw.resolve", data={
            "work": {"pmcid": "PMC13659245", "doi": "10.1002/pd.70246", "title": "Grant Paper", "grants": [{"grant_id": "U19AI110818"}, {"grant_id": "U24HG006834"}]},
            "file": {"retrieved": True, "source": "europepmc_fulltext_xml", "paragraph_count": 44, "text_preview": "Funded by U19AI110818"},
            "rights": {"license_url": "https://creativecommons.org/licenses/by/4.0/", "reuse_allowed": True},
        }).finalize()

    def fake_sql(sql: str) -> dict[str, Any]:
        if "GROUP BY fy" in sql:
            return {"ok": True, "columns": ["fy", "total_rows", "distinct_cores", "parent_rows", "distinct_zips"], "rows": [["2024", 120, 80, 75, 2], ["2025", 40, 30, 28, 2]]}
        return {
            "ok": True,
            "columns": ["CORE_PROJECT_NUM", "fy", "rows_in_fy", "parent_rows", "subproject_rows", "org_name", "org_zip"],
            "rows": [[c, "2024", 7 if c == "U19AI110818" else 1, 1, 6 if c == "U19AI110818" else 0, "BROAD INSTITUTE, INC.", "02142"] for c in cores_6],
        }

    monkeypatch.setattr(gw, "call", fake_call)
    monkeypatch.setattr(gw, "resolve_work", fake_resolve)
    db = tmp_path / "fusion.duckdb"
    env = run_grant_exception_dossier(gw, db_path=db, sql_runner=fake_sql)
    assert env.ok and env.cost_usd == 0.0
    assert env.data["uei_inferred"] is False
    assert len(env.data["award_in_2025"]) == 0
    assert len(env.data["award_only_2024"]) == 6
    assert all(u["recipient_uei"] is None and u["uei_inferred"] is False for u in env.data["uei_audit"])
    assert "macro_issuers" in RECIPES and "lender_exception_queue" in RECIPES and "grant_exception_queue" in RECIPES
