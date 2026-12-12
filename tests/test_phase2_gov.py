"""Offline unit tests for Phase 2 gov pack (6 $0 no-key adapters, total 50 sources)."""
from __future__ import annotations

import pathlib

import httpx
import pytest

from rgw.adapters.tier1 import gov_public as gov
from rgw.core.router import Gateway, SOURCES
from rgw.core.source_tiers import classify_source_tier


def test_gov_pack_registration_and_primary_filing_tiers(tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    gov_sources = {s.id for s in gw.discover(pack="gov")}
    expected = {
        "gov.federal_register",
        "gov.ecfr",
        "gov.usaspending",
        "org.nonprofit_990",
        "macro.bls",
        "macro.treasury_fiscal",
        "macro.global",
        "health.fda_trials",
        "gov.census_legal",
        "gov.nsf_awards",
    }
    assert gov_sources == expected
    assert len(SOURCES) == 66
    for sid in expected:
        assert SOURCES[sid].tier == "tier1_free"
        assert SOURCES[sid].estimated_cost_usd == 0.0
        assert classify_source_tier(source_id=sid) == "primary_filing"


def test_federal_register_search_and_detail(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url, params=None, **kw):
        if url.endswith("/2026-01679.json"):
            return httpx.Response(
                200,
                json={
                    "document_number": "2026-01679",
                    "title": "Hours of Service Rule",
                    "type": "Rule",
                    "citation": "91 FR 1234",
                    "publication_date": "2026-02-01",
                    "effective_on": "2026-04-01",
                    "comments_close_on": "2026-03-01",
                    "agencies": [{"name": "FMCSA"}],
                    "cfr_references": [{"title": 49, "part": 395}],
                    "abstract": "Updates driver rest rules.",
                    "html_url": "https://www.federalregister.gov/d/2026-01679",
                },
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200,
            json={
                "count": 1,
                "results": [
                    {
                        "document_number": "2026-01679",
                        "title": "Hours of Service Rule",
                        "type": "Rule",
                        "publication_date": "2026-02-01",
                        "agencies": [{"name": "FMCSA"}],
                        "abstract": "Updates driver rest rules.",
                        "html_url": "https://www.federalregister.gov/d/2026-01679",
                    }
                ],
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.get", fake_get)
    env_s = gov.gov_federal_register("trucking", agency="federal-motor-carrier-safety-administration", doc_type="RULE")
    assert env_s.ok and env_s.stage == "federal_register_search" and env_s.data["count"] == 1

    env_d = gov.gov_federal_register(document_number="2026-01679")
    assert env_d.ok and env_d.stage == "federal_register_doc"
    assert env_d.data["effective_on"] == "2026-04-01"
    assert "49 CFR 395" in env_d.data["cfr_references"]


def test_ecfr_search_section_and_xxe_guard(monkeypatch: pytest.MonkeyPatch):
    gov._ECFR_TITLES_CACHE["titles"] = []
    gov._ECFR_TITLES_CACHE["fetched_at"] = 0.0

    def fake_get(url, params=None, **kw):
        if "titles.json" in url:
            return httpx.Response(
                200,
                json={"titles": [{"number": 49, "name": "Transportation", "latest_issue_date": "2026-12-02", "up_to_date_as_of": "2026-12-04", "reserved": False}]},
                request=httpx.Request("GET", url),
            )
        if "/full/" in url:
            if params and params.get("section") == "999.9":
                return httpx.Response(200, text="<!DOCTYPE foo [<!ENTITY xxe 'bad'>]><DIV8/>", request=httpx.Request("GET", url))
            xml = '<DIV8 N="395.3" TYPE="SECTION"><HEAD>§ 395.3 Maximum driving time.</HEAD><P>11-hour driving limit.</P></DIV8>'
            return httpx.Response(200, text=xml, request=httpx.Request("GET", url))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "hierarchy": {"title": "49", "part": "395", "section": "395.3"},
                        "headings": {"section": "Maximum driving time"},
                        "full_text_excerpt": "<strong>11-hour</strong> driving limit",
                    },
                    {
                        "hierarchy": {"title": "29", "part": "785", "section": "785.7"},
                        "headings": {"section": "Other"},
                        "full_text_excerpt": "Other title",
                    },
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.get", fake_get)
    e_search = gov.gov_ecfr("driving limit", title=49)
    assert e_search.ok and e_search.stage == "ecfr_search" and e_search.data["count"] == 1
    assert e_search.data["items"][0]["cfr_ref"] == "49 CFR 395.3"
    assert "<strong>" not in e_search.data["items"][0]["excerpt"]

    e_sec = gov.gov_ecfr(title=49, section="395.3")
    assert e_sec.ok and e_sec.stage == "ecfr_section" and "11-hour driving limit" in e_sec.markdown

    e_xxe = gov.gov_ecfr(title=49, section="999.9")
    assert not e_xxe.ok and "XXE" in (e_xxe.error or "")


def test_usaspending_contracts_and_validation(monkeypatch: pytest.MonkeyPatch):
    seen_payloads = []

    def fake_post(url, json=None, **kw):
        seen_payloads.append(json)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "Award ID": "CONT_AWD_1",
                        "Recipient Name": "ACME CLOUD INC",
                        "Awarding Agency": "Department of Defense",
                        "Award Amount": 2500000,
                        "Start Date": "2025-01-01",
                        "End Date": "2026-12-31",
                        "Description": "Cloud compute",
                        "generated_internal_id": "CONT_AWD_1_9700",
                    }
                ]
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.post", fake_post)
    env = gov.gov_usaspending("cloud", recipient="ACME", award_type="contracts", start_date="2025-01-01")
    assert env.ok and env.stage == "usaspending_awards" and env.data["count"] == 1
    assert env.data["items"][0]["url"].endswith("/CONT_AWD_1_9700")
    assert seen_payloads[0]["filters"]["award_type_codes"] == ["A", "B", "C", "D"]

    bad = gov.gov_usaspending("cloud", award_type="bogus")
    assert not bad.ok


