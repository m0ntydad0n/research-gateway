"""Regression tests for the 2026-12-09 review, implementer 1 (lane A structured adapters + recipes).

Each test pins honest output: totals, truncation, missing/preliminary values, outages and
failed sub-sources must be visible in markdown (what agents read), not only in `data`.
Ported from lanes/A/repro and lanes/C/repro (C07-C09); fixtures follow lanes/A/captures/raw.
"""
from __future__ import annotations

import json
import sys
import types

import httpx
import pytest

from rgw.adapters.tier1 import academic, company_finance, gov_public, tech_security
from rgw.core.models import Citation, Envelope
from rgw.core.router import ADAPTER_HANDLERS, Gateway


def _resp(payload, status=200, url="https://example.test/", ctype="application/json"):
    body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    if isinstance(body, str):
        body = body.encode()
    return httpx.Response(status, content=body, headers={"content-type": ctype}, request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def _no_bls_key(monkeypatch):
    monkeypatch.setattr(gov_public, "load_env_key", lambda k: "")


# ---------------------------------------------------------------- A-02 CISA KEV outage
def _kev_down_nvd_up(url, *a, **k):
    if "cisa.gov" in url:
        raise httpx.ConnectError("KEV feed 503")
    return _resp({"totalResults": 1, "vulnerabilities": [{"cve": {
        "id": "CVE-2021-44228", "published": "2021-12-10", "descriptions": [{"lang": "en", "value": "Log4Shell"}]}}]})


def test_a02_kev_outage_reports_unknown_not_false(monkeypatch):
    monkeypatch.setattr(tech_security, "_CISA_KEV_CACHE", None)
    monkeypatch.setattr(tech_security.httpx, "get", _kev_down_nvd_up)
    env = tech_security.security_cve_osv_kev("CVE-2021-44228")
    assert env.ok
    item = env.data["items"][0]
    assert item["in_cisa_kev"] is None
    assert env.data["kev_status"] == "unavailable"
    assert "CISA KEV status unknown" in env.markdown


def test_a02b_kev_only_outage_is_error(monkeypatch):
    monkeypatch.setattr(tech_security, "_CISA_KEV_CACHE", None)
    monkeypatch.setattr(tech_security.httpx, "get", _kev_down_nvd_up)
    env = tech_security.security_cve_osv_kev("fortinet", kev_only=True)
    assert not env.ok
    assert "KEV" in (env.error or "")


# ---------------------------------------------------------------- A-03 / A-04 / A-14 / A-17 BLS
def _bls_payload(series):
    return {"status": "REQUEST_SUCCEEDED", "message": [],
            "Results": {"series": [{"seriesID": sid, "data": pts} for sid, pts in series.items()]}}


def _monthly(years):
    return [{"year": str(y), "period": f"M{m:02d}", "periodName": f"Month{m}", "value": str(100 + m), "footnotes": [{}]}
            for y in sorted(years, reverse=True) for m in range(12, 0, -1)]


def test_a03_bls_limit_truncation_is_labelled(monkeypatch):
    monkeypatch.setattr(gov_public.httpx, "post",
                        lambda url, json=None, **kw: _resp(_bls_payload({"CES0000000001": _monthly([2024, 2025, 2026])})))
    env = gov_public.macro_bls(series_id="CES0000000001", start_year=2024, end_year=2026)  # default limit=24
    assert env.ok
    s = env.data["series"][0]
    assert s["count"] == 24 and s["total_observations"] == 36 and s["truncated_by_limit"] is True
    assert s["covered_years"] == ["2025", "2026"]  # from returned points, not the dropped 2024 rows
    assert "Showing 24 of 36" in env.markdown


def test_a04_bls_footnotes_missing_and_preliminary(monkeypatch):
    pts = [
        {"year": "2026", "period": "M11", "periodName": "November", "value": "159209", "latest": "true",
         "footnotes": [{"code": "P", "text": "preliminary"}]},
        {"year": "2025", "period": "M10", "periodName": "October", "value": "-",
         "footnotes": [{"code": "X", "text": "Data unavailable due to the 2025 lapse in appropriations"}]},
        {"year": "2025", "period": "M09", "periodName": "September", "value": "159000", "footnotes": [{}]},
    ]
    monkeypatch.setattr(gov_public.httpx, "post",
                        lambda url, json=None, **kw: _resp(_bls_payload({"CES0000000001": pts})))
    env = gov_public.macro_bls(series_id="CES0000000001", start_year=2025, end_year=2026)
    obs = {o["period"]: o for o in env.data["series"][0]["observations"]}
    assert obs["M11"]["preliminary"] is True and obs["M11"]["footnotes"][0]["code"] == "P"
    assert obs["M10"]["value"] is None and obs["M10"]["missing"] is True
    assert obs["M09"]["footnotes"] == [] and obs["M09"]["preliminary"] is False
    md = env.markdown
    assert "159209 (P)" in md and "preliminary" in md.lower()
    assert "2025-M10" in md and "lapse in appropriations" in md
    assert ": -" not in md  # '-' is never presented as an observed value


def test_a14_bls_cpi_preset_labelled_nsa(monkeypatch):
    monkeypatch.setattr(gov_public.httpx, "post",
                        lambda url, json=None, **kw: _resp(_bls_payload({"CUUR0000SA0": _monthly([2026])})))
    env = gov_public.macro_bls(series_id="CPI", start_year=2026, end_year=2026)
    assert "Not Seasonally Adjusted" in env.data["series"][0]["label"]
    assert "Not Seasonally Adjusted" in env.markdown


def test_a17_bls_series_over_cap_noted(monkeypatch):
    sent = {}

    def fake_post(url, json=None, **kw):
        sent["ids"] = json["seriesid"]
        return _resp(_bls_payload({sid: _monthly([2026]) for sid in json["seriesid"]}))

    monkeypatch.setattr(gov_public.httpx, "post", fake_post)
    ids = [f"CES00000000{i:02d}" for i in range(27)]
    env = gov_public.macro_bls(series_id=",".join(ids), start_year=2026, end_year=2026)
    assert env.ok and len(sent["ids"]) == 25
    assert env.data["series_dropped"] == ids[25:]
    assert "27 series requested" in env.markdown and ids[26] in env.markdown


def test_a14_fred_preset_has_title_and_adjustment(monkeypatch):
    csv_body = "observation_date,CPIAUCSL\n2026-09-01,336.298\n2026-10-01,337.476\n"
    monkeypatch.setattr(company_finance.httpx, "get",
                        lambda *a, **k: _resp(csv_body, ctype="text/csv"))
    env = company_finance.macro_fred("CPI")
    assert env.ok and "Seasonally Adjusted" in env.markdown and "Index 1982-1984=100" in env.markdown
    assert env.data["title"].startswith("Consumer Price Index")


# ---------------------------------------------------------------- A-05 / A-06 SEC XBRL
class _FakeFacts:
    def income_statement(self):
        return "INCOME STATEMENT\n" + ("    Revenue line ............ $1.0B\n" * 80) + "    Net Income  $132.2B\n    EPS diluted $8.90"

    def balance_sheet(self):
        raise RuntimeError("no balance sheet period")

    def cash_flow_statement(self):  # edgartools 6.5.0 name
        return "CASH FLOW STATEMENT\n    Operating cash flow $111.5B"


def _install_fake_edgar(monkeypatch, facts):
    fake = types.ModuleType("edgar")
    fake.set_identity = lambda *_a, **_k: None

    class Company:
        def __init__(self, ident):
            self.name, self.cik = "Apple Inc.", 320193

        def get_facts(self):
            return facts

    fake.Company = Company
    monkeypatch.setitem(sys.modules, "edgar", fake)


def test_a05_a06_xbrl_full_statements_and_errors_visible(monkeypatch):
    _install_fake_edgar(monkeypatch, _FakeFacts())
    env = company_finance.sec_xbrl_facts("AAPL")
    assert env.ok
    md = env.markdown
    assert "Operating cash flow" in md  # cash_flow_statement, not the non-existent cashflow_statement
    assert "Net Income  $132.2B" in md and "EPS diluted $8.90" in md  # no 2200-char slice
    assert env.data["statement_errors"] == {"balance_sheet": "no balance sheet period"}
    assert "## Balance Sheet (unavailable: no balance sheet period)" in md


def test_a05_xbrl_legacy_cashflow_name_still_supported(monkeypatch):
    class Legacy:
        def income_statement(self):
            return "INC"

        def balance_sheet(self):
            return "BAL"

        def cashflow_statement(self):
            return "LEGACY CASH FLOW"

    _install_fake_edgar(monkeypatch, Legacy())
    env = company_finance.sec_xbrl_facts("AAPL")
    assert "LEGACY CASH FLOW" in env.markdown and env.data["statement_errors"] == {}


# ---------------------------------------------------------------- A-10 SEC EFTS
def test_a10_efts_lower_bound_total(monkeypatch):
    hit = {"_source": {"display_names": ["Acme Corp (CIK 0000000001)"], "form": "10-K", "file_date": "2026-03-01",
                       "adsh": "0000000001-26-000001", "ciks": ["0000000001"]}}
    monkeypatch.setattr(company_finance.httpx, "get", lambda *a, **k: _resp(
        {"hits": {"total": {"value": 10000, "relation": "gte"}, "hits": [hit] * 100}}))
    env = company_finance.sec_full_text_search("going concern", forms="10-K", limit=3)
    assert env.data["total"] == 10000 and env.data["total_relation"] == "gte"
    assert len(env.data["items"]) == 3
    assert "Showing 3 of ≥10,000" in env.markdown


# ---------------------------------------------------------------- A-07 eCFR
def test_a07_ecfr_search_current_only_html_stripped_total_shown(monkeypatch):
    seen = {}

    def fake_get(url, params=None, **kw):
        seen.update(params or {})
        return _resp({"results": [
            {"hierarchy": {"title": "49", "part": "395", "section": "395.13"}, "starts_on": "2024-11-18", "ends_on": None,
             "headings": {"section": "<strong>Drivers</strong> ordered out of <strong>service</strong>."},
             "full_text_excerpt": "(a) Authority to order <strong>drivers</strong> out of service"}],
            "meta": {"current_page": 1, "total_pages": 68, "total_count": 338}})

    monkeypatch.setattr(gov_public.httpx, "get", fake_get)
    env = gov_public.gov_ecfr(query="hours of service drivers", mode="search")
    assert env.ok
    assert seen.get("date") == "current"
    item = env.data["items"][0]
    assert item["heading"] == "Drivers ordered out of service."
    assert env.data["total_count"] == 338
    assert "Showing 1 of 338" in env.markdown and "<strong>" not in env.markdown


# ---------------------------------------------------------------- A-08 / A-09 USAspending
def test_a08_usaspending_loans_use_loan_value(monkeypatch):
    def fake_post(url, json=None, **kw):
        loans = set(json["filters"]["award_type_codes"]) <= {"07", "08"}
        if loans and (json["sort"] == "Award Amount" or "Award Amount" in json["fields"]):
            # captures/raw/usaspending_loans_400.json
            return _resp({"detail": "Sort value 'Award Amount' not found in Loan Award mappings"}, status=400,
                         url="https://api.usaspending.gov/api/v2/search/spending_by_award/")
        # captures/raw/usaspending_loans_ok.json
        return _resp({"results": [{"Award ID": "CDF21TRI0001", "Recipient Name": "SELF-HELP VENTURES FUND",
                                   "Loan Value": 100000000.0, "Subsidy Cost": 0.0,
                                   "generated_internal_id": "ASST_NON_CDF21TRI0001_020"}],
                      "page_metadata": {"page": 1, "hasNext": True}})

    monkeypatch.setattr(gov_public.httpx, "post", fake_post)
    env = gov_public.gov_usaspending(query="small business", award_type="loans", limit=1)
    assert env.ok, env.error
    assert env.data["items"][0]["amount"] == 100000000.0
    assert env.data["amount_field"] == "Loan Value"
    assert "$100,000,000" in env.markdown and "by Loan Value" in env.markdown


def test_a09_usaspending_has_more_and_sort_label(monkeypatch):
    monkeypatch.setattr(gov_public.httpx, "post", lambda url, json=None, **kw: _resp(
        {"results": [{"Award ID": "A", "Recipient Name": "R", "Award Amount": 5.0, "generated_internal_id": "g"}],
         "page_metadata": {"page": 1, "hasNext": True}}))
    env = gov_public.gov_usaspending(recipient="Lockheed Martin", limit=1)
    assert env.data["has_more"] is True
    assert "top 1 by Award Amount (desc)" in env.markdown
    assert "more results upstream" in env.markdown.lower()


# ---------------------------------------------------------------- A-11 NVD keyword ordering
def test_a11_nvd_keyword_fetches_newest_page(monkeypatch):
    monkeypatch.setattr(tech_security, "_CISA_KEV_CACHE", (1e18, {}))
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(dict(params or {}))
        start = int((params or {}).get("startIndex", 0))
        if start == 0:
            vulns = [("CVE-1999-0428", "1999-03-22"), ("CVE-2000-0535", "2000-06-12")]
        else:  # live NVD at startIndex=total-limit returns the newest, ascending by publish date
            vulns = [("CVE-2026-144689", "2026-12-08"), ("CVE-2026-143948", "2026-12-09")]
        return _resp({"totalResults": 720, "startIndex": start, "vulnerabilities": [
            {"cve": {"id": cid, "published": f"{pub}T00:00:00", "descriptions": [{"lang": "en", "value": "x"}]}}
            for cid, pub in vulns]})

    monkeypatch.setattr(tech_security.httpx, "get", fake_get)
    env = tech_security.security_cve_osv_kev("openssl", limit=2)
    assert env.ok
    assert len(calls) == 2 and calls[1]["startIndex"] == 718
    assert [i["id"] for i in env.data["items"]] == ["CVE-2026-143948", "CVE-2026-144689"]
    assert env.data["total_results"] == 720
    assert "2 of 720" in env.markdown and "newest" in env.markdown.lower()


def test_a11_nvd_single_page_needs_no_second_request(monkeypatch):
    monkeypatch.setattr(tech_security, "_CISA_KEV_CACHE", (1e18, {}))
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(params)
        return _resp({"totalResults": 1, "vulnerabilities": [
            {"cve": {"id": "CVE-2026-1", "published": "2026-01-01", "descriptions": []}}]})

    monkeypatch.setattr(tech_security.httpx, "get", fake_get)
    env = tech_security.security_cve_osv_kev("rareword", limit=5)
    assert env.ok and len(calls) == 1 and "1 of 1" in env.markdown


# ---------------------------------------------------------------- A-12 OpenAlex
def test_a12_openalex_relevance_and_total(monkeypatch):
    seen = {}

    def fake_get(url, params=None, **k):
        seen.update(params or {})
        return _resp({"meta": {"count": 15063}, "results": [
            {"title": "Efficient CRISPR/Cas9 genome editing with low off-target effects in zebrafish", "publication_year": 2013,
             "cited_by_count": 600, "doi": "https://doi.org/10.1242/dev.099085", "authorships": []}]})

    monkeypatch.setattr(academic.httpx, "get", fake_get)
    env = academic.research_openalex("zebrafish CRISPR off-target mutations", limit=1)
    assert "sort" not in seen
    assert env.data["total"] == 15063
    assert "Showing 1 of 15063" in env.markdown and "relevance" in env.markdown.lower()


# ---------------------------------------------------------------- A-15 upstream totals
def test_a15_federal_register_total_in_markdown(monkeypatch):
    monkeypatch.setattr(gov_public.httpx, "get", lambda url, **kw: _resp({"count": 10000, "results": [
        {"document_number": "2026-13190", "title": "Hours of Service", "type": "Notice", "publication_date": "2026-06-30",
         "html_url": "https://www.federalregister.gov/d/2026-13190", "agencies": []}]}))
    env = gov_public.gov_federal_register(query="hours of service", limit=1)
    assert env.ok and "Showing 1 of ≥10,000" in env.markdown


def test_a15_osv_total_in_markdown(monkeypatch):
    monkeypatch.setattr(tech_security, "_CISA_KEV_CACHE", (1e18, {}))
    vulns = [{"id": f"GHSA-{i}", "summary": "s"} for i in range(7)]
    monkeypatch.setattr(tech_security.httpx, "post", lambda *a, **k: _resp({"vulns": vulns, "next_page_token": "t"}))
    env = tech_security.security_cve_osv_kev("requests", ecosystem="PyPI", limit=3)
    assert env.data["total_returned"] == 7 and env.data["has_more"] is True
    assert "3 of 7" in env.markdown and "more pages" in env.markdown


def test_a15_pubmed_crossref_arxiv_totals_in_markdown(monkeypatch):
    atom = ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"><opensearch:totalResults>4321</opensearch:totalResults>'
            '<entry><id>http://arxiv.org/abs/1</id><title>T</title><summary>S</summary><published>2026-01-01</published></entry></feed>')

    def fake_get(url, params=None, **k):
        if "esearch" in url:
            return _resp({"esearchresult": {"count": "987", "idlist": ["1"]}})
        if "esummary" in url:
            return _resp({"result": {"1": {"title": "P", "pubdate": "2026", "source": "J"}}})
        if "crossref" in url:
            return _resp({"message": {"total-results": 55555, "items": [{"title": ["C"], "DOI": "10.1/x"}]}})
        return _resp(atom, ctype="application/atom+xml")

    monkeypatch.setattr(academic.httpx, "get", fake_get)
    assert "Showing 1 of 987" in academic.research_pubmed("metformin", limit=1).markdown
    assert "Showing 1 of 55555" in academic.research_crossref("attention", limit=1).markdown
    env = academic.research_arxiv("attention", limit=1)
    assert env.data["total"] == 4321 and "Showing 1 of 4321" in env.markdown


