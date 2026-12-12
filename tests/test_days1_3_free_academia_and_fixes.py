"""Regression and acceptance tests for Days 1-3 Free Academia + Whole-RGW Gateway Fixes 1-5."""
from __future__ import annotations

import hashlib
import pathlib
from typing import Any

import httpx
import pytest

from rgw.adapters.tier1 import academic, company_finance, gov_public, knowledge_google, news_social, tech_security
from rgw.core.coverage import annotate_envelope_coverage, compute_route_dispositions
from rgw.core.doc_resolver import check_host_policy, resolve_free_academic_work
from rgw.core.models import Envelope, SourceSpec
from rgw.core.router import SOURCES, Gateway
from rgw.extract import pipeline


def _resp(method: str, url: str, *, status: int = 200, json: Any = None, text: str | None = None, content: bytes | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    req = httpx.Request(method, url)
    if json is not None:
        return httpx.Response(status, json=json, headers=headers, request=req)
    if content is not None:
        return httpx.Response(status, content=content, headers=headers, request=req)
    return httpx.Response(status, text=text or "", headers=headers, request=req)


# ---------------------------------------------------------------------------
# Fix 1: Bridge fields (project_urls, P298, GLEIF dates, UEI/ORCID null reasons, grants)
# ---------------------------------------------------------------------------

def test_fix1_registry_package_preserves_project_urls_and_repo(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, **kwargs):
        assert "pypi.org/pypi/transformers/json" in url
        return _resp("GET", url, json={
            "info": {
                "name": "transformers",
                "version": "5.27.1",
                "summary": "State-of-the-art ML",
                "license": "Apache 2.0",
                "home_page": "",
                "project_urls": {
                    "Homepage": "https://github.com/huggingface/transformers",
                    "Source": "https://github.com/huggingface/transformers",
                    "Documentation": "https://huggingface.co/docs/transformers",
                },
            }
        })
    monkeypatch.setattr(tech_security.httpx, "get", fake_get)
    env = tech_security.registry_package("pypi", "transformers")
    assert env.ok
    assert env.data["repository_url"] == "https://github.com/huggingface/transformers"
    assert env.data["project_urls"]["Source"] == "https://github.com/huggingface/transformers"


def test_fix1_wikidata_exposes_p298_iso3_and_authority_ids(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, **kwargs):
        return _resp("GET", url, json={
            "entities": {
                "Q17": {
                    "labels": {"en": {"value": "Japan"}},
                    "descriptions": {"en": {"value": "country in East Asia"}},
                    "claims": {
                        "P298": [{"mainsnak": {"datavalue": {"value": "JPN"}}}],
                        "P297": [{"mainsnak": {"datavalue": {"value": "JP"}}}],
                    },
                    "sitelinks": {"enwiki": {"title": "Japan"}},
                }
            }
        })
    monkeypatch.setattr(knowledge_google.httpx, "get", fake_get)
    env = knowledge_google.research_wikidata(mode="entity", qid="Q17")
    assert env.ok
    assert env.data["claims"]["iso3"] == ["JPN"]
    assert env.data["claims"]["iso2"] == ["JP"]


def test_fix1_usaspending_preserves_uei_and_null_reason(monkeypatch: pytest.MonkeyPatch):
    def fake_post(url: str, **kwargs):
        assert "Recipient UEI" in kwargs["json"]["fields"]
        return _resp("POST", url, json={
            "results": [
                {
                    "Award ID": "2611922",
                    "Recipient Name": "EXAMPLE UNIV",
                    "Recipient UEI": "ABC123456789",
                    "Award Amount": 500000,
                    "Awarding Agency": "NSF",
                    "Start Date": "2025-01-01",
                    "End Date": "2027-12-31",
                    "generated_internal_id": "ASST_NON_2611922_049",
                },
                {
                    "Award ID": "2611923",
                    "Recipient Name": "NO UEI ORG",
                    "Recipient UEI": None,
                    "Award Amount": 100000,
                    "Awarding Agency": "NSF",
                    "generated_internal_id": "ASST_NON_2611923_049",
                },
            ],
            "page_metadata": {"hasNext": False},
        })
    monkeypatch.setattr(gov_public.httpx, "post", fake_post)
    env = gov_public.gov_usaspending(query="test", award_type="grants")
    assert env.ok
    assert env.data["items"][0]["recipient_uei"] == "ABC123456789"
    assert env.data["items"][0]["recipient_uei_unavailable_reason"] is None
    assert env.data["items"][1]["recipient_uei"] is None
    assert env.data["items"][1]["recipient_uei_unavailable_reason"] == "not_present_in_award_row"


def test_fix1_gleif_exposes_registration_dates(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, **kwargs):
        return _resp("GET", url, json={
            "data": {
                "id": "254900PF1ET8TU7AX329",
                "attributes": {
                    "entity": {
                        "legalName": {"name": "First State Bank"},
                        "status": "ACTIVE",
                        "jurisdiction": "US-MI",
                        "registeredAt": {"id": "RA000665"},
                        "registeredAs": "12893",
                    },
                    "registration": {
                        "status": "ISSUED",
                        "initialRegistrationDate": "2020-01-15T00:00:00Z",
                        "lastUpdateDate": "2025-09-01T00:00:00Z",
                        "nextRenewalDate": "2026-09-01T00:00:00Z",
                    },
                },
            }
        })
    monkeypatch.setattr(company_finance.httpx, "get", fake_get)
    env = company_finance.kyb_gleif_lei(lei="254900PF1ET8TU7AX329")
    assert env.ok
    it = env.data["entity"]
    assert it["registration_authority_id"] == "RA000665"
    assert it["registration_initial_date"] == "2020-01-15T00:00:00Z"
    assert it["registration_last_update"] == "2025-09-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Fix 2: Exact Crossref DOI + OpenAlex exact DOI, OA locations, grants, retractions
# ---------------------------------------------------------------------------

def test_fix2_crossref_exact_doi_and_mismatch_rejection(monkeypatch: pytest.MonkeyPatch):
    called_urls: list[str] = []

    def fake_get(url: str, **kwargs):
        called_urls.append(url)
        if "10.18653%2Fv1%2F2020.emnlp-demos.6" in url:
            return _resp("GET", url, json={
                "message": {
                    "DOI": "10.18653/v1/2020.emnlp-demos.6",
                    "title": ["Transformers: State-of-the-Art Natural Language Processing"],
                    "type": "proceedings-article",
                    "issued": {"date-parts": [[2020]]},
                    "is-referenced-by-count": 42000,
                    "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
                    "relation": {"is-preprint-of": [{"id": "10.48550/arXiv.1910.03771", "id-type": "doi"}]},
                    "funder": [{"name": "NIH", "award": ["R01GM123456"]}],
                }
            })
        # Simulate wrong DOI returned
        return _resp("GET", url, json={"message": {"DOI": "10.9999/wrong-book", "title": ["Reference Book"], "type": "reference-entry"}})

    monkeypatch.setattr(academic.httpx, "get", fake_get)
    env = academic.research_crossref(doi="10.18653/v1/2020.emnlp-demos.6")
    assert env.ok
    assert env.stage == "crossref_exact_doi"
    assert env.data["work"]["doi"] == "10.18653/v1/2020.emnlp-demos.6"
    assert env.data["work"]["relations"]["is-preprint-of"][0]["id"] == "10.48550/arXiv.1910.03771"
    assert env.data["work"]["funders"][0]["awards"] == ["R01GM123456"]

    bad = academic.research_crossref(doi="10.1000/requested-doi")
    assert not bad.ok
    assert bad.stage == "identity_mismatch"


def test_fix2_openalex_exact_doi_locations_grants_and_orcid_reasons(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, **kwargs):
        assert "/works/https://doi.org/10.1371/journal.pone.0000308" in url
        return _resp("GET", url, json={
            "id": "https://openalex.org/W2100000001",
            "doi": "https://doi.org/10.1371/journal.pone.0000308",
            "title": "Example OA Paper",
            "publication_year": 2007,
            "type": "article",
            "cited_by_count": 120,
            "is_retracted": False,
            "ids": {
                "openalex": "https://openalex.org/W2100000001",
                "doi": "https://doi.org/10.1371/journal.pone.0000308",
                "pmid": "https://pubmed.ncbi.nlm.nih.gov/17375194",
                "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1817752",
            },
            "open_access": {"is_oa": True, "oa_status": "gold", "oa_url": "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0000308&type=printable"},
            "best_oa_location": {
                "pdf_url": "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0000308&type=printable",
                "landing_page_url": "https://doi.org/10.1371/journal.pone.0000308",
                "is_oa": True,
                "license": "cc-by",
                "version": "publishedVersion",
                "source": {"display_name": "PLoS ONE", "type": "journal"},
            },
            "locations": [{
                "pdf_url": "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0000308&type=printable",
                "landing_page_url": "https://doi.org/10.1371/journal.pone.0000308",
                "is_oa": True,
                "license": "cc-by",
                "version": "publishedVersion",
                "source": {"display_name": "PLoS ONE", "type": "journal"},
            }],
            "grants": [{"funder": "https://openalex.org/F1", "funder_display_name": "NIH", "award_id": "R01CA123456"}],
            "authorships": [{"author": {"display_name": "Jane Doe", "orcid": None}}],
        })
    monkeypatch.setattr(academic.httpx, "get", fake_get)
    env = academic.research_openalex(doi="10.1371/journal.pone.0000308")
    assert env.ok
    w = env.data["work"]
    assert w["pmid"] == "17375194"
    assert w["pmcid"] == "PMC1817752"
    assert w["best_oa_location"]["version"] == "publishedVersion"
    assert w["grants"][0]["award_id"] == "R01CA123456"
    assert w["author_orcids"][0]["orcid"] is None
    assert w["author_orcids"][0]["orcid_unavailable_reason"] == "not_linked_in_openalex"


# ---------------------------------------------------------------------------
# Fix 3: SEC full submission spans + completeness distinction
# ---------------------------------------------------------------------------

def test_fix3_sec_full_text_index_vs_full_submission_spans(monkeypatch: pytest.MonkeyPatch):
    full_sub = ("A" * 160_000) + " Trial NCT04368728 phase 3 update " + ("B" * 500) + " second NCT04368728 mention "

    def fake_get(url: str, **kwargs):
        if "efts.sec.gov" in url:
            return _resp("GET", url, json={
                "hits": {
                    "total": {"value": 1, "relation": "eq"},
                    "hits": [{
                        "_source": {
                            "display_names": ["BioNTech SE (BNTX) (CIK 0001776985)"],
                            "form": "6-K",
                            "file_date": "2020-11-18",
                            "adsh": "0001564590-20-056932",
                            "ciks": ["0001776985"],
                        }
                    }],
                }
            })
        assert url == "https://www.sec.gov/Archives/edgar/data/1776985/000156459020056932/0001564590-20-056932.txt"
        return _resp("GET", url, text=full_sub)

    monkeypatch.setattr(company_finance.httpx, "get", fake_get)
    idx_only = company_finance.sec_full_text_search("NCT04368728", fetch_full_text=False)
    assert idx_only.ok
    assert idx_only.data["full_text_complete"] is False
    assert idx_only.data["completeness_note"] == "index_only_not_fetched"
    assert idx_only.data["items"][0]["submission_url"].endswith("0001564590-20-056932.txt")

    full = company_finance.sec_full_text_search("NCT04368728", fetch_full_text=True, max_fetch=1)
    assert full.ok
    assert full.data["full_text_complete"] is True
    ft = full.data["items"][0]["full_text_check"]
    assert ft["complete"] is True
    assert ft["match_count"] == 2
    assert ft["matching_spans"][0]["offset"] > 160_000
    assert len(ft["sha256"]) == 64


# ---------------------------------------------------------------------------
# Fix 4: PubMed structural license href + full_body 44 paragraphs + PMC Cloud S3 MD5
#        + web.read 200 challenge/title shell quarantine + unified $0 resolver
# ---------------------------------------------------------------------------

def test_fix4_pubmed_clean_cc_href_44_paragraphs_and_pmc_cloud_md5(monkeypatch: pytest.MonkeyPatch):
    paras_xml = "".join(f"<p>Paragraph {i} of detailed methods and results text.</p>" for i in range(1, 45))
    restricted_xml = "<pmc-articleset><article><front><article-meta><article-id pub-id-type='pmc'>1817752</article-id><title-group><article-title>Sample</article-title></title-group></article-meta></front></article></pmc-articleset>"
    cloud_xml = (
        "<article xmlns:ali='http://www.niso.org/schemas/ali/1.0/' article-type='research-article'>"
        "<front><article-meta>"
        "<article-id pub-id-type='pmc'>1817752</article-id>"
        "<article-id pub-id-type='pmid'>17375194</article-id>"
        "<article-id pub-id-type='doi'>10.1371/journal.pone.0000308</article-id>"
        "<title-group><article-title>Full Body Test</article-title></title-group>"
        "<funding-group><award-group><funding-source>NIH</funding-source><award-id>R01GM111111</award-id></award-group></funding-group>"
        "<permissions><license><ali:license_ref>https://creativecommons.org/licenses/by/4.0/</ali:license_ref>"
        "<license-p>This is an open-access article distributed under CC BY 4.0.</license-p></license></permissions>"
        "</article-meta></front>"
        f"<body><sec><title>Methods</title>{paras_xml}</sec></body>"
        "</article>"
    ).encode("utf-8")
    cloud_md5 = hashlib.md5(cloud_xml).hexdigest()
    s3_list_xml = (
        "<ListBucketResult>"
        "<Contents><Key>PMC1817752.1/PMC1817752.1.xml</Key></Contents>"
        "<Contents><Key>PMC1817752.1/PMC1817752.1.json</Key></Contents>"
        "</ListBucketResult>"
    )

    def fake_get(url: str, **kwargs):
        if "eutils.ncbi.nlm.nih.gov" in url:
            return _resp("GET", url, text=restricted_xml)
        if url == "https://pmc-oa-opendata.s3.amazonaws.com/":
            return _resp("GET", url, text=s3_list_xml)
        if url.endswith("PMC1817752.1.json"):
            return _resp("GET", url, json={"files": [{"name": "PMC1817752.1.xml", "md5": cloud_md5, "size": len(cloud_xml)}]})
        if url.endswith("PMC1817752.1.xml"):
            return _resp("GET", url, content=cloud_xml)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(academic.httpx, "get", fake_get)
    env = academic.research_pubmed(pmcid="PMC1817752", full_body=True, xml_fallback=True)
    assert env.ok
    assert env.data["xml_source"] == "pmc_cloud_s3"
    assert env.data["xml_md5"] == cloud_md5
    assert env.data["xml_md5_verified"] is True
    assert env.data["license_url"] == "https://creativecommons.org/licenses/by/4.0/"
    assert "4.0/This" not in (env.data["license_url"] or "")
    assert env.data["paragraph_count"] == 44
    assert env.data["body_truncated"] is False
    assert env.data["grants"][0]["grant_id"] == "R01GM111111"


def test_fix4_readability_quarantines_200_challenge_and_title_shells():
    chal = pipeline._assess_readability("Attention Required", "Just a moment... Please verify you are human to continue.", is_document=False)
    assert chal["readability_status"] == "challenge_shell"
    assert chal["challenge_detected"] is True
    assert chal["quarantined"] is True

    title_shell = pipeline._assess_readability("YouTube Video Title", "YouTube Video Title", is_document=False)
    assert title_shell["readability_status"] == "title_only_shell"
    assert title_shell["quarantined"] is True


def test_fix4_doc_resolver_host_policy_and_layer_separation(monkeypatch: pytest.MonkeyPatch):
    assert check_host_policy("https://api.unpaywall.org/v2/10.1000/xyz")[0] is False
    assert check_host_policy("https://core.ac.uk/download/pdf/123.pdf")[0] is False
    assert check_host_policy("https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1")[0] is False
    assert check_host_policy("https://www.biorxiv.org/content/10.1101/12345.full.pdf")[0] is False
    assert check_host_policy("https://example.org/talk/paper_slides.pdf") == (False, "quarantined_slides_or_deck")
    assert check_host_policy("https://www.federalreserve.gov/econres/feds/files/2026001pap.pdf") == (True, "allowed")

    monkeypatch.setattr("rgw.core.doc_resolver.research_openalex", lambda **kw: Envelope(
        ok=True, source="research.openalex", stage="openalex_exact_doi",
        data={"work": {
            "doi_normalized": "10.1000/retracted-test",
            "openalex_id": "https://openalex.org/W999",
            "pmid": None, "pmcid": None, "title": "Retracted Paper", "year": 2023,
            "type": "article", "is_retracted": True, "grants": [],
            "best_oa_location": {"pdf_url": "https://example.org/deck_slides.pdf", "version": "submittedVersion", "license": None, "is_oa": True},
            "locations": [],
        }},
    ).finalize())
    monkeypatch.setattr("rgw.core.doc_resolver.research_crossref", lambda **kw: Envelope(
        ok=True, source="research.crossref", stage="crossref_exact_doi",
        data={"work": {
            "doi": "10.1000/retracted-test", "title": "Retracted Paper", "year": 2023,
            "type": "article", "is_retracted": True, "license_urls": [], "content_links": [], "relations": {}, "funders": [],
        }},
    ).finalize())

    res = resolve_free_academic_work(doi="10.1000/retracted-test")
    assert res.ok
    assert res.cost_usd == 0.0
    assert res.data["work"]["is_retracted"] is True
    assert res.data["file"]["retrieved"] is False
    codes = {q["code"] for q in res.data["quarantine"]}
    assert "retracted_work" in codes
    assert "slides_not_paper" in codes
    assert res.data["rights"]["reuse_allowed"] is None


# ---------------------------------------------------------------------------
# Fix 5: Standardized coverage metadata & 62-route dispositions
# ---------------------------------------------------------------------------

def test_fix5_route_dispositions_account_for_all_62_and_reject_unknown_cost(tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    rows = gw.route_dispositions(allow_paid=False)
    assert len(rows) == len(SOURCES) == 66
    by_id = {r["id"]: r for r in rows}
    assert by_id["search.exa"]["disposition"] == "paid_disabled"
    assert by_id["research.crossref"]["disposition"] == "eligible"

    bad_sources = {
        "bad.unknown_cost": SourceSpec(
            id="bad.unknown_cost", pack="web", tier="tier1_free", provider="x", summary="bad", estimated_cost_usd=-1.0
        )
    }
    bad_rows = compute_route_dispositions(bad_sources, allow_paid=True)
    assert bad_rows[0]["disposition"] == "paid_rejected"


def test_fix5_coverage_keeps_all_failure_and_scope_modes_distinct():
    paid_env = annotate_envelope_coverage(Envelope(ok=False, source="search.exa", tier="tier2_paid", stage="budget_guard", error="allow_paid required").finalize())
    key_env = annotate_envelope_coverage(Envelope(ok=False, source="market.quotes", stage="not_configured", error="FINNHUB_API_KEY not configured").finalize())
    rl_env = annotate_envelope_coverage(Envelope(ok=False, source="research.openalex", stage="rate_limited", error="HTTP 429 quota exhausted").finalize())
    loc_env = annotate_envelope_coverage(Envelope(ok=False, source="social.youtube_transcript", error="Video unavailable: not available in your country").finalize())
    blk_env = annotate_envelope_coverage(Envelope(ok=False, source="web.read", stage="ssrf_guard", error="private IP blocked").finalize())
    chal_env = annotate_envelope_coverage(Envelope(ok=True, source="web.read", stage="http_trafilatura", data={"readability_status": "challenge_shell", "challenge_detected": True, "quarantined": True, "quarantine_reason": "http_200_waf_or_bot_challenge_shell"}).finalize())
    fb_env = annotate_envelope_coverage(Envelope(ok=True, source="news.gdelt", stage="google_news_rss", data={"count": 2, "items": [{}, {}], "timespan": "30d", "timespan_applied": True, "fallback_reason": "GDELT unavailable: HTTP 429"}).finalize())
    empty_env = annotate_envelope_coverage(Envelope(ok=True, source="macro.treasury_fiscal", stage="treasury_tga", data={"count": 0, "items": [], "coverage": "covered_empty"}).finalize())
    bsky_env = annotate_envelope_coverage(Envelope(ok=True, source="social.bluesky", stage="bsky_actors_and_feed", data={"count": 5, "actor_count": 3, "post_count": 2, "fallback_reason": "searchPosts HTTP 403"}).finalize())
    odds_env = annotate_envelope_coverage(Envelope(ok=True, source="prediction.polymarket", stage="polymarket_gamma", data={"count": 0, "items": [], "scope": "searched the top 100 open markets by 24h volume only"}).finalize())

    assert paid_env.coverage["disposition"] == "paid_rejected"
    assert key_env.coverage["disposition"] == "missing_key"
    assert rl_env.coverage["disposition"] == "rate_limited"
    assert loc_env.coverage["disposition"] == "locale_error"
    assert blk_env.coverage["disposition"] == "blocked"
    assert chal_env.coverage["disposition"] == "challenge_shell"
    assert fb_env.coverage["disposition"] == "fallback"
    assert fb_env.coverage["actual_backend"] == "google_news_rss"
    assert fb_env.coverage["fallback_used"] is True
    assert empty_env.coverage["disposition"] == "empty"
    assert empty_env.coverage["reason"] == "covered_empty"
    assert bsky_env.coverage["scope"]["actor_count"] == 3
    assert bsky_env.coverage["scope"]["post_count"] == 2
    assert bsky_env.coverage["scope"]["actors_not_post_search"] is True
    assert "top 100" in odds_env.coverage["scope"]["description"]


def test_fix5_recipe_preserves_news_fallback_coverage(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")

    def fake_call(source_id: str, params=None, **kwargs):
        if source_id == "news.gdelt":
            return annotate_envelope_coverage(Envelope(
                ok=True, source="news.gdelt", stage="google_news_rss",
                data={"count": 1, "items": [{"title": "T"}], "fallback_reason": "GDELT unavailable: timeout"},
                markdown="- T",
            ).finalize(), spec=SOURCES["news.gdelt"])
        return annotate_envelope_coverage(Envelope(ok=True, source=source_id, data={"count": 0, "items": []}, markdown="").finalize(), spec=SOURCES.get(source_id))

    monkeypatch.setattr(gw, "call", fake_call)
    env = gw.recipe("company_dossier", {"company": "Acme"}, no_cache=True)
    assert env.ok
    assert env.data["steps"]["news"]["coverage"]["fallback_used"] is True
    assert env.data["steps"]["news"]["coverage"]["actual_backend"] == "google_news_rss"
    assert env.coverage["fallback_used"] is True
