"""Regression and acceptance tests for depth-pass coverage repairs and extensions."""
from __future__ import annotations

import pathlib

import httpx
import pytest

from rgw.adapters.tier1 import academic as acad
from rgw.adapters.tier1 import company_finance as cf
from rgw.adapters.tier1 import gov_public as gov
from rgw.core.router import Gateway


# ---------------------------------------------------------------------------
# Slice 1: Demonstrated misleading outputs
# ---------------------------------------------------------------------------

def test_smartrecruiters_distinguishes_upstream_total_fetched_and_partial_filter(monkeypatch):
    """Frozen SmartRecruiters shape: 100 fetched of totalFound=5121 must never claim '100 open'."""
    page0 = {
        "offset": 0,
        "limit": 100,
        "totalFound": 5121,
        "content": [
            {
                "id": f"744000165600{i:03d}",
                "name": f"Manufacturing Engineer {i}",
                "location": {"city": "Stuttgart", "region": "BW", "country": "de", "remote": False},
                "department": {"label": "Engineering"},
                "releasedDate": "2026-12-01T00:00:00Z",
            }
            for i in range(100)
        ],
    }
    page100 = {
        "offset": 100,
        "limit": 100,
        "totalFound": 5121,
        "content": [
            {
                "id": "744000165678939",
                "name": "San Diego Fleet Manager",
                "location": {"city": "San Diego", "region": "CA", "country": "us", "remote": False},
                "department": {"label": "Logistics"},
                "releasedDate": "2026-12-02T00:00:00Z",
            }
        ],
    }
    seen_params = []

    def fake_get(url, params=None, **kw):
        seen_params.append(dict(params or {}))
        off = int((params or {}).get("offset", 0))
        payload = page100 if off >= 100 else page0
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(cf.httpx, "get", fake_get)

    env0 = cf.jobs_ats_board("smartrecruiters", "BoschGroup", query="San Diego", limit=10)
    assert env0.ok
    assert env0.data["total_open"] == 5121
    assert env0.data["upstream_total"] == 5121
    assert env0.data["fetched_count"] == 100
    assert env0.data["matched"] == 0
    assert env0.data["is_partial"] is True
    assert env0.data["has_more"] is True
    assert env0.data["next_offset"] == 100
    assert env0.data["filter_scope"] == "fetched_page_only"
    assert "100 open" not in env0.markdown
    assert "5121" in env0.markdown
    assert "partial" in env0.markdown.lower()
    assert "fetched page" in env0.markdown.lower()

    env1 = cf.jobs_ats_board("smartrecruiters", "BoschGroup", query="San Diego", limit=10, offset=100)
    assert env1.ok
    assert env1.data["offset"] == 100
    assert env1.data["matched"] == 1
    assert env1.data["items"][0]["title"] == "San Diego Fleet Manager"
    assert seen_params[1]["offset"] == 100

    # Negative offset must fail cleanly without network
    calls_before = len(seen_params)
    bad = cf.jobs_ats_board("smartrecruiters", "BoschGroup", offset=-5)
    assert not bad.ok
    assert len(seen_params) == calls_before


