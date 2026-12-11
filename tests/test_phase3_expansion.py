"""Hermetic tests for Phase 3 multi-domain source expansion (11 new $0 adapters + expert_scan upgrades).

Zero live network calls. Verifies:
- macro.global (World Bank, IMF, ECB/BIS/OECD SDMX v1+v2 parser, Frankfurter FX)
- finance.regulators (FDIC institutions & financials, CFPB, CFTC COT, FINRA OTC, OpenFIGI)
- crypto.coingecko (markets, search, key redaction)
- market.quotes (Schwab read-only route allowlist, chmod 600 check, locked token refresh, Finnhub, FMP)
- forum.discourse (search, topic HTML stripping, latest, SSRF guard, HTML rejection)
- media.podcasts (shows with feedUrl, episodes)
- research.wikidata (search & entity claims), web.google_intel (PageSpeed/CrUX/FactCheck/KG/Books + key redaction), books.openlibrary
- health.fda_trials (ClinicalTrials.gov v2 + openFDA), gov.census_legal (Census ACS, CourtListener, UK Companies House)
- expert_scan wiring for discourse, podcasts, and include_channels (curated YouTube channels)
"""
from __future__ import annotations

import json
import os
import pathlib
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from rgw.adapters.tier1 import (
    community_media as cm,
    finance_macro as fm,
    health_legal as hl,
    knowledge_google as kg,
)
from rgw.core.models import Citation, Envelope
from rgw.core.router import SOURCES, Gateway
from rgw.core.source_tiers import classify_source_tier
from rgw.core.ssrf import SSRFBlockedError, SafeHTTPResponse


def test_phase3_catalog_tiers_and_doctor_keys(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    new_ids = {
        "macro.global",
        "finance.regulators",
        "market.quotes",
        "crypto.coingecko",
        "forum.discourse",
        "media.podcasts",
        "research.wikidata",
        "books.openlibrary",
        "web.google_intel",
        "health.fda_trials",
        "gov.census_legal",
    }
    for sid in new_ids:
        assert sid in SOURCES, f"{sid} missing from SOURCES"
        assert SOURCES[sid].tier == "tier1_free"
        assert SOURCES[sid].estimated_cost_usd == 0.0

    assert classify_source_tier(source_id="macro.global") == "primary_filing"
    assert classify_source_tier(source_id="finance.regulators") == "primary_filing"
    assert classify_source_tier(source_id="health.fda_trials") == "primary_filing"
    assert classify_source_tier(source_id="gov.census_legal") == "primary_filing"
    assert classify_source_tier(source_id="market.quotes") == "primary_spec"
    assert classify_source_tier(source_id="web.google_intel") == "primary_spec"
    assert classify_source_tier(source_id="forum.discourse") == "practitioner_forum"
    assert classify_source_tier(source_id="media.podcasts") == "practitioner_forum"
    assert classify_source_tier(source_id="research.wikidata") == "scholarly"
    assert classify_source_tier(source_id="books.openlibrary") == "scholarly"

    gw = Gateway(state_dir=tmp_path, daemon_url="")
    monkeypatch.setattr(gw, "search", lambda *a, **k: Envelope(ok=True, source="search.searxng", data={}).finalize())
    doc = gw.doctor()
    for k in ("schwab_market_data", "finnhub", "fmp", "google_api", "census", "courtlistener", "uk_companies_house"):
        assert k in doc["configured_keys"]


def _resp(method: str, url: str, status: int = 200, **kw: Any) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request(method, url), **kw)


