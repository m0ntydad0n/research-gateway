"""Opt-in $0 live endpoint contract smoke suite (run with: pytest -m live)."""
from __future__ import annotations

import pytest

from rgw.adapters.tier1.company_finance import jobs_ats_board, macro_fred, sec_company_filings
from rgw.adapters.tier1.feeds_ai import ai_huggingface, web_feed_read
from rgw.adapters.tier1.gov_public import (
    gov_ecfr,
    gov_federal_register,
    gov_usaspending,
    macro_bls,
    macro_treasury_fiscal,
    org_nonprofit_990,
)
from rgw.adapters.tier1.tech_security import (
    github_repo_intel,
    intel_domain_rdap_dns_ct,
    registry_package,
    security_cve_osv_kev,
)

pytestmark = pytest.mark.live


def test_live_github_renamed_repo_301():
    env = github_repo_intel("Fallenbagel/jellyseerr")
    assert env.ok, env.error
    assert env.data["full_name"].lower() == "seerr-team/seerr"


def test_live_registry_go_and_homebrew():
    e_go = registry_package("go", "github.com/spf13/cobra")
    assert e_go.ok and e_go.data["version"], e_go.error
    e_brew = registry_package("homebrew", "ffmpeg")
    assert e_brew.ok and e_brew.data["version"], e_brew.error


def test_live_cisa_kev_catalog():
    env = security_cve_osv_kev("Microsoft", kev_only=True, limit=3)
    assert env.ok and env.stage == "cisa_kev" and env.data["count"] >= 1, env.error


def test_live_huggingface_models():
    env = ai_huggingface("whisper", kind="models", limit=3)
    assert env.ok and env.data["count"] >= 1, env.error


def test_live_web_feed_read_youtube_atom():
    env = web_feed_read("https://www.youtube.com/feeds/videos.xml?channel_id=UC_x5XG1OV2P6uZZ5FSM9Ttw", limit=3)
    assert env.ok and env.stage == "feed_atom" and env.data["count"] >= 1, env.error
    assert env.data["items"][0].get("video_id")


def test_live_smartrecruiters_and_fred_preset():
    e_ats = jobs_ats_board("smartrecruiters", "BoschGroup", limit=3)
    assert e_ats.ok and e_ats.data["total_open"] >= 1, e_ats.error
    e_fred = macro_fred("10y", limit=3)
    assert e_fred.ok and e_fred.data["series_id"] == "DGS10" and e_fred.data["latest"], e_fred.error


def test_live_domain_tranco_rank():
    env = intel_domain_rdap_dns_ct("github.com", include_ct=False, include_tranco=True)
    assert env.ok and isinstance(env.data.get("tranco_rank"), int) and env.data["tranco_rank"] > 0


def test_live_sec_ticker_exchange_lookup():
    env = sec_company_filings("AAPL", mode="lookup", limit=3)
    assert env.ok and env.stage == "sec_tickers_exchange" and env.data["items"][0]["ticker"] == "AAPL", env.error
    assert env.data["items"][0]["exchange"]


def test_live_gov_federal_register():
    env = gov_federal_register("trucking", agency="federal-motor-carrier-safety-administration", limit=2)
    assert env.ok and env.data["count"] >= 1, env.error


def test_live_gov_ecfr_section():
    env = gov_ecfr(title=49, section="395.3")
    assert env.ok and env.stage == "ecfr_section" and "395.3" in env.markdown, env.error


def test_live_gov_usaspending():
    env = gov_usaspending("cloud", award_type="contracts", limit=2)
    assert env.ok and env.data["count"] >= 1, env.error


def test_live_org_nonprofit_990():
    env = org_nonprofit_990(ein="530196605", limit=2)
    assert env.ok and env.stage == "propublica_990_org" and len(env.data["filings"]) >= 1, env.error


def test_live_macro_bls():
    env = macro_bls("CPI,UNEMPLOYMENT", start_year=2025, end_year=2026, limit=3)
    assert env.ok and env.data["series_count"] == 2 and env.data["series"][0]["latest"], env.error


def test_live_macro_treasury_fiscal():
    env = macro_treasury_fiscal("debt", limit=2)
    assert env.ok and env.data["count"] >= 1 and env.data["rows"][0].get("tot_pub_debt_out_amt"), env.error