def test_treasury_tga_current_and_legacy_schemas_and_partial_coverage(monkeypatch):
    """TGA must interpret Cash Balance Details rows without 'Close $nullM' and preserve legacy dual-column schema."""
    tga_2025_partial = {
        "data": [
            {
                "record_date": "2025-01-02",
                "account_type": "Treasury General Account (TGA) Opening Balance",
                "close_today_bal": "null",
                "open_today_bal": "721892",
                "open_month_bal": "721892",
                "open_fiscal_year_bal": "885725",
                "sub_table_name": "Cash Balance Details",
            },
            {
                "record_date": "2025-01-02",
                "account_type": "Total TGA Deposits (Table II)",
                "close_today_bal": "null",
                "open_today_bal": "287029",
                "sub_table_name": "Cash Balance Details",
            },
            {
                "record_date": "2025-01-02",
                "account_type": "Treasury General Account (TGA) Closing Balance",
                "close_today_bal": "null",
                "open_today_bal": "677045",
                "sub_table_name": "Cash Balance Details",
            },
        ],
        "meta": {
            "count": 3,
            "total-count": 4,
            "total-pages": 2,
            "dataFormats": {"close_today_bal": "$1,000,000", "open_today_bal": "$1,000,000"},
        },
    }
    tga_2020_legacy = {
        "data": [
            {
                "record_date": "2020-01-02",
                "account_type": "Federal Reserve Account",
                "close_today_bal": "382335",
                "open_today_bal": "403853",
                "sub_table_name": "Type of account",
            }
        ],
        "meta": {
            "count": 1,
            "total-count": 1,
            "total-pages": 1,
            "dataFormats": {"close_today_bal": "$1,000,000", "open_today_bal": "$1,000,000"},
        },
    }

    def fake_get(url, params=None, **kw):
        flt = (params or {}).get("filter", "")
        payload = tga_2020_legacy if "2020-01-02" in flt else tga_2025_partial
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(gov.httpx, "get", fake_get)

    env_2025 = gov.macro_treasury_fiscal("tga", start_date="2025-01-02", end_date="2025-01-02", limit=3)
    assert env_2025.ok
    assert "Close $nullM" not in env_2025.markdown
    assert "Open $677045M" not in env_2025.markdown
    assert "Open $287029M" not in env_2025.markdown
    assert "677045" in env_2025.markdown
    assert "million" in env_2025.markdown.lower()
    assert env_2025.data["is_partial"] is True
    assert env_2025.data["total_pages"] == 2
    assert "partial" in env_2025.markdown.lower()
    assert env_2025.data["units"] == "$1,000,000"

    env_2020 = gov.macro_treasury_fiscal("tga", start_date="2020-01-02", end_date="2020-01-02", limit=10)
    assert env_2020.ok
    assert env_2020.data["is_partial"] is False
    assert "382335" in env_2020.markdown and "403853" in env_2020.markdown
    assert "Close" in env_2020.markdown and "Open" in env_2020.markdown


def test_ecfr_accepts_hyphenated_and_alphanumeric_sections_but_rejects_traversal(monkeypatch):
    """Real CFR sections like 17 CFR 240.10b-5 and 230.144A must succeed with exact N verification."""
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append((url, params))
        sec = (params or {}).get("section", "")
        xml = f'<DIV8 N="{sec}" TYPE="SECTION"><HEAD>§ {sec} Employment of manipulative and deceptive devices.</HEAD><P>It shall be unlawful for any person...</P></DIV8>'
        return httpx.Response(200, text=xml, request=httpx.Request("GET", url))

    monkeypatch.setattr(gov.httpx, "get", fake_get)

    for sec in ("240.10b-5", "240.13d-101", "230.144A", "395.3"):
        env = gov.gov_ecfr(title=17, section=sec, date="2025-01-02")
        assert env.ok, f"{sec} failed: {env.error}"
        assert sec in env.markdown
        assert f"/on/2025-01-02/title-17/section-{sec}" in env.citations[0].url

    before = len(calls)
    for bad_sec in ("../../etc/passwd", "240..10b-5", "240.10b-5/extra", "240.10b-5?x=1", "240.10b-", "abc"):
        bad = gov.gov_ecfr(title=17, section=bad_sec, date="2025-01-02")
        assert not bad.ok, f"{bad_sec} should have failed"
    assert len(calls) == before


def test_bls_discloses_missing_years_and_upstream_messages_in_markdown(monkeypatch):
    payload = {
        "status": "REQUEST_SUCCEEDED",
        "message": [
            "No Data Available for Series OEUN000000000000053303204 Year: 2024",
            "No Data Available for Series OEUN000000000000053303204 Year: 2026",
        ],
        "Results": {
            "series": [
                {
                    "seriesID": "OEUN000000000000053303204",
                    "data": [{"year": "2025", "period": "A01", "periodName": "Annual", "value": "58640"}],
                }
            ]
        },
    }
    monkeypatch.setattr(gov.httpx, "post", lambda url, **kw: httpx.Response(200, json=payload, request=httpx.Request("POST", url)))
    monkeypatch.setattr(gov, "load_env_key", lambda k: "")

    env = gov.macro_bls(soc="53-3032", start_year=2024, end_year=2026)
    assert env.ok
    assert env.data["series"][0]["missing_years"] == ["2024", "2026"]
    assert "2024" in env.markdown and "2026" in env.markdown
    assert "No Data Available" in env.markdown
    assert "missing" in env.markdown.lower()