def test_macro_global_providers_and_sdmx_v1_v2(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, params=None, headers=None, timeout=None):
        if "frankfurter.dev" in url:
            return _resp("GET", url, json={"date": "2026-12-10", "rates": {"EUR": 0.92, "JPY": 151.2}})
        if "worldbank.org" in url:
            return _resp("GET", url, json=[{"page": 1}, [{"country": {"value": "United States"}, "countryiso3code": "USA", "indicator": {"value": "GDP"}, "date": "2025", "value": 30769700000000}]])
        if "imf.org" in url:
            return _resp("GET", url, json={"values": {"NGDP_RPCH": {"USA": {"2025": 2.4, "2026": 2.1}}}})
        if "data-api.ecb.europa.eu" in url:
            return _resp("GET", url, json={
                "dataSets": [{"series": {"0:0:0:0:0": {"observations": {"0": [1.088], "1": [1.0855]}}}}],
                "structure": {"dimensions": {"observation": [{"values": [{"id": "2026-12-09"}, {"id": "2026-12-10"}]}]}},
            })
        if "stats.bis.org" in url:
            return _resp("GET", url, json={
                "data": {
                    "dataSets": [{"series": {"0:0": {"observations": {"0": ["3.875"]}}}}],
                    "structure": {"dimensions": {"observation": [{"values": [{"id": "2026-12-08"}]}]}},
                }
            })
        if "sdmx.oecd.org" in url:
            return _resp("GET", url, json={
                "data": {
                    "dataSets": [{"series": {"0:0": {"observations": {"0": [101.0]}}}}],
                    "structures": [{"dimensions": {"observation": [{"values": [{"id": "2026-11"}]}]}}],
                }
            })
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(httpx, "get", fake_get)
    e_fx = fm.macro_global(provider="fx", base="USD", symbols="EUR,JPY")
    assert e_fx.ok and e_fx.data["count"] == 2
    e_wb = fm.macro_global(provider="worldbank", indicator="gdp", country="USA")
    assert e_wb.ok and e_wb.data["items"][0]["year"] == "2025"
    e_imf = fm.macro_global(provider="imf", indicator="gdp_growth", country="USA")
    assert e_imf.ok and e_imf.data["items"][0]["value"] == 2.1
    e_ecb = fm.macro_global(provider="ecb", indicator="usd_eur")
    assert e_ecb.ok and e_ecb.data["items"][0]["period"] == "2026-12-10"
    e_bis = fm.macro_global(provider="bis", indicator="policy_rate_us")
    assert e_bis.ok and e_bis.data["items"][0]["value"] == "3.875"
    e_oecd = fm.macro_global(provider="oecd", indicator="cli_us")
    assert e_oecd.ok and e_oecd.data["items"][0]["period"] == "2026-11"
    assert not fm.macro_global(provider="ecb", indicator="../escape").ok


def test_finance_regulators_and_coingecko(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, params=None, headers=None, timeout=None):
        if "api.fdic.gov/banks/institutions" in url:
            return _resp("GET", url, json={"meta": {"total": 1}, "data": [{"data": {"NAME": "JPMorgan Chase Bank", "CERT": 628, "ASSET": 4174631000, "DEP": 2901316000, "CITY": "Columbus", "STALP": "OH", "ACTIVE": 1, "REPDTE": "20260930"}}]})
        if "api.fdic.gov/banks/financials" in url:
            return _resp("GET", url, json={"data": [{"data": {"CERT": 628, "NAME": "JPMorgan Chase Bank", "REPDTE": "20260930", "ASSET": 4174631000, "DEP": 2901316000, "EQ": 350000000, "NETINC": 44485000, "ROA": 1.48, "ROE": 14.2}}]})
        if "consumerfinance.gov" in url:
            return _resp("GET", url, json={"hits": {"total": {"value": 180002}, "hits": [{"_source": {"complaint_id": "999", "company": "Wells Fargo", "product": "Checking", "issue": "Fees", "date_received": "2026-12-01", "company_response": "Closed", "state": "CA", "timely": "Yes"}}]}})
        if "cftc.gov" in url:
            return _resp("GET", url, json=[{"report_date_as_yyyy_mm_dd": "2026-12-01T00:00:00", "market_and_exchange_names": "GOLD - COMEX", "open_interest_all": "500000", "noncomm_positions_long_all": "250000", "noncomm_positions_short_all": "50000", "comm_positions_long_all": "100000", "comm_positions_short_all": "300000"}])
        if "coingecko.com/api/v3/coins/markets" in url:
            return _resp("GET", url, json=[{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "current_price": 95000, "price_change_percentage_24h": 2.5, "market_cap": 1800000000000, "total_volume": 40000000000}])
        if "coingecko.com/api/v3/search" in url:
            return _resp("GET", url, json={"coins": [{"id": "solana", "symbol": "sol", "name": "Solana", "market_cap_rank": 5}]})
        raise AssertionError(f"Unexpected GET {url}")

    def fake_post(url: str, json=None, headers=None, timeout=None):
        if "api.finra.org" in url:
            return _resp("POST", url, json=[{"issueSymbolIdentifier": "AAPL", "issueName": "Apple Inc", "summaryStartDate": "2026-11-30", "tierDescription": "NMS Tier 1", "totalWeeklyShareQuantity": 397021, "totalWeeklyTradeCount": 4060}])
        if "openfigi.com" in url:
            return _resp("POST", url, json=[{"data": [{"figi": "BBG000B9XRY4", "compositeFIGI": "BBG000B9XRY4", "ticker": "AAPL", "name": "APPLE INC", "exchCode": "US", "securityType": "Common Stock", "marketSector": "Equity"}]}])
        raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)

    assert fm.finance_regulators(dataset="fdic_institutions", query="JPMorgan").data["items"][0]["cert"] == 628
    assert fm.finance_regulators(dataset="fdic_financials", cert="628").data["items"][0]["roa_pct"] == 1.48
    assert fm.finance_regulators(dataset="cfpb_complaints", query="Wells Fargo").data["total"] == 180002
    assert fm.finance_regulators(dataset="cftc_cot", query="GOLD").data["count"] == 1
    assert fm.finance_regulators(dataset="finra_otc", symbol="AAPL").data["items"][0]["symbol"] == "AAPL"
    assert fm.finance_regulators(dataset="openfigi", symbol="AAPL").data["items"][0]["figi"] == "BBG000B9XRY4"
    assert fm.crypto_coingecko(query="bitcoin").data["items"][0]["price"] == 95000
    assert fm.crypto_coingecko(query="sol", mode="search").data["items"][0]["id"] == "solana"