# ---------------------------------------------------------------- A-16 MTS
def test_a16_mts_shows_receipts_outlays_deficit(monkeypatch):
    row = {"record_date": "2026-10-31", "classification_desc": "August",
           "current_month_gross_rcpt_amt": "360032735841.42", "current_month_gross_outly_amt": "526811547895.67",
           "current_month_dfct_sur_amt": "166778812054.25", "table_nbr": "1", "src_line_nbr": "12"}
    monkeypatch.setattr(gov_public.httpx, "get", lambda url, **kw: _resp(
        {"data": [row], "meta": {"total-count": 1, "total-pages": 1}}, url=url))
    env = gov_public.macro_treasury_fiscal(dataset="deficit", limit=1)
    assert env.ok
    md = env.markdown
    assert "August" in md and "Receipts $360032735841.42" in md and "Outlays $526811547895.67" in md
    assert "$166778812054.25" in md and "deficit" in md.lower()


# ---------------------------------------------------------------- A-13 / C-05 / C-06 recipes
def _ok(source, md, items=None):
    return Envelope(ok=True, source=source, markdown=md, data={"count": len(items or []), "items": items or []},
                    citations=[Citation(url=f"https://{source}.example/1")]).finalize()


def _fail(source):
    return Envelope(ok=False, source=source, error=f"{source} HTTP 503").finalize()