def test_fred_discloses_missing_observations_and_rejects_html(monkeypatch):
    csv_body = "observation_date,UNRATE\n2025-09-01,4.1\n2025-10-01,\n2025-11-01,4.2\n2025-12-01,.\n"

    def fake_get(url, params=None, **kw):
        if (params or {}).get("id") == "BADHTML":
            return httpx.Response(200, text="<!doctype html><html><body>Error</body></html>", headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
        return httpx.Response(200, text=csv_body, headers={"content-type": "text/csv"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(cf.httpx, "get", fake_get)

    env = cf.macro_fred("UNRATE", start_date="2025-09-01", end_date="2025-12-31", limit=24)
    assert env.ok
    assert env.data["total_observations"] == 2
    assert env.data["missing_count"] == 2
    assert env.data["missing_dates"] == ["2025-10-01", "2025-12-01"]
    assert "2025-10-01" in env.markdown
    assert "missing" in env.markdown.lower()

    bad = cf.macro_fred("BADHTML")
    assert not bad.ok


# ---------------------------------------------------------------------------
# Slice 2: BLS QCEW, deepened GLEIF, academic full-text & Crossref metadata
# ---------------------------------------------------------------------------

_SAMPLE_QCEW_CSV = """area_fips,own_code,industry_code,agglvl_code,size_code,year,qtr,disclosure_code,qtrly_estabs,month1_emplvl,month2_emplvl,month3_emplvl,total_qtrly_wages,taxable_qtrly_wages,qtrly_contributions,avg_wkly_wage,lq_disclosure_code,lq_qtrly_estabs,lq_month1_emplvl,lq_month2_emplvl,lq_month3_emplvl,lq_total_qtrly_wages,lq_taxable_qtrly_wages,lq_qtrly_contributions,lq_avg_wkly_wage,oty_disclosure_code,oty_qtrly_estabs_chg,oty_qtrly_estabs_pct_chg,oty_month1_emplvl_chg,oty_month1_emplvl_pct_chg,oty_month2_emplvl_chg,oty_month2_emplvl_pct_chg,oty_month3_emplvl_chg,oty_month3_emplvl_pct_chg,oty_total_qtrly_wages_chg,oty_total_qtrly_wages_pct_chg,oty_taxable_qtrly_wages_chg,oty_taxable_qtrly_wages_pct_chg,oty_qtrly_contributions_chg,oty_qtrly_contributions_pct_chg,oty_avg_wkly_wage_chg,oty_avg_wkly_wage_pct_chg
06073,0,10,70,0,2025,1,,115000,1500000,1510000,1520000,30000000000,10000000000,500000000,1500,,1.00,1.00,1.00,1.00,1.00,1.00,1.00,1.00,,100,0.1,1000,0.1,1000,0.1,1000,0.1,100000,0.1,100000,0.1,1000,0.1,20,1.3
06073,5,484,75,0,2025,1,,980,5472,5549,5536,88482926,38181535,1299386,1233,,0.52,0.38,0.38,0.38,0.34,0.38,0.42,0.89,,56,6.1,-406,-6.9,-201,-3.5,-193,-3.4,-1585529,-1.8,-1597796,-4.0,34601,2.7,35,2.9
06073,2,1029,73,0,2025,1,-,0,0,0,0,0,0,0,0,N,0.00,0,0,0,0,0,0,0,N,-1,-100.0,0,0,0,0,0,0,0,0,0,0,0,0,0,0
"""


def test_bls_qcew_exact_tuple_suppression_empty_and_guards(monkeypatch):
    seen_urls = []

    def fake_get(url, **kw):
        seen_urls.append(url)
        if "99999.csv" in url:
            return httpx.Response(200, text="<html><body>Not found</body></html>", headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
        return httpx.Response(200, text=_SAMPLE_QCEW_CSV, headers={"content-type": "text/csv"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(gov.httpx, "get", fake_get)

    # 1. Exact San Diego / private / trucking / 2025 Q1 tuple
    env = gov.macro_bls(dataset="qcew", area_fips="06073", industry_code="484", own_code="5", year=2025, quarter="1")
    assert env.ok and env.stage == "bls_qcew"
    assert env.data["count"] == 1
    row = env.data["rows"][0]
    assert row["qtrly_estabs"] == 980
    assert row["month3_emplvl"] == 5536
    assert row["avg_wkly_wage"] == 1233
    assert row["oty_month3_emplvl_pct_chg"] == -3.4
    assert row["suppressed"] is False
    assert row["ownership_label"] == "Private"
    assert "industry" in env.data["basis"].lower() and "occupation" in env.data["basis"].lower()
    assert "1233" in (env.markdown or "") and "Private" in (env.markdown or "")

    # 2. Suppressed row must NOT become observed zero and must NOT be dropped
    env_sup = gov.macro_bls(dataset="qcew", area_fips="06073", industry_code="1029", own_code="2", year=2025, quarter="1")
    assert env_sup.ok and env_sup.data["count"] == 1
    srow = env_sup.data["rows"][0]
    assert srow["suppressed"] is True
    assert srow["disclosure_code"] == "-"
    assert srow["avg_wkly_wage"] is None
    assert srow["month3_emplvl"] is None
    assert "suppressed" in (env_sup.markdown or "").lower()

    # 3. Missing tuple must report covered_empty and never substitute total row
    env_empty = gov.macro_bls(dataset="qcew", area_fips="06073", industry_code="999999", own_code="5", year=2025, quarter="1")
    assert env_empty.ok
    assert env_empty.data["count"] == 0
    assert env_empty.data["coverage"] == "covered_empty"
    assert env_empty.data["rows"] == []

    # 4. HTML 200 trap rejected
    env_html = gov.macro_bls(dataset="qcew", area_fips="99999", year=2025, quarter="1")
    assert not env_html.ok

    # 5. Invalid inputs fail closed without network
    before = len(seen_urls)
    for bad_kw in [
        {"area_fips": "../etc", "year": 2025, "quarter": "1"},
        {"area_fips": "06073", "industry_code": "bad!", "year": 2025, "quarter": "1"},
        {"area_fips": "06073", "own_code": "99", "year": 2025, "quarter": "1"},
        {"area_fips": "06073", "year": 1900, "quarter": "1"},
        {"area_fips": "06073", "year": 2025, "quarter": "9"},
        {"year": 2025, "quarter": "1"},
    ]:
        res = gov.macro_bls(dataset="qcew", **bad_kw)
        assert not res.ok, f"Expected failure for {bad_kw}"
    assert len(seen_urls) == before


def test_gleif_typed_addresses_registry_and_level2_relationships(monkeypatch, tmp_path):
    apple_search = {
        "meta": {"pagination": {"currentPage": 1, "perPage": 1, "total": 24, "lastPage": 24}},
        "data": [
            {
                "type": "lei-records",
                "id": "HWUPKR0MPOU8FGXBT394",
                "attributes": {
                    "lei": "HWUPKR0MPOU8FGXBT394",
                    "entity": {
                        "legalName": {"name": "Apple Inc."},
                        "otherNames": [{"name": "Apple Computer, Inc.", "type": "PREVIOUS_LEGAL_NAME"}],
                        "legalAddress": {"city": "Glendale", "region": "US-CA", "country": "US", "postalCode": "91203", "addressLines": ["330 N. Brand Blvd"]},
                        "headquartersAddress": {"city": "Cupertino", "region": "US-CA", "country": "US", "postalCode": "95014", "addressLines": ["One Apple Park Way"]},
                        "registeredAt": {"id": "RA000598"},
                        "registeredAs": "806592",
                        "jurisdiction": "US-CA",
                        "legalForm": {"id": "H1UM"},
                        "status": "ACTIVE",
                    },
                    "registration": {"status": "ISSUED"},
                    "ocid": "us_ca/C0806592",
                },
            }
        ],
    }
    msft_record = {
        "data": {
            "type": "lei-records",
            "id": "INR2EJN1ERAN0W5ZP974",
            "attributes": {
                "lei": "INR2EJN1ERAN0W5ZP974",
                "entity": {
                    "legalName": {"name": "MICROSOFT CORPORATION"},
                    "legalAddress": {"city": "TUMWATER", "region": "US-WA", "country": "US"},
                    "headquartersAddress": {"city": "REDMOND", "region": "US-WA", "country": "US"},
                    "registeredAt": {"id": "RA000641"},
                    "registeredAs": "600 413 485",
                    "jurisdiction": "US-WA",
                    "status": "ACTIVE",
                },
                "registration": {"status": "ISSUED"},
                "ocid": "us_wa/600413485",
            },
        }
    }
    msft_exception = {
        "data": {
            "type": "reporting-exceptions",
            "attributes": {"lei": "INR2EJN1ERAN0W5ZP974", "category": "DIRECT_ACCOUNTING_CONSOLIDATION_PARENT", "reason": "NON_CONSOLIDATING"},
        }
    }
    msft_children = {
        "meta": {"pagination": {"currentPage": 1, "perPage": 1, "total": 24, "lastPage": 24}},
        "data": [
            {
                "type": "relationship-records",
                "attributes": {
                    "relationship": {
                        "startNode": {"id": "GGCMDC0OOHBLHHFALS29", "type": "LEI"},
                        "endNode": {"id": "INR2EJN1ERAN0W5ZP974", "type": "LEI"},
                        "type": "IS_DIRECTLY_CONSOLIDATED_BY",
                        "status": "ACTIVE",
                        "periods": [{"startDate": "2016-01-01T00:00:00Z", "endDate": "2016-12-31T00:00:00Z", "type": "ACCOUNTING_PERIOD"}],
                    },
                    "registration": {"status": "LAPSED", "corroborationLevel": "FULLY_CORROBORATED"},
                },
            }
        ],
    }

    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(url)
        if url.endswith("/lei-records"):
            return httpx.Response(200, json=apple_search, request=httpx.Request("GET", url))
        if url.endswith("/lei-records/INR2EJN1ERAN0W5ZP974"):
            return httpx.Response(200, json=msft_record, request=httpx.Request("GET", url))
        if url.endswith("/direct-parent-relationship") or url.endswith("/ultimate-parent-relationship"):
            return httpx.Response(404, json={"errors": [{"status": "404"}]}, request=httpx.Request("GET", url))
        if url.endswith("/direct-parent-reporting-exception") or url.endswith("/ultimate-parent-reporting-exception"):
            return httpx.Response(200, json=msft_exception, request=httpx.Request("GET", url))
        if url.endswith("/direct-child-relationships"):
            return httpx.Response(200, json=msft_children, request=httpx.Request("GET", url))
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(cf.httpx, "get", fake_get)

    # Search mode distinguishes HQ (Cupertino) from legal address (Glendale)
    e_search = cf.kyb_gleif_lei("Apple Inc.", limit=1)
    assert e_search.ok
    it = e_search.data["items"][0]
    assert it["headquarters_address"]["city"] == "Cupertino"
    assert it["legal_address"]["city"] == "Glendale"
    assert it["registration_authority_id"] == "RA000598"
    assert it["registration_number"] == "806592"
    assert it["jurisdiction"] == "US-CA"
    assert e_search.data["has_more"] is True
    assert "Cupertino" in (e_search.markdown or "") and "Glendale" in (e_search.markdown or "")

    # Exact-LEI detail + Level 2 relationships
    e_rel = cf.kyb_gleif_lei(lei="INR2EJN1ERAN0W5ZP974", include_relationships=True, limit=1)
    assert e_rel.ok and e_rel.stage == "gleif_v1_detail"
    rels = e_rel.data["relationships"]
    assert rels["direct_parent"]["kind"] == "reporting_exception"
    assert rels["direct_parent"]["reason"] == "NON_CONSOLIDATING"
    assert rels["direct_children"]["total"] == 24
    assert rels["direct_children"]["has_more"] is True
    ch = rels["direct_children"]["items"][0]
    assert ch["child_lei"] == "GGCMDC0OOHBLHHFALS29"
    assert ch["relationship_status"] == "ACTIVE"
    assert ch["registration_status"] == "LAPSED"
    assert "beneficial ownership" in (e_rel.markdown or "").lower()

    # Invalid LEI rejected without network
    before = len(calls)
    bad = cf.kyb_gleif_lei(lei="NOT-A-VALID-LEI")
    assert not bad.ok
    assert len(calls) == before

    # Dossier recipe explicitly flags unverified cross-provider join
    from rgw.recipes.workflows import recipe_company_dossier
    from rgw.core.models import Envelope
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    monkeypatch.setattr(gw, "call", lambda sid, p, **kw: Envelope(ok=True, source=sid, data={}, markdown=f"## {sid}\nok").finalize())
    dossier = recipe_company_dossier(gw, company="Apple Inc.", ticker="AAPL")
    assert dossier.ok
    assert dossier.data["identity_join_verified"] is False
    assert "not automatically joined" in (dossier.markdown or "").lower()


def test_crossref_preserves_type_license_and_content_links(monkeypatch):
    payload = {
        "message": {
            "items": [
                {
                    "title": ["Is Attention All You Need?"],
                    "DOI": "10.1007/978-3-031-84300-6_13",
                    "type": "book-chapter",
                    "is-referenced-by-count": 2,
                    "issued": {"date-parts": [[2025, 1, 1]]},
                    "license": [{"URL": "https://www.springernature.com/gp/researchers/text-and-data-mining", "content-version": "vor"}],
                    "link": [{"URL": "https://link.springer.com/content/pdf/10.1007/978-3-031-84300-6_13", "content-type": "application/pdf"}],
                }
            ]
        }
    }
    monkeypatch.setattr(acad.httpx, "get", lambda url, **kw: httpx.Response(200, json=payload, request=httpx.Request("GET", url)))
    env = acad.research_crossref("Attention Is All You Need", limit=1)
    assert env.ok
    it = env.data["items"][0]
    assert it["type"] == "book-chapter"
    assert it["license_urls"] == ["https://www.springernature.com/gp/researchers/text-and-data-mining"]
    assert it["content_links"][0]["url"] == "https://link.springer.com/content/pdf/10.1007/978-3-031-84300-6_13"
    assert "book-chapter" in (env.markdown or "")


def test_pubmed_exact_article_open_noncommercial_restricted_closed_and_guards(monkeypatch):
    pubmed_ccby_xml = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>17299597</PMID><Article>
    <Journal><Title>PLoS ONE</Title></Journal>
    <ArticleTitle>Quantifying Organismal Complexity</ArticleTitle>
    <Abstract><AbstractText>Short abstract text.</AbstractText></Abstract>
    <PublicationTypeList><PublicationType>Journal Article</PublicationType></PublicationTypeList>
  </Article></MedlineCitation>
  <PubmedData>
    <ArticleIdList>
      <ArticleId IdType="pubmed">17299597</ArticleId>
      <ArticleId IdType="pmc">PMC1790863</ArticleId>
      <ArticleId IdType="doi">10.1371/journal.pone.0000217</ArticleId>
    </ArticleIdList>
    <ReferenceList><Reference><ArticleIdList>
      <ArticleId IdType="pubmed">16724031</ArticleId>
      <ArticleId IdType="pmc">PMC1461348</ArticleId>
    </ArticleIdList></Reference></ReferenceList>
  </PubmedData>
</PubmedArticle></PubmedArticleSet>"""

    pubmed_closed_xml = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>33567185</PMID><Article>
    <Journal><Title>NEJM</Title></Journal>
    <ArticleTitle>Once-Weekly Semaglutide in Adults</ArticleTitle>
    <Abstract><AbstractText>Randomized trial abstract only.</AbstractText></Abstract>
    <PublicationTypeList><PublicationType>Randomized Controlled Trial</PublicationType></PublicationTypeList>
  </Article></MedlineCitation>
  <PubmedData><ArticleIdList>
    <ArticleId IdType="pubmed">33567185</ArticleId>
    <ArticleId IdType="doi">10.1056/NEJMoa2032183</ArticleId>
  </ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""

    pmc_ccby_xml = """<?xml version="1.0"?>
<pmc-articleset><article article-type="research-article" xmlns:xlink="http://www.w3.org/1999/xlink">
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC1790863</article-id>
    <article-id pub-id-type="pmid">17299597</article-id>
    <title-group><article-title>Quantifying Organismal Complexity</article-title></title-group>
    <permissions><license xlink:href="https://creativecommons.org/licenses/by/4.0/"><license-p>Open access under CC BY 4.0.</license-p></license></permissions>
  </article-meta></front>
  <body>
    <sec><title>Introduction</title><p>Intro paragraph.</p></sec>
    <sec><title>Materials and Methods</title><p>We measured fitness decline across viral lineages using maximum likelihood.</p></sec>
  </body>
</article></pmc-articleset>"""

    pmc_nc_xml = """<?xml version="1.0"?>
<pmc-articleset><article article-type="research-article" xmlns:xlink="http://www.w3.org/1999/xlink">
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC13634900</article-id>
    <title-group><article-title>Targeted Inhibition Study</article-title></title-group>
    <permissions><license xlink:href="https://creativecommons.org/licenses/by-nc-nd/4.0/"><license-p>This is an open access article under CC BY-NC-ND 4.0.</license-p></license></permissions>
  </article-meta></front>
  <body><sec><title>Materials and methods</title><p>Cell culture protocol details here.</p></sec></body>
</article></pmc-articleset>"""

    pmc_restricted_xml = """<?xml version="1.0"?>
<pmc-articleset><article article-type="research-article">
  <!-- The publisher of this article does not allow downloading of the full text in XML form. -->
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC9999999</article-id>
    <title-group><article-title>Restricted Publisher Article</article-title></title-group>
  </article-meta></front>
</article></pmc-articleset>"""

    calls = []

    def fake_get(url, params=None, **kw):
        calls.append((url, dict(params or {})))
        db = (params or {}).get("db")
        ident = str((params or {}).get("id") or "")
        if db == "pubmed" and ident == "17299597":
            return httpx.Response(200, text=pubmed_ccby_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        if db == "pubmed" and ident == "33567185":
            return httpx.Response(200, text=pubmed_closed_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        if db == "pmc" and ident == "PMC1790863":
            return httpx.Response(200, text=pmc_ccby_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        if db == "pmc" and ident == "PMC13634900":
            return httpx.Response(200, text=pmc_nc_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        if db == "pmc" and ident == "PMC9999999":
            return httpx.Response(200, text=pmc_restricted_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        if db == "pmc" and ident == "PMC8888888":
            return httpx.Response(200, text="<html><body>[Error] : No result can be found.</body></html>", headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(acad.httpx, "get", fake_get)

    # 1. Older CC-BY via PMID: must resolve OWN PMCID (not ReferenceList!) and extract Methods + license
    e_open = acad.research_pubmed(pmid="17299597")
    assert e_open.ok and e_open.stage == "ncbi_pmc_fulltext"
    assert e_open.data["pmid"] == "17299597"
    assert e_open.data["pmcid"] == "PMC1790863"
    assert e_open.data["full_text_status"] == "full_text_retrieved"
    assert e_open.data["body_retrieved"] is True
    assert "maximum likelihood" in (e_open.markdown or "").lower()
    assert "creativecommons.org/licenses/by/4.0" in (e_open.data["license_url"] or "")
    assert e_open.data["license_restriction"] == "cc_by_verify_before_redistribution"

    # 2. Noncommercial CC-BY-NC-ND via PMCID
    e_nc = acad.research_pubmed(pmcid="PMC13634900")
    assert e_nc.ok and e_nc.data["full_text_status"] == "full_text_retrieved"
    assert e_nc.data["license_restriction"] == "noncommercial_or_no_derivatives"
    assert "noncommercial" in (e_nc.markdown or "").lower() or "by-nc-nd" in (e_nc.markdown or "").lower()

    # 3. Restricted publisher XML (no <body>): must NOT pretend abstract is full text
    e_rest = acad.research_pubmed(pmcid="PMC9999999")
    assert e_rest.ok and e_rest.data["full_text_status"] == "restricted_publisher_xml"
    assert e_rest.data["body_retrieved"] is False

    # 4. Closed non-PMC PMID: typed unavailable_not_in_pmc with abstract & pub_types
    e_closed = acad.research_pubmed(pmid="33567185")
    assert e_closed.ok and e_closed.data["full_text_status"] == "unavailable_not_in_pmc"
    assert e_closed.data["body_retrieved"] is False
    assert "Randomized Controlled Trial" in e_closed.data["pub_types"]
    assert "Randomized trial abstract only." in (e_closed.markdown or "")

    # 5. HTTP-200 HTML error and XXE subset fail closed
    e_html = acad.research_pubmed(pmcid="PMC8888888")
    assert not e_html.ok
    monkeypatch.setattr(
        acad.httpx,
        "get",
        lambda url, **kw: httpx.Response(
            200,
            text='<!DOCTYPE pmc-articleset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><pmc-articleset/>',
            headers={"content-type": "application/xml"},
            request=httpx.Request("GET", url),
        ),
    )
    e_xxe = acad.research_pubmed(pmcid="PMC1790863")
    assert not e_xxe.ok and "XXE" in (e_xxe.error or "")

    # 6. Malformed PMID/PMCID rejected without network
    before = len(calls)
    assert not acad.research_pubmed(pmid="bad-id").ok
    assert not acad.research_pubmed(pmcid="PMC../evil").ok
    assert len(calls) == before


def test_gateway_coerces_depth_pass_string_params(tmp_path: pathlib.Path, monkeypatch):
    """Verify Gateway.call coerces CLI string params for QCEW, GLEIF relationships, ATS offset, and PubMed pmid."""
    monkeypatch.setattr(
        gov.httpx,
        "get",
        lambda url, **kw: httpx.Response(200, text=_SAMPLE_QCEW_CSV, headers={"content-type": "text/csv"}, request=httpx.Request("GET", url)),
    )
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.call(
        "macro.bls",
        {"dataset": "qcew", "area_fips": "06073", "industry_code": "484", "own_code": "5", "year": "2025", "quarter": "1"},
        no_cache=True,
    )
    assert env.ok and env.stage == "bls_qcew" and env.data["rows"][0]["avg_wkly_wage"] == 1233


def test_review_b1_b2_b3_and_sanitization_regressions(monkeypatch, tmp_path: pathlib.Path):
    """Regressions for independent review blockers B1 (PMID/PMCID mismatch), B2 (truncation disclosure), B3 (GLEIF child failure) and NB1/NB9."""
    # --- B1: Mismatched pmid + pmcid must fail closed ---
    pubmed_closed_xml = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>33567185</PMID><Article>
    <Journal><Title>NEJM</Title></Journal>
    <ArticleTitle>Once-Weekly Semaglutide in Adults</ArticleTitle>
    <Abstract><AbstractText>Abstract.</AbstractText></Abstract>
  </Article></MedlineCitation>
  <PubmedData><ArticleIdList>
    <ArticleId IdType="pubmed">33567185</ArticleId>
    <ArticleId IdType="doi">10.1056/NEJMoa2032183</ArticleId>
  </ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""
    long_methods = "M" * 3200
    pmc_other_xml = f"""<?xml version="1.0"?>
<pmc-articleset><article article-type="research-article\u202e" xmlns:xlink="http://www.w3.org/1999/xlink">
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC1790863</article-id>
    <article-id pub-id-type="pmid">17299597</article-id>
    <article-id pub-id-type="doi">10.1371/test<!--bad--></article-id>
    <title-group><article-title>Quantifying Organismal Complexity</article-title></title-group>
    <permissions><license xlink:href="javascript:alert(1)"><license-p>CC BY 4.0</license-p></license></permissions>
  </article-meta></front>
  <body>
    <sec><title>Introduction</title><p>Intro.</p></sec>
    <sec><title>Methods</title><p>{long_methods}</p></sec>
  </body>
</article></pmc-articleset>"""

    def fake_acad_get(url, params=None, **kw):
        db = (params or {}).get("db")
        if db == "pubmed":
            return httpx.Response(200, text=pubmed_closed_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))
        return httpx.Response(200, text=pmc_other_xml, headers={"content-type": "application/xml"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(acad.httpx, "get", fake_acad_get)

    # B1: calling with mismatched pmid + pmcid must fail closed
    e_mismatch = acad.research_pubmed(pmid="33567185", pmcid="PMC1790863")
    assert not e_mismatch.ok
    assert "mismatch" in (e_mismatch.error or "").lower()

    # B2 + NB1: long PMC body must disclose truncation, sanitize data fields, and drop non-http(s) license URL
    e_long = acad.research_pubmed(pmcid="PMC1790863")
    assert e_long.ok
    assert e_long.data["body_truncated"] is True
    assert e_long.data["total_sections"] == 2
    assert "truncat" in (e_long.markdown or "").lower()
    assert "\u202e" not in e_long.model_dump_json()
    assert "<!--" not in e_long.model_dump_json()
    assert e_long.data["license_url"] is None

    # NB9: integer pmid accepted
    e_int = acad.research_pubmed(pmid=33567185)  # type: ignore[arg-type]
    assert e_int.ok and e_int.data["pmid"] == "33567185"

    # --- B3: GLEIF child HTTP 503 must report unavailable, NOT '0 of 0' ---
    msft_record = {
        "data": {
            "type": "lei-records",
            "id": "INR2EJN1ERAN0W5ZP974",
            "attributes": {
                "lei": "INR2EJN1ERAN0W5ZP974",
                "entity": {
                    "legalName": {"name": "MICROSOFT CORPORATION"},
                    "legalAddress": {"city": "TUMWATER", "region": "US-WA", "country": "US"},
                    "headquartersAddress": {"city": "REDMOND", "region": "US-WA", "country": "US"},
                    "status": "ACTIVE",
                },
                "registration": {"status": "ISSUED"},
                "ocid": "us_wa/600413485\u202e<!--x-->",
            },
        }
    }
    gleif_calls = []

    def fake_gleif_get(url, params=None, **kw):
        gleif_calls.append(url)
        if url.endswith("/lei-records/INR2EJN1ERAN0W5ZP974"):
            return httpx.Response(200, json=msft_record, request=httpx.Request("GET", url))
        if url.endswith("/direct-child-relationships"):
            return httpx.Response(503, text="Service Unavailable", request=httpx.Request("GET", url))
        return httpx.Response(404, json={"errors": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(cf.httpx, "get", fake_gleif_get)

    e_gleif = cf.kyb_gleif_lei(lei="INR2EJN1ERAN0W5ZP974", include_relationships=True)
    assert e_gleif.ok
    dc = e_gleif.data["relationships"]["direct_children"]
    assert dc["kind"] == "unavailable"
    assert dc["status_code"] == 503
    assert dc["total"] is None
    assert "0 of 0" not in (e_gleif.markdown or "")
    assert "unavailable" in (e_gleif.markdown or "").lower()
    assert "\u202e" not in e_gleif.model_dump_json()
    assert "<!--" not in e_gleif.model_dump_json()

    # NB9: include_relationships='no' via Gateway must coerce to False (only 1 GET call, no rel calls)
    gleif_calls.clear()
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    e_no = gw.call("kyb.gleif_lei", {"lei": "INR2EJN1ERAN0W5ZP974", "include_relationships": "no"}, no_cache=True)
    assert e_no.ok
    assert "relationships" not in e_no.data
    assert len(gleif_calls) == 1