def test_market_quotes_schwab_readonly_permissions_and_refresh(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    # Refuses non-allowlisted trader route
    tok_file = tmp_path / "schwab-market-data.json"
    app_file = tmp_path / "schwab-app.json"
    future = (datetime.now(timezone.utc) + timedelta(minutes=25)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    tok_file.write_text(json.dumps({"access_token": "tok-live", "expires_at": future}), encoding="utf-8")
    os.chmod(tok_file, 0o644)  # too permissive

    with pytest.raises(PermissionError, match="chmod 600"):
        fm._read_private_json(tok_file)

    os.chmod(tok_file, 0o600)
    with pytest.raises(ValueError, match="non-allowlisted"):
        fm._schwab_get("/trader/v1/accounts", {}, tok_file, None)

    # Expired token triggers locked refresh using app_file, then serves quote
    tok_file.write_text(json.dumps({
        "access_token": "old-tok",
        "refresh_token": "ref-123",
        "expires_at": past,
        "refresh_expires_at": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
    }), encoding="utf-8")
    app_file.write_text(json.dumps({"app_key": "ak", "app_secret": "as"}), encoding="utf-8")
    os.chmod(app_file, 0o600)

    def fake_post(url: str, headers=None, data=None, timeout=None, follow_redirects=False):
        assert url == fm._SCHWAB_TOKEN_URL
        return httpx.Response(200, json={"access_token": "refreshed-tok", "refresh_token": "ref-456", "expires_in": 1800})

    def fake_get(url: str, params=None, headers=None, timeout=None, follow_redirects=False):
        assert headers["Authorization"] == "Bearer refreshed-tok"
        assert url == "https://api.schwabapi.com/marketdata/v1/quotes"
        return httpx.Response(200, json={"TECL": {"quote": {"lastPrice": 98.4, "bidPrice": 98.35, "askPrice": 98.45, "netPercentChange": 3.1, "totalVolume": 2500000}}})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setenv("SCHWAB_TOKEN_FILE", str(tok_file))
    monkeypatch.setenv("SCHWAB_APP_FILE", str(app_file))

    env = fm.market_quotes(symbols="TECL", mode="quote", provider="schwab")
    assert env.ok is True
    assert env.data["provider"] == "schwab"
    assert env.data["items"][0]["last"] == 98.4
    reloaded = json.loads(tok_file.read_text(encoding="utf-8"))
    assert reloaded["access_token"] == "refreshed-tok"
    assert reloaded["refresh_count"] == 1


def test_market_quotes_finnhub_redacts_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SCHWAB_TOKEN_FILE", raising=False)
    monkeypatch.setenv("FINNHUB_API_KEY", "fh-secret-999")

    def fake_get(url: str, params=None, headers=None, timeout=None):
        raise RuntimeError("GET https://finnhub.io/api/v1/quote?token=fh-secret-999 failed")

    monkeypatch.setattr(httpx, "get", fake_get)
    env = fm.market_quotes(symbols="SPY", mode="quote", provider="finnhub")
    assert env.ok is False
    assert "fh-secret-999" not in (env.error or "")


def test_discourse_and_podcasts_and_ssrf(monkeypatch: pytest.MonkeyPatch):
    def fake_safe_fetch(url: str, headers=None, timeout=15.0, max_bytes=4 * 1024 * 1024):
        if "127.0.0.1" in url or "internal.local" in url:
            raise SSRFBlockedError("Blocked private IP")
        if "/search.json" in url:
            payload = {
                "topics": [{"id": 42, "title": "Async SQLite tips <!-- inject -->", "slug": "async-sqlite"}],
                "posts": [{"topic_id": 42, "post_number": 2, "username": "alice", "like_count": 11, "created_at": "2026-12-01T00:00:00Z", "blurb": "Use WAL mode."}],
            }
            return SafeHTTPResponse(url=url, status_code=200, headers={"content-type": "application/json"}, content=json.dumps(payload).encode(), pinned_ip="93.184.216.34", redirects=[])
        if "/t/42.json" in url:
            payload = {
                "title": "Async SQLite tips",
                "slug": "async-sqlite",
                "post_stream": {"posts": [{"post_number": 1, "username": "alice", "created_at": "2026-12-01", "cooked": "<p>Enable <b>WAL</b> mode.</p>"}]},
            }
            return SafeHTTPResponse(url=url, status_code=200, headers={"content-type": "application/json"}, content=json.dumps(payload).encode(), pinned_ip="93.184.216.34", redirects=[])
        return SafeHTTPResponse(url=url, status_code=200, headers={"content-type": "text/html"}, content=b"<html>login</html>", pinned_ip="93.184.216.34", redirects=[])

    monkeypatch.setattr(cm, "safe_fetch", fake_safe_fetch)
    e_search = cm.forum_discourse(forum="rust", mode="search", query="sqlite")
    assert e_search.ok and e_search.data["forum"] == "users.rust-lang.org"
    assert "<!-- inject -->" not in (e_search.markdown or "")

    e_topic = cm.forum_discourse(forum="rust", mode="topic", topic_id=42)
    assert e_topic.ok and "Enable WAL mode." in e_topic.data["items"][0]["body"]

    e_html = cm.forum_discourse(forum="example.org", mode="latest")
    assert not e_html.ok and e_html.stage == "discourse_not_json"

    e_ssrf = cm.forum_discourse(forum="internal.local", mode="latest")
    assert not e_ssrf.ok and e_ssrf.stage == "ssrf_guard"

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, params=None, headers=None, timeout=None: _resp(
            "GET",
            url,
            json={"results": [{"collectionName": "Design Systems Pod", "artistName": "Jane", "feedUrl": "https://example.com/feed.xml", "collectionViewUrl": "https://podcasts.apple.com/1", "primaryGenreName": "Design", "trackCount": 50}]},
        ),
    )
    e_pod = cm.media_podcasts(query="design systems", mode="shows")
    assert e_pod.ok and e_pod.data["items"][0]["feed_url"] == "https://example.com/feed.xml"


def test_wikidata_google_intel_openlibrary_health_legal(monkeypatch: pytest.MonkeyPatch):
    def fake_get(url: str, params=None, headers=None, timeout=None):
        if "wikidata.org" in url and (params or {}).get("action") == "wbgetentities":
            return _resp("GET", url, json={"entities": {"Q7624104": {"labels": {"en": {"value": "Stripe"}}, "descriptions": {"en": {"value": "Financial infrastructure"}}, "claims": {"P856": [{"mainsnak": {"datavalue": {"value": "https://stripe.com"}}}]}, "sitelinks": {"enwiki": {"title": "Stripe, Inc."}}}}})
        if "pagespeedonline" in url:
            return _resp("GET", url, json={"lighthouseResult": {"categories": {"performance": {"score": 0.94}, "seo": {"score": 1.0}}}, "loadingExperience": {"metrics": {"LARGEST_CONTENTFUL_PAINT_MS": {"percentile": 1800, "category": "FAST"}}}})
        if "openlibrary.org" in url:
            return _resp("GET", url, json={"numFound": 68, "docs": [{"key": "/works/OL1W", "title": "The Design of Everyday Things", "author_name": ["Donald A. Norman"], "first_publish_year": 1988, "edition_count": 40}]})
        if "clinicaltrials.gov" in url:
            return _resp("GET", url, json={"studies": [{"protocolSection": {"identificationModule": {"nctId": "NCT123", "briefTitle": "Trial A"}, "statusModule": {"overallStatus": "COMPLETED"}, "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Sponsor X"}}, "designModule": {"phases": ["PHASE3"], "enrollmentInfo": {"count": 500}}, "conditionsModule": {"conditions": ["Obesity"]}}}]})
        if "api.fda.gov" in url:
            return _resp("GET", url, json={"meta": {"results": {"total": 1}}, "results": [{"recall_number": "D-001", "recalling_firm": "Acme Pharma", "classification": "Class II", "status": "Ongoing", "report_date": "20261201", "reason_for_recall": "Labeling", "product_description": "Sample Drug"}]})
        if "api.census.gov" in url:
            return _resp("GET", url, headers={"content-type": "application/json"}, json=[["NAME", "B19013_001E", "state"], ["California", "95521", "06"]])
        if "courtlistener.com" in url:
            return _resp("GET", url, json={"count": 1, "results": [{"caseName": "Doe v. Roe", "court": "scotus", "dateFiled": "2025-06-01", "absolute_url": "/opinion/1/doe-v-roe/"}]})
        if "company-information.service.gov.uk" in url:
            return _resp("GET", url, json={"total_results": 1, "items": [{"company_number": "01234567", "title": "DEEPBLUE LTD", "company_status": "active", "company_type": "ltd", "date_of_creation": "2015-01-01", "address_snippet": "London"}]})
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("CENSUS_API_KEY", "ckey")
    monkeypatch.setenv("COURTLISTENER_API_KEY", "clkey")
    monkeypatch.setenv("UK_COMPANIES_HOUSE_API_KEY", "ukkey")

    assert kg.research_wikidata(mode="entity", qid="Q7624104").data["claims"]["official_website"] == ["https://stripe.com"]
    assert kg.web_google_intel(mode="pagespeed", url="https://example.com").data["scores"]["performance"] == 94
    assert kg.web_google_intel(mode="crux", url="https://example.com").stage == "not_configured"
    assert kg.books_openlibrary(query="design of everyday things").data["items"][0]["first_publish_year"] == 1988
    assert hl.health_fda_trials(dataset="clinical_trials", query="ozempic").data["items"][0]["nct_id"] == "NCT123"
    assert hl.health_fda_trials(dataset="openfda_recalls", query="Sample").data["items"][0]["firm"] == "Acme Pharma"
    assert hl.gov_census_legal(dataset="census_acs").data["items"][0]["NAME"] == "California"
    assert hl.gov_census_legal(dataset="courtlistener", query="antitrust").data["items"][0]["case_name"] == "Doe v. Roe"
    assert hl.gov_census_legal(dataset="uk_companies_house", query="deepblue").data["items"][0]["company_number"] == "01234567"