def test_a13_academic_scan_shows_failed_sources(monkeypatch, tmp_path):
    monkeypatch.setitem(ADAPTER_HANDLERS, "research.openalex", lambda query, limit=5: _ok("research.openalex", "# OpenAlex\n- a"))
    for s in ("research.arxiv", "research.pubmed", "research.crossref"):
        monkeypatch.setitem(ADAPTER_HANDLERS, s, (lambda src: lambda query, limit=5: _fail(src))(s))
    env = Gateway(state_dir=tmp_path, daemon_url="").recipe("academic_scan", {"query": "x"}, no_cache=True)
    assert env.ok
    for name in ("arxiv", "pubmed", "crossref"):
        assert f"## {name} (unavailable: research.{name} HTTP 503)" in env.markdown
        assert env.data["steps"][name]["error"] == f"research.{name} HTTP 503"
    assert env.data["steps"]["openalex"]["error"] is None


def test_c05_topic_sweep_shows_failed_sources(monkeypatch, tmp_path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    monkeypatch.setattr(gw, "search", lambda query, **kw: _ok("search.searxng", "# Search"))
    monkeypatch.setattr(gw, "call", lambda source_id, params=None, **kw: _fail(source_id))
    env = gw.recipe("topic_sweep", {"topic": "t", "read_top": 0})
    for name, src in (("hn", "hn.search"), ("reddit", "social.reddit_public"), ("news", "news.gdelt")):
        assert f"## {name} (unavailable: {src} HTTP 503)" in env.markdown
        assert env.data["steps"][name]["error"] == f"{src} HTTP 503"


def test_c06_topic_sweep_deep_read_truncation_marked(monkeypatch, tmp_path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    long_body = "".join(f"sentence {i}. " for i in range(2000))
    monkeypatch.setattr(gw, "search", lambda query, **kw: _ok("search.searxng", "# Search", items=[{"url": "https://a.example/"}]))
    monkeypatch.setattr(gw, "call", lambda source_id, params=None, **kw: _ok(source_id, f"# {source_id}"))
    monkeypatch.setattr(gw, "read", lambda url, **kw: Envelope(
        ok=True, source="web.read", markdown=long_body[:8000], raw_artifact_path="/tmp/art/a.md").finalize())
    env = gw.recipe("topic_sweep", {"topic": "t", "read_top": 1})
    section = env.markdown.split("## Deep Read (read_1)", 1)[1]
    assert "[... truncated at 4000 of 8000 chars; full text: /tmp/art/a.md]" in section


def test_c06_deep_read_without_artifact_points_to_rgw_read(monkeypatch, tmp_path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    monkeypatch.setattr(gw, "search", lambda query, **kw: _ok("search.searxng", "# Search", items=[{"url": "https://a.example/"}]))
    monkeypatch.setattr(gw, "call", lambda source_id, params=None, **kw: _ok(source_id, f"# {source_id}"))
    monkeypatch.setattr(gw, "read", lambda url, **kw: Envelope(ok=True, source="web.read", markdown="x" * 5000).finalize())
    env = gw.recipe("topic_sweep", {"topic": "t", "read_top": 1})
    assert "full text: rgw read https://a.example/" in env.markdown