def test_nonprofit_990_search_and_ein_lookup(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url, params=None, **kw):
        if "/organizations/530196605.json" in url:
            return httpx.Response(
                200,
                json={
                    "organization": {"ein": 530196605, "name": "American Red Cross", "city": "Washington", "state": "DC", "ntee_code": "P21", "subsection_code": 3},
                    "filings_with_data": [
                        {"tax_prd_yr": 2024, "tax_prd": 202406, "totrevenue": 3800000000, "totfuncexpns": 3500000000, "totassetsend": 4500000000, "pdf_url": "https://projects.propublica.org/nonprofits/download-filing?path=test.pdf"}
                    ],
                },
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200,
            json={
                "total_results": 1,
                "organizations": [{"ein": 530196605, "strein": "53-0196605", "name": "American Red Cross", "city": "Washington", "state": "DC", "ntee_code": "P21", "subseccd": 3}],
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.get", fake_get)
    e_search = gov.org_nonprofit_990("Red Cross", state="DC")
    assert e_search.ok and e_search.stage == "propublica_990_search" and e_search.data["count"] == 1

    e_ein = gov.org_nonprofit_990("53-0196605")
    assert e_ein.ok and e_ein.stage == "propublica_990_org" and e_ein.data["ein"] == "530196605"
    assert e_ein.data["filings"][0]["total_revenue"] == 3800000000


def test_bls_keyless_v1_soc_and_keyed_v2(monkeypatch: pytest.MonkeyPatch):
    calls = []

    def fake_post(url, json=None, **kw):
        calls.append((url, json))
        return httpx.Response(
            200,
            json={
                "status": "REQUEST_SUCCEEDED",
                "message": [],
                "Results": {
                    "series": [
                        {"seriesID": json["seriesid"][0], "data": [{"year": "2025", "period": "A01", "periodName": "Annual", "value": "58640"}]}
                    ]
                },
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.post", fake_post)
    monkeypatch.setattr("rgw.adapters.tier1.gov_public.load_env_key", lambda k: "")
    e_soc = gov.macro_bls(soc="53-3032", oews_metric="annual_median", start_year=2025, end_year=2025)
    assert e_soc.ok and e_soc.stage == "bls_v1"
    assert calls[0][0].endswith("/v1/timeseries/data/")
    assert calls[0][1]["seriesid"] == ["OEUN000000000000053303213"]

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.load_env_key", lambda k: "test-bls-key")
    e_v2 = gov.macro_bls("CPI", start_year=2025, end_year=2026)
    assert e_v2.ok and e_v2.stage == "bls_v2"
    assert calls[1][0].endswith("/v2/timeseries/data/")
    assert calls[1][1]["registrationkey"] == "test-bls-key"
    assert calls[1][1]["seriesid"] == ["CUUR0000SA0"]


def test_treasury_fiscal_presets_html_trap_and_path_guard(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url, params=None, **kw):
        if "avg_interest_rates" in url:
            return httpx.Response(200, text="<html><title>Error</title></html>", headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
        return httpx.Response(
            200,
            json={"data": [{"record_date": "2026-12-04", "tot_pub_debt_out_amt": "38000000000000.00", "debt_held_public_amt": "30000000000000.00", "intragov_hold_amt": "8000000000000.00"}], "meta": {"total-count": 1}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.get", fake_get)
    e_debt = gov.macro_treasury_fiscal("debt", start_date="2026-12-01", limit=2)
    assert e_debt.ok and e_debt.stage == "treasury_debt" and e_debt.data["count"] == 1

    # HTML 200 trap must fail cleanly
    e_trap = gov.macro_treasury_fiscal("rates")
    assert not e_trap.ok and "HTML" in (e_trap.error or "")

    # Path traversal / external URL rejected
    e_bad = gov.macro_treasury_fiscal("../../etc/passwd")
    assert not e_bad.ok
    e_ssrf = gov.macro_treasury_fiscal("https://evil.example/x")
    assert not e_ssrf.ok


def test_gateway_dispatches_gov_source_and_annotates_tier(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    def fake_get(url, params=None, **kw):
        return httpx.Response(
            200,
            json={"data": [{"record_date": "2026-12-04", "account_type": "Treasury General Account (TGA) Closing Balance", "close_today_bal": "750000", "open_today_bal": "740000"}], "meta": {"total-count": 1}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("rgw.adapters.tier1.gov_public.httpx.get", fake_get)
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.call("macro.treasury_fiscal", {"dataset": "tga", "limit": "2"}, no_cache=True)
    assert env.ok and env.source_tier == "primary_filing" and env.data["count"] == 1