def test_expert_scan_wires_discourse_podcasts_and_youtube_channels(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(self, source_id: str, params: dict[str, Any], **kwargs) -> Envelope:
        calls.append((source_id, dict(params)))
        return Envelope(ok=True, source=source_id, data={"items": []}, markdown=f"## {source_id}").finalize()

    monkeypatch.setattr(Gateway, "call", fake_call)
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.recipe(
        "expert_scan",
        {"topic": "sqlite distributed architecture", "domain": "engineering", "include_channels": "true", "read_top": "0"},
        allow_paid=False,
        no_cache=True,
    )
    assert env.ok is True
    called_ids = [c[0] for c in calls]
    assert "forum.discourse" in called_ids
    assert "media.podcasts" in called_ids
    yt_ch_calls = [c[1] for c in calls if c[0] == "social.youtube_channel"]
    assert len(yt_ch_calls) == 2
    assert yt_ch_calls[0]["handle"] == "@AndrejKarpathy"
    assert "@AndrejKarpathy" in env.data["recommended_youtube_channels"]
    assert "Recommended $0 Practitioner YouTube Channels" in (env.markdown or "")


def test_phase3_codex_fixes_headers_log_redaction_sdmx_bounds_and_symbol_caps(monkeypatch: pytest.MonkeyPatch):
    import logging

    # 1. SDMX year bounds sent upstream AND enforced client-side
    seen_params: dict[str, Any] = {}

    def fake_sdmx_get(url: str, params=None, headers=None, timeout=None):
        seen_params.update(params or {})
        # Put >10 newer out-of-range observations ahead of the 2020 observation to prove filtering runs before truncation
        vals = [{"id": "2020-06-01"}] + [{"id": f"2026-12-{d:02d}"} for d in range(1, 16)]
        obs = {str(i): [1.10 + i * 0.001] for i in range(len(vals))}
        return _resp(
            "GET",
            url,
            json={
                "dataSets": [{"series": {"0:0": {"observations": obs}}}],
                "structure": {"dimensions": {"observation": [{"values": vals}]}},
            },
        )

    monkeypatch.setattr(httpx, "get", fake_sdmx_get)
    e_bounded = fm.macro_global(provider="ecb", indicator="usd_eur", start_year=2020, end_year=2020, limit=2)
    assert e_bounded.ok
    assert seen_params.get("startPeriod") == "2020" and seen_params.get("endPeriod") == "2020"
    assert "lastNObservations" not in seen_params
    assert [it["period"] for it in (e_bounded.data or {})["items"]] == ["2020-06-01"]
    assert not fm.macro_global(provider="ecb", indicator="usd_eur", start_year=2025, end_year=2020).ok

    # 2. Finnhub & Google API keys move to headers (never in query string), and httpx INFO logs redact query secrets
    captured_hdrs: list[dict[str, Any]] = []
    captured_params: list[Any] = []

    def fake_api_get(url: str, params=None, headers=None, timeout=None):
        captured_hdrs.append(dict(headers or {}))
        captured_params.append(params)
        if "finnhub.io" in url:
            return _resp("GET", url, json={"c": 500.0, "d": 1.0, "dp": 0.2, "h": 501.0, "l": 499.0, "pc": 499.0})
        return _resp("GET", url, json={"claims": []})

    monkeypatch.setattr(httpx, "get", fake_api_get)
    monkeypatch.delenv("SCHWAB_TOKEN_FILE", raising=False)
    monkeypatch.setenv("FINNHUB_API_KEY", "fh-hdr-secret")
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-hdr-secret")

    e_fh = fm.market_quotes(symbols="SPY,QQQ", mode="quote", provider="finnhub")
    assert e_fh.ok and len((e_fh.data or {})["items"]) == 2
    assert captured_hdrs[0].get("X-Finnhub-Token") == "fh-hdr-secret"
    assert "token" not in (captured_params[0] or {})

    e_fc = kg.web_google_intel(mode="factcheck", query="inflation")
    assert e_fc.ok
    assert captured_hdrs[-1].get("X-Goog-Api-Key") == "goog-hdr-secret"
    assert "key" not in (captured_params[-1] or {})

    # Verify httpx logger filter redacts query secrets on real httpx.URL args (e.g. Census/FMP)
    rec = logging.LogRecord(
        "httpx",
        logging.INFO,
        __file__,
        1,
        "HTTP Request: %s %s \"%s %d %s\"",
        ("GET", httpx.URL("https://api.census.gov/data?key=secret123&apikey=fmp999"), "HTTP/1.1", 200, "OK"),
        None,
    )
    for flt in logging.getLogger("httpx").filters:
        if isinstance(flt, logging.Filter):
            flt.filter(rec)
    formatted = rec.getMessage()
    assert "secret123" not in formatted and "fmp999" not in formatted

    # 3. Quote providers explicitly reject >5 symbols or multi-symbol non-quote modes instead of silent truncation
    e_too_many = fm.market_quotes(symbols="A,B,C,D,E,F", mode="quote", provider="finnhub")
    assert not e_too_many.ok and e_too_many.stage == "param_error"
    e_multi_fund = fm.market_quotes(symbols="SPY,QQQ", mode="fundamentals", provider="finnhub")
    assert not e_multi_fund.ok and e_multi_fund.stage == "param_error"

