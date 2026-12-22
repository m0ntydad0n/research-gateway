"""Unified Research Gateway operations layer (shared by CLI, Daemon, and MCP)."""
from __future__ import annotations

import inspect
import json
import math
import os
import pathlib
import uuid
from functools import partial
from typing import Any, Callable, Literal

import httpx

from rgw.adapters.search_providers import (
    PaymentRequiredError,
    load_env_key,
    search_brave,
    search_exa,
    search_serper,
)
from rgw.adapters.searxng import search_searxng
from rgw.adapters.tier1.academic import (
    research_arxiv,
    research_crossref,
    research_openalex,
    research_pubmed,
    research_wikipedia,
)
from rgw.adapters.tier1.community_media import (
    forum_discourse,
    media_podcasts,
)
from rgw.adapters.tier1.company_finance import (
    jobs_ats_board,
    kyb_gleif_lei,
    macro_fred,
    sec_company_filings,
    sec_form4_insiders,
    sec_full_text_search,
    sec_xbrl_facts,
)
from rgw.adapters.tier1.feeds_ai import (
    ai_huggingface,
    web_feed_read,
)
from rgw.adapters.tier1.free_academia_ext import (
    gov_nsf_awards,
    research_datacite,
    research_preprints,
    research_tech_reports,
)
from rgw.adapters.tier1.finance_macro import (
    crypto_coingecko,
    finance_regulators,
    macro_global,
    market_quotes,
)
from rgw.adapters.tier1.gov_public import (
    gov_ecfr,
    gov_federal_register,
    gov_usaspending,
    macro_bls,
    macro_treasury_fiscal,
    org_nonprofit_990,
)
from rgw.adapters.tier1.health_legal import (
    gov_census_legal,
    health_fda_trials,
)
from rgw.adapters.tier1.knowledge_google import (
    books_openlibrary,
    research_wikidata,
    web_google_intel,
)
from rgw.adapters.tier1.news_social import (
    crypto_defillama,
    news_gdelt,
    prediction_polymarket,
    social_bluesky,
    social_reddit_public,
    social_youtube_transcript,
    web_wayback_cdx,
)
from rgw.adapters.tier1.qa_stackexchange import qa_stackexchange
from rgw.adapters.tier1.social_extended import (
    social_reddit_search,
    social_reddit_thread,
    social_youtube_channel,
    social_youtube_search,
    social_youtube_video,
)
from rgw.adapters.tier1.tech_security import (
    github_issues_prs,
    github_repo_intel,
    github_search,
    hn_search,
    intel_domain_rdap_dns_ct,
    registry_package,
    security_cve_osv_kev,
    web_docs_scan,
)
from rgw.adapters.tier2.agentapigate import agentapigate_call
from rgw.adapters.tier2.twitterapi_io import (
    x_article,
    x_tweet_search,
    x_tweet_thread,
    x_user_info,
)
from rgw.core.cache import CacheStore, make_cache_key
from rgw.core.coverage import annotate_envelope_coverage, compute_route_dispositions
from rgw.core.doc_resolver import resolve_free_academic_work
from rgw.core.ledger import BudgetExceededError, ProviderCircuitOpenError, SpendLedger
from rgw.core.ledger_bridge import register_envelope_to_ledger, resolve_rgw_ledger_path
from rgw.core.models import Envelope, Quote, SourceSpec, estimate_tokens
from rgw.core.source_tiers import annotate_envelope_tiers
from rgw.extract.pipeline import extract_url
from rgw.fusion.dossiers import (
    run_grant_exception_dossier,
    run_lender_exception_dossier,
)
from rgw.fusion.macro_issuers import recipe_macro_issuers
from rgw.recipes.workflows import (
    recipe_academic_scan,
    recipe_company_dossier,
    recipe_expert_scan,
    recipe_read_urls,
    recipe_topic_sweep,
)

DEFAULT_COMPACT_MAX_CHARS = 5_400  # ~1,350-1,420 tokens incl. footer (<1,500 token default gate)


def _is_preflight_unbilled_error(env: Envelope) -> bool:
    """True only when a Tier-2 call failed before any billable upstream request was received.

    ``connect_error`` is set by paid adapters on httpx.ConnectError/ConnectTimeout: the TCP/TLS
    connection never opened, so the provider cannot have billed it. Every other failure keeps its
    reservation (fail-closed) because the provider may have billed it.
    """
    if env.stage in ("param_error", "config_error", "connect_error"):
        return True
    err = (env.error or "").lower()
    return "not configured" in err or err.startswith("unsupported ")

SOURCES: dict[str, SourceSpec] = {
    # --- Pack: web (7) ---
    "search.searxng": SourceSpec(
        id="search.searxng",
        pack="web",
        tier="tier1_free",
        provider="searxng_local",
        summary="Self-hosted SearXNG metasearch ($0/call; degrades if Google suspends IP)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "limit": "int=10", "categories": "str=general", "time_range": "str|None"},
    ),
    "search.exa": SourceSpec(
        id="search.exa",
        pack="web",
        tier="tier2_paid",
        provider="exa",
        summary="Exa AI search with inline highlights + category/domain/date filters ($4/1k Lite)",
        estimated_cost_usd=0.004,
        default_ttl_s=3600,
        params_schema={
            "query": "str",
            "limit": "int=10",
            "search_type": "lite|auto",
            "include_highlights": "bool=True",
            "category": "company|publication|news|personal site|financial report|people|None",
            "include_domains": "list[str]|None",
            "exclude_domains": "list[str]|None",
            "start_published_date": "YYYY-MM-DD|None",
        },
    ),
    "search.brave": SourceSpec(
        id="search.brave",
        pack="web",
        tier="tier2_paid",
        provider="brave",
        summary="Brave Search API independent index (web, news, llm_context; $5/1k; ephemeral ttl=0 per ToS)",
        estimated_cost_usd=0.005,
        default_ttl_s=0,
        params_schema={"query": "str", "limit": "int=10", "freshness": "str|None", "vertical": "web|news|llm_context"},
    ),
    "search.serper": SourceSpec(
        id="search.serper",
        pack="web",
        tier="tier2_paid",
        provider="serper",
        summary="Serper Google multi-vertical SERP (search, places, maps, reviews, shopping, news, patents, scholar, autocomplete; $0.001-$0.003/call)",
        estimated_cost_usd=0.001,
        default_ttl_s=3600,
        params_schema={
            "query": "str",
            "limit": "int=10",
            "vertical": "search|places|maps|reviews|shopping|news|patents|scholar|autocomplete",
            "gl": "us",
            "hl": "en",
            "tbs": "str|None",
            "location": "str|None",
            "cid": "str|None",
        },
    ),
    "web.read": SourceSpec(
        id="web.read",
        pack="web",
        tier="tier1_free",
        provider="local_extract",
        summary="SSRF-hardened 4-stage URL-to-Markdown extractor (edge Markdown, HTML, PDF/Office)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"url": "str", "max_chars": "int=24000"},
    ),
    "web.docs_scan": SourceSpec(
        id="web.docs_scan",
        pack="web",
        tier="tier1_free",
        provider="local_extract",
        summary="llms.txt + sitemap.xml + same-origin HTML docs scanner extracting top matching pages ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"url": "str", "query": "str", "max_pages": "int=5", "allow_subdomains": "bool=True",
                       "max_chars_per_page": "int=3200"},
    ),
    "web.feed_read": SourceSpec(
        id="web.feed_read",
        pack="web",
        tier="tier1_free",
        provider="local_extract",
        summary="SSRF-hardened RSS/Atom/Podcast/Substack/YouTube-channel XML feed reader with link discovery ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"url": "str", "limit": "int=15", "discover": "bool=True"},
    ),
    "web.google_intel": SourceSpec(
        id="web.google_intel",
        pack="web",
        tier="tier1_free",
        provider="google_apis",
        summary="Google APIs: PageSpeed Insights, CrUX Core Web Vitals, Fact Check, Knowledge Graph, Books ($0; optional GOOGLE_API_KEY)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={
            "mode": "pagespeed|crux|factcheck|kg|books",
            "url": "str='' (required for pagespeed/crux)",
            "query": "str='' (required for factcheck/kg/books)",
            "strategy": "mobile|desktop",
            "limit": "int=8",
        },
    ),
    # --- Pack: company (9, Tier 1 $0) ---
    "sec.company_filings": SourceSpec(
        id="sec.company_filings",
        pack="company",
        tier="tier1_free",
        provider="sec_edgar",
        summary="SEC EDGAR filings list (10-K, 10-Q, 8-K, DEF 14A) or fast ticker/CIK/exchange lookup (mode=lookup) ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ticker_or_cik": "str", "form": "str|None", "limit": "int=10", "mode": "str=filings|lookup"},
    ),
    "sec.xbrl_facts": SourceSpec(
        id="sec.xbrl_facts",
        pack="company",
        tier="tier1_free",
        provider="sec_edgar",
        summary="SEC EDGAR XBRL financial statements summary via edgartools ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"ticker_or_cik": "str"},
    ),
    "sec.form4_insiders": SourceSpec(
        id="sec.form4_insiders",
        pack="company",
        tier="tier1_free",
        provider="sec_edgar",
        summary="SEC EDGAR Form 4 insider trading filings via edgartools ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ticker_or_cik": "str", "limit": "int=10"},
    ),
    "sec.full_text_search": SourceSpec(
        id="sec.full_text_search",
        pack="company",
        tier="tier1_free",
        provider="sec_edgar",
        summary="SEC EDGAR EFTS full-text search across all filings with optional full submission span check ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "forms": "str|None", "limit": "int=10", "fetch_full_text": "bool=False", "max_fetch": "int=3"},
    ),
    "kyb.gleif_lei": SourceSpec(
        id="kyb.gleif_lei",
        pack="company",
        tier="tier1_free",
        provider="gleif",
        summary="GLEIF Legal Entity Identifier (LEI) search, exact-LEI detail & Level 2 accounting-consolidation relationships ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={
            "query": "str=''",
            "lei": "str|None (exact 20-char LEI)",
            "include_relationships": "bool=False",
            "limit": "int=5",
        },
    ),
    "macro.fred": SourceSpec(
        id="macro.fred",
        pack="company",
        tier="tier1_free",
        provider="fred",
        summary="FRED St. Louis Fed macroeconomic CSV time series with presets & date filters ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"series_id": "str (or preset: 10y|vix|sp500|cpi|unemployment|fedfunds|diesel|housing)", "limit": "int=24", "start_date": "YYYY-MM-DD|None", "end_date": "YYYY-MM-DD|None"},
    ),
    "jobs.ats_board": SourceSpec(
        id="jobs.ats_board",
        pack="company",
        tier="tier1_free",
        provider="ats_public",
        summary="Public Greenhouse, Lever (US/EU), Ashby, and SmartRecruiters job board postings JSON with pagination metadata ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ats": "greenhouse|lever|ashby|smartrecruiters", "board_slug": "str", "query": "str|None", "limit": "int=25", "offset": "int=0"},
    ),
    "finance.regulators": SourceSpec(
        id="finance.regulators",
        pack="company",
        tier="tier1_free",
        provider="finance_regulators",
        summary="U.S. financial & market regulator data: FDIC BankFind/Call Reports, CFPB complaints, CFTC COT, FINRA OTC, OpenFIGI ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={
            "dataset": "fdic_institutions|fdic_financials|cfpb_complaints|cftc_cot|finra_otc|openfigi",
            "query": "str=''",
            "cert": "str='' (FDIC CERT)",
            "symbol": "str=''",
            "state": "str='' (2-letter US state)",
            "limit": "int=10",
        },
    ),
    "market.quotes": SourceSpec(
        id="market.quotes",
        pack="company",
        tier="tier1_free",
        provider="market_data",
        summary="Read-only stock/ETF quotes, OHLCV history, fundamentals & options via Schwab Market Data OAuth, Finnhub, or FMP ($0 with user creds)",
        estimated_cost_usd=0.0,
        default_ttl_s=60,
        params_schema={
            "symbols": "str (ticker or comma-separated tickers)",
            "mode": "quote|history|fundamentals|options",
            "provider": "auto|schwab|finnhub|fmp",
            "period_type": "day|month|year|ytd",
            "period": "int=1",
            "frequency_type": "minute|daily|weekly|monthly",
            "frequency": "int=1",
            "limit": "int=20",
        },
    ),
    # --- Pack: tech (10, Tier 1 $0) ---
    "intel.domain_rdap_dns_ct": SourceSpec(
        id="intel.domain_rdap_dns_ct",
        pack="tech",
        tier="tier1_free",
        provider="rdap_dns_ct",
        summary="Domain RDAP + DNS + crt.sh CT subdomains + Tranco Top-1M rank ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"domain": "str", "include_ct": "bool=True", "include_tranco": "bool=True"},
    ),
    "github.repo_intel": SourceSpec(
        id="github.repo_intel",
        pack="tech",
        tier="tier1_free",
        provider="github",
        summary="GitHub repository stats, license, topics, and latest releases ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"repo": "owner/repo"},
    ),
    "github.search": SourceSpec(
        id="github.search",
        pack="tech",
        tier="tier1_free",
        provider="github",
        summary="GitHub repositories, code, or users search ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "sort": "stars|updated|followers|repositories|joined", "limit": "int=10", "scope": "repositories|code|users"},
    ),
    "github.issues_prs": SourceSpec(
        id="github.issues_prs",
        pack="tech",
        tier="tier1_free",
        provider="github",
        summary="GitHub issues & PRs with author_association tagging and trusted_only filter ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"repo": "owner/repo", "query": "str=''", "state": "all|open|closed", "kind": "all|issues|prs", "trusted_only": "bool=False", "limit": "int=15"},
    ),
    "hn.search": SourceSpec(
        id="hn.search",
        pack="tech",
        tier="tier1_free",
        provider="hn_algolia",
        summary="Hacker News Algolia story, Show HN, Ask HN, or comment search ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "limit": "int=10", "tags": "story|show_hn|ask_hn|comment"},
    ),
    "qa.stackexchange": SourceSpec(
        id="qa.stackexchange",
        pack="tech",
        tier="tier1_free",
        provider="stackexchange",
        summary="Stack Exchange v2.3 vote-ranked Q&A & tag top answerers across 180+ sites ($0; optional STACKEXCHANGE_KEY)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={
            "site": "str='stackoverflow' (ux|datascience|stats|gis|diy|woodworking|...)",
            "mode": "questions|top_answerers",
            "query": "str=''",
            "tag": "str='' (required for top_answerers)",
            "period": "all_time|month",
            "sort": "votes|relevance|activity|creation",
            "limit": "int=10",
        },
    ),
    "registry.package": SourceSpec(
        id="registry.package",
        pack="tech",
        tier="tier1_free",
        provider="pkg_registry",
        summary="Package version/license lookup: PyPI, npm, Crates, Homebrew, and deps.dev (Go/Maven/RubyGems/NuGet) ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ecosystem": "pypi|npm|crates|go|maven|rubygems|nuget|homebrew|cask", "name": "str"},
    ),
    "security.cve_osv_kev": SourceSpec(
        id="security.cve_osv_kev",
        pack="tech",
        tier="tier1_free",
        provider="osv_nvd",
        summary="OSV.dev package vulns, NVD CVE 2.0, and CISA KEV catalog enrichment/search ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"query": "str (pkg, CVE-ID, or keyword)", "ecosystem": "PyPI|npm|crates.io|None", "limit": "int=10", "kev_only": "bool=False"},
    ),
    "ai.huggingface": SourceSpec(
        id="ai.huggingface",
        pack="tech",
        tier="tier1_free",
        provider="huggingface",
        summary="Hugging Face Hub models, datasets, spaces, daily papers, and revision-pinned README card license checks ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"query": "str=''", "kind": "models|datasets|spaces|papers", "limit": "int=10", "sort": "downloads|likes|lastModified", "repo_id": "str|None", "revision": "str|None"},
    ),
    "forum.discourse": SourceSpec(
        id="forum.discourse",
        pack="tech",
        tier="tier1_free",
        provider="discourse",
        summary="SSRF-hardened generic Discourse practitioner forum search, thread reader & latest topics across any public Discourse host ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={
            "forum": "str=rust (preset: rust|python|pytorch|openai|huggingface|cloudflare|homeassistant|obsidian|kubernetes|blender|julia|grafana|discourse or hostname)",
            "mode": "search|topic|latest",
            "query": "str=''",
            "topic_id": "int|None",
            "limit": "int=10",
        },
    ),
    # --- Pack: academic (7, Tier 1 $0) ---
    "research.openalex": SourceSpec(
        id="research.openalex",
        pack="academic",
        tier="tier1_free",
        provider="openalex",
        summary="OpenAlex exact DOI or search for works/authors with OA locations, grants & retractions ($0; optional OPENALEX_API_KEY)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str=''", "doi": "str|None", "limit": "int=8", "entity": "works|authors"},
    ),
    "research.arxiv": SourceSpec(
        id="research.arxiv",
        pack="academic",
        tier="tier1_free",
        provider="arxiv",
        summary="arXiv Atom API paper search & abstracts ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"query": "str", "limit": "int=8"},
    ),
    "research.pubmed": SourceSpec(
        id="research.pubmed",
        pack="academic",
        tier="tier1_free",
        provider="pubmed",
        summary="NCBI PubMed search & exact PMID/PMCID retrieval with PMC Cloud S3 / Europe PMC full text, grants & structural license ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str=''", "pmid": "str|None", "pmcid": "str|None", "limit": "int=8", "full_body": "bool=False", "xml_fallback": "bool=False"},
    ),
    "research.crossref": SourceSpec(
        id="research.crossref",
        pack="academic",
        tier="tier1_free",
        provider="crossref",
        summary="Crossref exact DOI lookup or search with work types, relations, funders, retractions & license/content links ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str=''", "doi": "str|None", "limit": "int=8"},
    ),
    "research.wikipedia": SourceSpec(
        id="research.wikipedia",
        pack="academic",
        tier="tier1_free",
        provider="wikipedia",
        summary="Wikipedia REST v1 summary & opensearch lookup ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"topic": "str"},
    ),
    "research.wikidata": SourceSpec(
        id="research.wikidata",
        pack="academic",
        tier="tier1_free",
        provider="wikidata",
        summary="Wikidata structured knowledge graph search & entity claims/IDs (LEI, CIK, ticker, ORCID, GitHub, official URL) ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str=''", "mode": "search|entity", "qid": "str='' (e.g. Q7624104)", "limit": "int=8"},
    ),
    "books.openlibrary": SourceSpec(
        id="books.openlibrary",
        pack="academic",
        tier="tier1_free",
        provider="openlibrary",
        summary="Open Library public book & author catalog search for canonical domain literature ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str", "mode": "search|authors", "limit": "int=10"},
    ),
    "research.datacite": SourceSpec(
        id="research.datacite",
        pack="academic",
        tier="tier1_free",
        provider="datacite",
        summary="DataCite exact DOI & dataset search preserving typed relatedIdentifiers (IsCitedBy), rights, and repository download gates ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"doi": "str|None", "query": "str=''", "resource_type": "str='dataset'", "limit": "int=5"},
    ),
    "research.tech_reports": SourceSpec(
        id="research.tech_reports",
        pack="academic",
        tier="tier1_free",
        provider="osti_ntrs",
        summary="DOE OSTI.gov & NASA NTRS technical reports with DOE contract dedup, report-vs-slides separation, missing-file & OCR flags ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"provider": "osti|ntrs", "query": "str=''", "osti_id": "str|None", "limit": "int=5"},
    ),
    "research.preprints": SourceSpec(
        id="research.preprints",
        pack="academic",
        tier="tier1_free",
        provider="osf_hal",
        summary="OSF Preprints (SocArXiv/PsyArXiv/MetaArXiv/EarthArXiv) & HAL open archive with primary_file/fileMain_s, withdrawal & deposit-vs-CC flags ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"provider": "osf|hal", "osf_provider": "str='socarxiv'", "query": "str=''", "limit": "int=5"},
    ),
    # --- Pack: news (14, Tier 1 $0) ---
    "web.wayback_cdx": SourceSpec(
        id="web.wayback_cdx",
        pack="news",
        tier="tier1_free",
        provider="wayback",
        summary="Internet Archive Wayback Machine CDX historical snapshots ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"url": "str", "limit": "int=15", "from_year": "str|None"},
    ),
    "news.gdelt": SourceSpec(
        id="news.gdelt",
        pack="news",
        tier="tier1_free",
        provider="gdelt",
        summary="GDELT 2.0 Global News Doc API ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "limit": "int=10", "timespan": "30d"},
    ),
    "social.youtube_transcript": SourceSpec(
        id="social.youtube_transcript",
        pack="news",
        tier="tier1_free",
        provider="youtube",
        summary="YouTube video timestamped transcript extraction ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"video": "video_id_or_url", "lang": "en", "max_chars": "int=20000"},
    ),
    "social.youtube_channel": SourceSpec(
        id="social.youtube_channel",
        pack="news",
        tier="tier1_free",
        provider="youtube",
        summary="YouTube channel upload listing (videos/shorts/streams) via InnerTube ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"handle": "str", "tab": "videos|shorts|streams", "limit": "int=20", "max_pages": "int=5"},
    ),
    "social.youtube_video": SourceSpec(
        id="social.youtube_video",
        pack="news",
        tier="tier1_free",
        provider="youtube",
        summary="YouTube exact video metadata (views, likes, length, publish date) ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"video": "video_id_or_url"},
    ),
    "social.youtube_search": SourceSpec(
        id="social.youtube_search",
        pack="news",
        tier="tier1_free",
        provider="youtube",
        summary="YouTube keyword search via public results InnerTube JSON ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "limit": "int=10"},
    ),
    "social.reddit_public": SourceSpec(
        id="social.reddit_public",
        pack="news",
        tier="tier1_free",
        provider="reddit_archive",
        summary="Reddit public archive search via PullPush with Arctic Shift 429 fallback ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "subreddit": "str|None", "limit": "int=10"},
    ),
    "social.reddit_search": SourceSpec(
        id="social.reddit_search",
        pack="news",
        tier="tier1_free",
        provider="reddit_oauth",
        summary="Read-only Reddit OAuth2 search/subreddit listing with Arctic Shift archive fallback ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str=", "subreddit": "str|None", "sort": "relevance|hot|new|top|rising", "time_filter": "all|hour|day|week|month|year", "limit": "int=15"},
    ),
    "social.reddit_thread": SourceSpec(
        id="social.reddit_thread",
        pack="news",
        tier="tier1_free",
        provider="reddit_oauth",
        summary="Read-only Reddit post + comment tree via OAuth2 with Arctic Shift archive fallback ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"post": "post_id_or_url", "comment_limit": "int=30", "sort": "top|best|new|controversial"},
    ),
    "social.bluesky": SourceSpec(
        id="social.bluesky",
        pack="news",
        tier="tier1_free",
        provider="bluesky",
        summary="Bluesky AT Protocol public AppView post search ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "limit": "int=10"},
    ),
    "crypto.defillama": SourceSpec(
        id="crypto.defillama",
        pack="news",
        tier="tier1_free",
        provider="defillama",
        summary="DefiLlama DeFi protocol TVL & chains lookup ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "limit": "int=10"},
    ),
    "prediction.polymarket": SourceSpec(
        id="prediction.polymarket",
        pack="news",
        tier="tier1_free",
        provider="polymarket",
        summary="Polymarket Gamma active prediction markets & odds ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=600,
        params_schema={"query": "str", "limit": "int=10"},
    ),
    "crypto.coingecko": SourceSpec(
        id="crypto.coingecko",
        pack="news",
        tier="tier1_free",
        provider="coingecko",
        summary="CoinGecko spot crypto prices, 24h change, market cap & coin search ($0; optional COINGECKO_API_KEY)",
        estimated_cost_usd=0.0,
        default_ttl_s=300,
        params_schema={"query": "str=bitcoin,ethereum (comma-separated coin IDs, 'top', or search term)", "mode": "markets|search", "vs_currency": "str=usd", "limit": "int=10"},
    ),
    "media.podcasts": SourceSpec(
        id="media.podcasts",
        pack="news",
        tier="tier1_free",
        provider="itunes_podcasts",
        summary="Apple iTunes Podcast show & episode discovery returning direct RSS feedUrl values for web.feed_read ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"query": "str", "mode": "shows|episodes", "limit": "int=10"},
    ),
    # --- Pack: gov (9, Tier 1 $0 Government, Regulatory, Macro, Health & Legal) ---
    "gov.federal_register": SourceSpec(
        id="gov.federal_register",
        pack="gov",
        tier="tier1_free",
        provider="federal_register",
        summary="Federal Register API v1 rules, notices, executive orders, and document details ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={
            "query": "str=''",
            "agency": "str|None (slug e.g. federal-motor-carrier-safety-administration)",
            "doc_type": "str|None (RULE|PRORULE|NOTICE|PRESDOCU)",
            "document_number": "str|None",
            "start_date": "str|None (YYYY-MM-DD)",
            "end_date": "str|None (YYYY-MM-DD)",
            "limit": "int=10",
        },
    ),
    "gov.ecfr": SourceSpec(
        id="gov.ecfr",
        pack="gov",
        tier="tier1_free",
        provider="ecfr",
        summary="eCFR API v1 Code of Federal Regulations titles, search, and exact section XML read ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={
            "query": "str=''",
            "title": "int|None (1..50)",
            "section": "str|None (e.g. 395.3)",
            "part": "str|None",
            "agency_slug": "str|None",
            "date": "str|None (YYYY-MM-DD)",
            "mode": "str=auto|search|section|titles",
            "limit": "int=10",
        },
    ),
    "gov.usaspending": SourceSpec(
        id="gov.usaspending",
        pack="gov",
        tier="tier1_free",
        provider="usaspending",
        summary="USAspending API v2 federal contracts, grants, loans, and awards search ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={
            "query": "str=''",
            "recipient": "str|None",
            "agency": "str|None",
            "award_type": "str=contracts|grants|loans|direct_payments|idvs|other",
            "start_date": "str|None (YYYY-MM-DD)",
            "end_date": "str|None (YYYY-MM-DD)",
            "limit": "int=10",
        },
    ),
    "org.nonprofit_990": SourceSpec(
        id="org.nonprofit_990",
        pack="gov",
        tier="tier1_free",
        provider="propublica_nonprofits",
        summary="ProPublica Nonprofit Explorer v2 IRS Form 990 org search and financial filings ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={
            "query": "str=''",
            "ein": "str|None (9-digit EIN)",
            "state": "str|None (2-letter US state)",
            "ntee": "int|None",
            "limit": "int=10",
        },
    ),
    "macro.bls": SourceSpec(
        id="macro.bls",
        pack="gov",
        tier="tier1_free",
        provider="bls",
        summary="BLS Public Data API v1/v2 timeseries (CPI/OEWS/JOLTS & SOC wages) plus QCEW local area/industry CSV slices ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={
            "dataset": "str=timeseries|qcew",
            "series_id": "str=CPI (or CPI_CORE|UNEMPLOYMENT|PAYROLLS|HOURLY_EARNINGS|JOLTS_OPENINGS|TRUCK_DRIVERS_WAGE|SOFTWARE_DEVS_WAGE or raw ID)",
            "start_year": "int|None",
            "end_year": "int|None",
            "soc": "str|None (6-digit OEWS SOC e.g. 53-3032)",
            "oews_metric": "str=annual_mean|hourly_mean|annual_median|hourly_median|employment",
            "area_fips": "str|None (QCEW e.g. 06073)",
            "industry_code": "str|None (QCEW NAICS e.g. 484)",
            "own_code": "str|None (QCEW 0..9; 5=Private)",
            "size_code": "str|None (QCEW 0..9)",
            "year": "int|None (QCEW year)",
            "quarter": "str|None (QCEW 1|2|3|4)",
            "limit": "int=24",
        },
    ),
    "macro.treasury_fiscal": SourceSpec(
        id="macro.treasury_fiscal",
        pack="gov",
        tier="tier1_free",
        provider="treasury_fiscal",
        summary="U.S. Treasury Fiscal Data v2: debt to the penny, avg interest rates, TGA cash balance, auctions, MTS ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={
            "dataset": "str=debt|rates|tga|auctions|mts (or relative v1/v2 endpoint)",
            "start_date": "str|None (YYYY-MM-DD)",
            "end_date": "str|None (YYYY-MM-DD)",
            "filter_expr": "str|None",
            "sort": "str|None",
            "limit": "int=10",
        },
    ),
    "macro.global": SourceSpec(
        id="macro.global",
        pack="gov",
        tier="tier1_free",
        provider="macro_global",
        summary="Global macroeconomic & FX primary data: World Bank v2, IMF DataMapper, ECB/BIS/OECD SDMX, Frankfurter FX ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={
            "provider": "worldbank|imf|ecb|bis|oecd|fx",
            "indicator": "str=gdp (preset or raw indicator/SDMX series)",
            "country": "str=USA (ISO3 for worldbank/imf)",
            "start_year": "int|None",
            "end_year": "int|None",
            "base": "str=USD (for fx)",
            "symbols": "str='' (comma-separated 3-letter currencies for fx)",
            "limit": "int=12",
        },
    ),
    "health.fda_trials": SourceSpec(
        id="health.fda_trials",
        pack="gov",
        tier="tier1_free",
        provider="fda_clinicaltrials",
        summary="ClinicalTrials.gov API v2 studies & openFDA drug recalls, adverse events, and labels ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={
            "query": "str=''",
            "dataset": "clinical_trials|openfda_recalls|openfda_events|openfda_labels",
            "status": "str='' (e.g. RECRUITING|COMPLETED)",
            "limit": "int=10",
        },
    ),
    "gov.census_legal": SourceSpec(
        id="gov.census_legal",
        pack="gov",
        tier="tier1_free",
        provider="census_legal",
        summary="U.S. Census Bureau ACS, CourtListener v4 case law/dockets, and UK Companies House registry ($0 with optional free keys)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={
            "dataset": "courtlistener|census_acs|uk_companies_house",
            "query": "str=''",
            "year": "int=2023",
            "variables": "str=NAME,B19013_001E",
            "geography": "str=state:*",
            "acs": "acs5|acs1",
            "limit": "int=10",
        },
    ),
    "gov.nsf_awards": SourceSpec(
        id="gov.nsf_awards",
        pack="gov",
        tier="tier1_free",
        provider="nsf_awards",
        summary="NSF Awards exact lookup + USAspending FAIN & UEI crosswalk with future-period no-spending guard ($0 no-key)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"award_id": "str", "usaspending_generated_id": "str|None", "verify_usaspending": "bool=True"},
    ),
    # --- Pack: x (4, Tier 2 Paid via TwitterAPI.io) ---
    "x.tweet.search": SourceSpec(
        id="x.tweet.search",
        pack="x",
        tier="tier2_paid",
        provider="twitterapi_io",
        summary="X/Twitter advanced search via TwitterAPI.io ($0.00015/tweet, ~$0.003/20)",
        estimated_cost_usd=0.003,
        default_ttl_s=1800,
        params_schema={"query": "str", "query_type": "Top|Latest", "limit": "int=20"},
    ),
    "x.user.info": SourceSpec(
        id="x.user.info",
        pack="x",
        tier="tier2_paid",
        provider="twitterapi_io",
        summary="X/Twitter profile metadata via TwitterAPI.io ($0.00018/profile)",
        estimated_cost_usd=0.00018,
        default_ttl_s=86400,
        params_schema={"username": "str"},
    ),
    "x.tweet.thread": SourceSpec(
        id="x.tweet.thread",
        pack="x",
        tier="tier2_paid",
        provider="twitterapi_io",
        summary="X/Twitter thread context via TwitterAPI.io ($0.00015/tweet)",
        estimated_cost_usd=0.003,
        default_ttl_s=3600,
        params_schema={"tweet_id": "str"},
    ),
    "x.article": SourceSpec(
        id="x.article",
        pack="x",
        tier="tier2_paid",
        provider="twitterapi_io",
        summary="X/Twitter long-form article extraction via TwitterAPI.io ($0.001/call)",
        estimated_cost_usd=0.001,
        default_ttl_s=86400,
        params_schema={"tweet_id": "str"},
    ),
    # --- Pack: paid_fallback (1, Optional AgentAPIGate) ---
    "agentapigate.call": SourceSpec(
        id="agentapigate.call",
        pack="paid_fallback",
        tier="tier2_paid",
        provider="agentapigate",
        summary="Optional AgentAPIGate fallback for hard anti-bot endpoints (requires AGENTAPIGATE_API_KEY)",
        estimated_cost_usd=0.002,
        default_ttl_s=3600,
        params_schema={"endpoint_path": "str", "params": "dict|None", "max_cost_usd": "float=0.01"},
    ),
}

ADAPTER_HANDLERS: dict[str, Callable[..., Envelope]] = {
    "sec.company_filings": sec_company_filings,
    "sec.xbrl_facts": sec_xbrl_facts,
    "sec.form4_insiders": sec_form4_insiders,
    "sec.full_text_search": sec_full_text_search,
    "kyb.gleif_lei": kyb_gleif_lei,
    "macro.fred": macro_fred,
    "jobs.ats_board": jobs_ats_board,
    "web.docs_scan": web_docs_scan,
    "web.feed_read": web_feed_read,
    "intel.domain_rdap_dns_ct": intel_domain_rdap_dns_ct,
    "github.repo_intel": github_repo_intel,
    "github.search": github_search,
    "github.issues_prs": github_issues_prs,
    "hn.search": hn_search,
    "qa.stackexchange": qa_stackexchange,
    "registry.package": registry_package,
    "security.cve_osv_kev": security_cve_osv_kev,
    "ai.huggingface": ai_huggingface,
    "research.openalex": research_openalex,
    "research.arxiv": research_arxiv,
    "research.pubmed": research_pubmed,
    "research.crossref": research_crossref,
    "research.wikipedia": research_wikipedia,
    "web.wayback_cdx": web_wayback_cdx,
    "news.gdelt": news_gdelt,
    "social.youtube_transcript": social_youtube_transcript,
    "social.youtube_channel": social_youtube_channel,
    "social.youtube_video": social_youtube_video,
    "social.youtube_search": social_youtube_search,
    "social.reddit_public": social_reddit_public,
    "social.reddit_search": social_reddit_search,
    "social.reddit_thread": social_reddit_thread,
    "social.bluesky": social_bluesky,
    "crypto.defillama": crypto_defillama,
    "prediction.polymarket": prediction_polymarket,
    "gov.federal_register": gov_federal_register,
    "gov.ecfr": gov_ecfr,
    "gov.usaspending": gov_usaspending,
    "org.nonprofit_990": org_nonprofit_990,
    "macro.bls": macro_bls,
    "macro.treasury_fiscal": macro_treasury_fiscal,
    "macro.global": macro_global,
    "finance.regulators": finance_regulators,
    "market.quotes": market_quotes,
    "crypto.coingecko": crypto_coingecko,
    "forum.discourse": forum_discourse,
    "media.podcasts": media_podcasts,
    "research.wikidata": research_wikidata,
    "books.openlibrary": books_openlibrary,
    "research.datacite": research_datacite,
    "research.tech_reports": research_tech_reports,
    "research.preprints": research_preprints,
    "web.google_intel": web_google_intel,
    "health.fda_trials": health_fda_trials,
    "gov.census_legal": gov_census_legal,
    "gov.nsf_awards": gov_nsf_awards,
    "x.tweet.search": x_tweet_search,
    "x.user.info": x_user_info,
    "x.tweet.thread": x_tweet_thread,
    "x.article": x_article,
    "agentapigate.call": agentapigate_call,
}

RECIPE_HANDLERS: dict[str, Callable[..., Envelope]] = {
    "company_dossier": recipe_company_dossier,
    "topic_sweep": recipe_topic_sweep,
    "read_urls": recipe_read_urls,
    "academic_scan": recipe_academic_scan,
    "expert_scan": recipe_expert_scan,
    "macro_issuers": recipe_macro_issuers,
    "lender_exception_queue": run_lender_exception_dossier,
    "grant_exception_queue": run_grant_exception_dossier,
}

RECIPES: dict[str, dict[str, Any]] = {
    "company_dossier": {
        "summary": "Parallel company profile: GLEIF + GitHub + HN + GDELT + optional RDAP/DNS, SEC EDGAR, ATS jobs, Exa",
        "params_schema": {"company": "str", "domain": "str|None", "ticker": "str|None", "ats": "str|None", "ats_slug": "str|None"},
    },
    "topic_sweep": {
        "summary": "Parallel web search + HN + Reddit RSS + GDELT + SSRF-hardened deep read of top N URLs",
        "params_schema": {"topic": "str", "read_top": "int=2"},
    },
    "read_urls": {
        "summary": "Parallel SSRF-hardened batch reader converting multiple URLs/PDFs to sanitized Markdown",
        "params_schema": {"urls": "list[str]", "max_chars": "int=8000"},
    },
    "academic_scan": {
        "summary": "Parallel literature scan across OpenAlex, arXiv, PubMed, and Crossref, or exact $0 work/rights resolution by doi/pmid/pmcid/arxiv_id ($0)",
        "params_schema": {"query": "str=''", "limit": "int=5", "doi": "str|None", "pmid": "str|None", "pmcid": "str|None", "arxiv_id": "str|None"},
    },
    "expert_scan": {
        "summary": "Human-expert & practitioner inspiration scan: personal sites, certified partner/teardown domain packs, Discourse forums, podcasts, YouTube channels, $0 deep reads & visual_handoff",
        "params_schema": {
            "topic": "str",
            "domain": "auto|design|engineering|dataviz|growth|product|trades|general",
            "mode": "craft|practitioners|both",
            "read_top": "int=3",
            "limit": "int=8",
            "include_feeds": "bool=False",
            "include_channels": "bool=False",
            "serper_fallback": "bool=False",
        },
    },
    "macro_issuers": {
        "summary": "$0 direct central-bank (FEDS/IFDP/regional Fed), BIS RDF, and World Bank OKR working papers with separated paper/appendix/workbook roles & xlsx sheet names",
        "params_schema": {"issuers": "str='feds,ifdp,bis,worldbank_okr'", "query": "str='inflation'", "limit": "int=5", "inspect_workbooks": "bool=True"},
    },
    "lender_exception_queue": {
        "summary": "Two-wave $0 HMDA/FDIC/GLEIF lender exemption coverage queue (dated Reg C threshold, Mini NAS screen, shifted-CERT control, live GLEIF verification, DuckDB cards)",
        "params_schema": {"report_year": "int=2024", "db_path": "str|None"},
    },
    "grant_exception_queue": {
        "summary": "Two-wave $0 Grant funding-family exception queue (USAspending without UEI inference + adjacent-year NIH RePORTER + PubMed/PMC XML spans, DuckDB cards)",
        "params_schema": {"org_name": "str='BROAD INSTITUTE, INC.'", "query": "str='Broad Institute'", "ein": "str='263428781'", "extra_cores": "str='U24HG006834'", "limit": "int=10", "resolve_pubmed": "bool=True", "db_path": "str|None"},
    },
}


class ParamError(ValueError):
    """Caller-supplied parameters do not fit the handler signature (reported as stage=param_error)."""


# Signature names that are wiring, not caller parameters; never advertised in error messages.
_INTERNAL_PARAMS = {"gw", "allow_paid", "no_cache", "run_id", "api_key", "client"}
_TRUE, _FALSE = {"true", "1", "yes", "on"}, {"false", "0", "no", "off"}


def _param_error(source: str, exc: Exception, tier: Literal["tier1_free", "tier2_paid"] = "tier1_free") -> Envelope:
    env = Envelope(ok=False, source=source, tier=tier, stage="param_error", error=str(exc)).finalize()
    return annotate_envelope_coverage(env, spec=SOURCES.get(source))


def _int_param(params: dict[str, Any], key: str, default: int) -> int:
    try:
        return int(params.get(key, default))
    except (TypeError, ValueError):
        raise ParamError(f"{key}={params.get(key)!r} is not an integer") from None


def _with_requested_url(env: Envelope, url: str) -> Envelope:
    """Record the URL the caller asked for, so the ledger binds a redirected body to the id the caller already holds."""
    if not isinstance(env.data, dict) or env.data.get("requested_url"):
        return env
    return env.model_copy(update={"data": {**env.data, "requested_url": url}})


def _coerce_kwargs(fn: Callable[..., Any], params: dict[str, Any]) -> dict[str, Any]:
    """Reject unknown names and coerce CLI/querystring strings to the annotated scalar type.

    Raises ParamError for an unknown name (unless fn takes **kwargs) or for a string that cannot
    be parsed as the parameter's only declared scalar type (int, float or bool).
    """
    sig = inspect.signature(fn)
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    unknown = [] if has_varkw else sorted(set(params) - set(sig.parameters))
    if unknown:
        accepted = [n for n, p in sig.parameters.items()
                    if n not in _INTERNAL_PARAMS and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
        raise ParamError(f"Unknown parameter(s): {', '.join(unknown)}. Accepted: {', '.join(accepted)}")
    coerced: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str) and k in sig.parameters:
            ann = sig.parameters[k].annotation
            ann = ann if isinstance(ann, str) else getattr(ann, "__name__", str(ann))
            types = {t.strip() for t in ann.split("|")} - {"None"}
            only = next(iter(types)) if len(types) == 1 else None
            text = v.strip()
            if "int" in types:
                if text and text.isascii() and (text.isdigit() or (text[0] == "-" and text[1:].isdigit())):
                    try:
                        coerced[k] = int(text)
                        continue
                    except ValueError:
                        pass
                if only == "int":
                    raise ParamError(f"{k}={v!r} is not an integer")
            if "float" in types:
                try:
                    coerced[k] = float(text)
                    continue
                except ValueError:
                    if only == "float":
                        raise ParamError(f"{k}={v!r} is not a number") from None
            if "bool" in types:
                if text.lower() in _TRUE | _FALSE:
                    coerced[k] = text.lower() in _TRUE
                    continue
                if only == "bool":
                    raise ParamError(f"{k}={v!r} is not a boolean (true/false, yes/no, on/off, 1/0)")
            if any(t.startswith("list") for t in types) and "," in v:
                coerced[k] = [x.strip() for x in v.split(",") if x.strip()]
                continue
        coerced[k] = v
    return coerced


class Gateway:
    def __init__(
        self,
        state_dir: pathlib.Path | None = None,
        *,
        daily_cap_usd: float | None = None,
        run_cap_usd: float | None = None,
        daemon_url: str | None = None,
    ) -> None:
        self.cache = CacheStore(state_dir)
        self.ledger = SpendLedger(state_dir, daily_cap_usd=daily_cap_usd, run_cap_usd=run_cap_usd)
        self.run_id = os.environ.get("RGW_RUN_ID", "").strip() or f"run_{uuid.uuid4().hex}"
        self.daemon_url = (daemon_url if daemon_url is not None else os.environ.get("RGW_DAEMON_URL", "")).strip() or None

    def list_sources(self) -> list[SourceSpec]:
        return list(SOURCES.values())

    def list_recipes(self) -> dict[str, dict[str, Any]]:
        return dict(RECIPES)

    def route_dispositions(self, *, allow_paid: bool = False) -> list[dict[str, Any]]:
        """Return explicit pre-execution dispositions for all registered adapters ($0 fail-closed)."""
        return compute_route_dispositions(SOURCES, ledger=self.ledger, allow_paid=allow_paid)

    def resolve_work(
        self,
        *,
        doi: str | None = None,
        pmid: str | int | None = None,
        pmcid: str | None = None,
        arxiv_id: str | None = None,
        url: str | None = None,
        fetch_full_text: bool = True,
        max_chars: int = 24_000,
        timeout: float = 15.0,
        ledger_path: pathlib.Path | str | None = None,
    ) -> Envelope:
        """Resolve a scholarly work through the $0 free-academia waterfall with separated work/version/file/rights."""
        env = resolve_free_academic_work(
            doi=doi,
            pmid=pmid,
            pmcid=pmcid,
            arxiv_id=arxiv_id,
            url=url,
            fetch_full_text=fetch_full_text,
            max_chars=max_chars,
            timeout=timeout,
            cache=self.cache,
        )
        return self._finalize_envelope(env, ledger_path=ledger_path)

    def discover(self, query: str = "", pack: str = "") -> list[SourceSpec]:
        q = query.strip().lower()
        p = pack.strip().lower()
        out = []
        for spec in SOURCES.values():
            if p and spec.pack.lower() != p:
                continue
            if q:
                hay = f"{spec.id} {spec.pack} {spec.provider} {spec.summary}".lower()
                if q not in hay:
                    continue
            out.append(spec)
        return out

    def get_source(self, source: str) -> SourceSpec:
        spec = SOURCES.get(source)
        if not spec:
            raise KeyError(f"Unknown source: {source!r}")
        return spec

    def quote(self, source: str, calls: int = 1) -> Quote:
        spec = self.get_source(source)
        circ_open, reason = self.ledger.is_circuit_open(spec.provider)
        return Quote(
            source=spec.id,
            tier=spec.tier,
            provider=spec.provider,
            calls=calls,
            estimated_cost_usd=round(spec.estimated_cost_usd * calls, 6),
            cache_ttl_s=spec.default_ttl_s,
            circuit_open=circ_open,
            notes=reason if circ_open else "ok",
        )

    def _auto_search_candidates(self, allow_paid: bool) -> list[str]:
        candidates: list[str] = []
        if allow_paid:
            # Primary: Exa Lite (~317ms median, rich highlights); Secondary: Serper (Google SERP); Brave last
            for prov, env_name in (("exa", "EXA_API_KEY"), ("serper", "SERPER_API_KEY"), ("brave", "BRAVE_API_KEY")):
                if load_env_key(env_name):
                    circ_open, _ = self.ledger.is_circuit_open(prov)
                    if not circ_open:
                        candidates.append(prov)
        candidates.append("searxng")
        return candidates

    def _apply_compact_spill(self, env: Envelope, max_chars: int) -> Envelope:
        if env.markdown and len(env.markdown) > max_chars:
            artifact_path = self.cache.write_artifact(env.markdown, suffix=".md", prefix=env.source.replace(".", "_"))
            truncated = env.markdown[:max_chars] + f"\n\n[... truncated at {max_chars} chars; full text at {artifact_path}]"
            return env.model_copy(
                update={
                    "markdown": truncated,
                    "raw_artifact_path": artifact_path,
                    "tokens_est": estimate_tokens(truncated),
                }
            )
        return env

    def _finalize_envelope(self, env: Envelope, *, ledger_path: pathlib.Path | str | None = None) -> Envelope:
        env = annotate_envelope_tiers(env)
        env = annotate_envelope_coverage(env, spec=SOURCES.get(env.source))
        lpath = resolve_rgw_ledger_path(ledger_path)
        if lpath is not None and env.ok:
            assigned = register_envelope_to_ledger(env, lpath)
            if assigned:
                if isinstance(env.data, dict):
                    new_data = dict(env.data)
                    new_data["ledger_ids"] = assigned
                else:
                    new_data = {"value": env.data, "ledger_ids": assigned}
                env = env.model_copy(update={"data": new_data})
        return env

    def _metered(
        self,
        *,
        source: str,
        provider: str,
        tier: Literal["tier1_free", "tier2_paid"],
        estimate: float,
        allow_paid: bool,
        rid: str,
        invoke: Callable[[], Envelope],
        unbilled: Callable[[Envelope], bool] = _is_preflight_unbilled_error,
    ) -> Envelope:
        """Reserve -> invoke -> settle for one upstream call (the single money path).

        Tier-2 calls reserve their estimate first; a refusal returns stage=budget_guard without
        invoking. HTTP 402 trips the provider circuit and releases. Success settles the reported
        cost (or releases when nothing was billed). A failure releases only when ``unbilled(env)``;
        otherwise the reservation is kept so caps stay fail-closed.
        """
        res_id: int | None = None
        if tier == "tier2_paid":
            try:
                res_id = self.ledger.reserve(run_id=rid, source=source, provider=provider, tier=tier,
                                             estimated_usd=estimate, allow_paid=allow_paid)
            except (BudgetExceededError, ProviderCircuitOpenError) as exc:
                return annotate_envelope_coverage(
                    Envelope(ok=False, source=source, tier=tier, stage="budget_guard", error=str(exc)).finalize(),
                    spec=SOURCES.get(source),
                )
        try:
            env = invoke()
        except PaymentRequiredError as exc:
            self.ledger.trip_circuit(provider, str(exc))
            if res_id is not None:
                self.ledger.settle(res_id, actual_usd=0.0, http_status=402, release=True)
            return annotate_envelope_coverage(
                Envelope(ok=False, source=source, tier=tier, stage="circuit_tripped_402", error=str(exc)).finalize(),
                spec=SOURCES.get(source),
            )
        if res_id is not None:
            if env.ok:
                paid = env.cost_usd > 0
                self.ledger.settle(res_id, actual_usd=env.cost_usd if paid else 0.0, http_status=200, release=not paid)
            elif unbilled(env):
                self.ledger.settle(res_id, actual_usd=0.0, http_status=400, release=True)
        return env

    def search(
        self,
        query: str,
        *,
        provider: str = "auto",
        limit: int = 10,
        categories: str = "general",
        time_range: str | None = None,
        no_cache: bool = False,
        allow_paid: bool = False,
        run_id: str | None = None,
        ledger_path: pathlib.Path | str | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> Envelope:
        extra = {k: v for k, v in (extra_params or {}).items() if v is not None}
        if self.daemon_url:
            if extra and provider != "auto":
                p_remote = {"query": query, "limit": limit, "categories": categories, **extra}
                if time_range:
                    p_remote["time_range"] = time_range
                env = self._remote_operation(f"call/search.{provider.lower()}", p_remote, allow_paid=allow_paid, no_cache=no_cache, run_id=run_id)
                return self._finalize_envelope(env, ledger_path=ledger_path)
            r = httpx.get(
                f"{self.daemon_url.rstrip('/')}/v1/search",
                params={
                    "q": query,
                    "run_id": run_id or self.run_id,
                    "provider": provider,
                    "limit": limit,
                    "categories": categories,
                    "time_range": time_range or "",
                    "no_cache": str(no_cache).lower(),
                    "allow_paid": str(allow_paid).lower(),
                },
                headers={"Authorization": "Bearer " + os.environ.get("RGW_DAEMON_TOKEN", "")},
                timeout=25.0,
            )
            r.raise_for_status()
            return self._finalize_envelope(Envelope.model_validate(r.json()), ledger_path=ledger_path)

        is_auto = provider == "auto"
        candidates = self._auto_search_candidates(allow_paid) if is_auto else [provider.lower()]
        rid = run_id or self.run_id
        params = {"query": query, "limit": limit, "categories": categories, "time_range": time_range, **extra}
        paid_search = {"exa": search_exa, "brave": search_brave, "serper": search_serper}
        last_error_env: Envelope | None = None

        for chosen in candidates:
            source_id = f"search.{chosen}"
            spec = SOURCES.get(source_id)
            if not spec:
                return Envelope(ok=False, source=source_id, error=f"Unknown search provider: {provider!r}").finalize()

            try:
                if chosen == "searxng":
                    if extra:
                        raise ParamError(f"Unknown parameter(s): {', '.join(sorted(extra))}. Accepted: query, limit, categories, time_range")
                    invoke_search = partial(search_searxng, query, limit=limit, categories=categories, time_range=time_range)
                else:
                    if time_range or categories != "general":
                        # Paid providers take their own filters (e.g. brave freshness); never drop these silently.
                        raise ParamError(f"search.{chosen} does not support time_range/categories; "
                                         f"use its own filter parameters or provider=searxng")
                    fn = paid_search[chosen]
                    kwargs = {"limit": limit, **_coerce_kwargs(fn, extra)}
                    invoke_search = partial(fn, query, **kwargs)
            except ParamError as exc:
                last_error_env = _param_error(source_id, exc, spec.tier)
                if is_auto:
                    continue
                return last_error_env

            key = make_cache_key(source_id, params)
            if not no_cache and spec.default_ttl_s > 0:
                hit = self.cache.get(key)
                if hit:
                    return self._finalize_envelope(Envelope.model_validate(hit), ledger_path=ledger_path)

            est_usd = spec.estimated_cost_usd
            if chosen == "serper":
                sv = str(extra.get("vertical") or "search").strip().lower()
                est_usd = 0.003 if sv == "maps" else (0.002 if sv == "shopping" else 0.001)
            elif chosen == "exa" and str(extra.get("search_type") or "lite").strip().lower() != "lite":
                est_usd = 0.007
            # Budget refusal, 402 or failure: auto mode falls through to the next candidate (finally SearXNG).
            env = self._metered(source=source_id, provider=spec.provider, tier=spec.tier, estimate=est_usd,
                                allow_paid=allow_paid, rid=rid, invoke=invoke_search)

            if env.ok:
                env = annotate_envelope_tiers(env)
                degraded = chosen == "searxng" and isinstance(env.data, dict) and env.data.get("degraded")
                ttl = 60 if degraded else spec.default_ttl_s  # retry a degraded SearXNG soon
                if ttl > 0:
                    self.cache.set(key, source_id, env.model_dump(), ttl_s=ttl, content_hash=env.content_hash)
                return self._finalize_envelope(env, ledger_path=ledger_path)

            last_error_env = annotate_envelope_coverage(env, spec=spec)
            if not is_auto:
                return last_error_env

        return last_error_env or annotate_envelope_coverage(
            Envelope(ok=False, source="search.auto", error="No search provider succeeded").finalize()
        )

    def read(
        self,
        url: str,
        *,
        max_chars: int = 24_000,
        no_cache: bool = False,
        allow_paid: bool = False,
        run_id: str | None = None,
        ledger_path: pathlib.Path | str | None = None,
    ) -> Envelope:
        lpath = resolve_rgw_ledger_path(ledger_path)
        if self.daemon_url:
            r = httpx.get(
                f"{self.daemon_url.rstrip('/')}/v1/read",
                params={"url": url, "max_chars": max_chars, "no_cache": str(no_cache).lower(), "allow_paid": str(allow_paid).lower(), "run_id": run_id or self.run_id},
                headers={"Authorization": "Bearer " + os.environ.get("RGW_DAEMON_TOKEN", "")},
                timeout=35.0,
            )
            r.raise_for_status()
            return self._finalize_envelope(Envelope.model_validate(r.json()), ledger_path=lpath)

        params = {"url": url, "max_chars": max_chars}
        key = make_cache_key("web.read", params)
        if not no_cache:
            hit = self.cache.get(key)
            if hit:
                env_hit = Envelope.model_validate(hit)
                if lpath is not None and env_hit.ok and not env_hit.raw_artifact_path and env_hit.markdown:
                    art = self.cache.write_artifact(env_hit.markdown, suffix=".md", prefix="read")
                    env_hit = env_hit.model_copy(update={"raw_artifact_path": art})
                return self._finalize_envelope(_with_requested_url(env_hit, url), ledger_path=lpath)

        def extract(paid: bool) -> Envelope:
            return extract_url(url, cache=self.cache, max_chars=max_chars, allow_paid_fallback=paid, force_artifact=lpath is not None)

        env: Envelope | None = None
        if allow_paid:
            env = self._metered(
                source="web.read", provider="firecrawl_cloud", tier="tier2_paid", estimate=0.005,
                allow_paid=True, rid=run_id or self.run_id, invoke=lambda: extract(True),
                # A failure of the free ladder never reached Firecrawl, so nothing was billed.
                unbilled=lambda e: e.tier != "tier2_paid" or _is_preflight_unbilled_error(e),
            )
            if env.stage == "budget_guard":
                env = None  # cap reached or circuit open: degrade to the free ladder
        if env is None:
            env = extract(False)

        env = annotate_envelope_tiers(env)
        # Thin reads (JS shells) are not cached, so a retry with --allow-paid reaches the paid stage.
        thin = isinstance(env.data, dict) and bool(env.data.get("thin_or_empty_warning"))
        if env.ok:
            ttl = 0 if thin else SOURCES["web.read"].default_ttl_s
        else:
            ttl = 60 if env.stage == "ssrf_guard" else 0
        if ttl > 0:
            self.cache.set(
                key,
                "web.read",
                env.model_dump(),
                ttl_s=ttl,
                status=200 if env.ok else 403,
                artifact_path=env.raw_artifact_path,
                content_hash=env.content_hash,
            )
        return self._finalize_envelope(_with_requested_url(env, url), ledger_path=lpath)

    def _remote_operation(self, path: str, params: dict[str, Any], *, allow_paid: bool,
                          no_cache: bool, run_id: str | None, max_chars: int | None = None) -> Envelope:
        if not self.daemon_url:
            raise RuntimeError("Remote operation requires a daemon URL")
        query = {"params_json": json.dumps(params), "run_id": run_id or self.run_id,
                 "allow_paid": str(allow_paid).lower(), "no_cache": str(no_cache).lower()}
        if max_chars is not None:
            query["max_chars"] = max_chars
        response = httpx.get(
            f"{self.daemon_url.rstrip('/')}/v1/{path}",
            params=query,
            headers={"Authorization": "Bearer " + os.environ.get("RGW_DAEMON_TOKEN", "")},
            timeout=120.0,
        )
        response.raise_for_status()
        return Envelope.model_validate(response.json())

    def call(
        self,
        source_id: str,
        params: dict[str, Any] | None = None,
        *,
        allow_paid: bool = False,
        no_cache: bool = False,
        max_chars: int = DEFAULT_COMPACT_MAX_CHARS,
        run_id: str | None = None,
        ledger_path: pathlib.Path | str | None = None,
    ) -> Envelope:
        spec = SOURCES.get(source_id)
        if not spec:
            return annotate_envelope_coverage(
                Envelope(ok=False, source=source_id, stage="not_found", error=f"Unknown source: {source_id!r}").finalize()
            )

        p = dict(params or {})
        try:
            if source_id == "web.read":
                unknown = sorted(set(p) - {"url", "max_chars"})
                if unknown:
                    raise ParamError(f"Unknown parameter(s): {', '.join(unknown)}. Accepted: url, max_chars")
                # -P max_chars wins; otherwise the call-level cap (--max-chars) applies.
                read_chars = _int_param(p, "max_chars", max_chars)
            elif source_id.startswith("search."):
                limit = _int_param(p, "limit", 10)
        except ParamError as exc:
            return _param_error(source_id, exc, spec.tier)
        if source_id == "web.read":
            return self.read(
                str(p.get("url", "")),
                max_chars=read_chars,
                no_cache=no_cache,
                allow_paid=allow_paid,
                run_id=run_id,
                ledger_path=ledger_path,
            )
        if source_id.startswith("search."):
            prov = source_id.split(".", 1)[1]
            extra_keys = {k: v for k, v in p.items() if k not in ("query", "limit", "categories", "time_range")}
            return self.search(
                str(p.get("query", "")),
                provider=prov,
                limit=limit,
                categories=str(p.get("categories", "general")),
                time_range=p.get("time_range"),
                no_cache=no_cache,
                allow_paid=allow_paid,
                run_id=run_id,
                ledger_path=ledger_path,
                extra_params=extra_keys,
            )

        if self.daemon_url:
            env = self._remote_operation(f"call/{source_id}", p, allow_paid=allow_paid,
                                         no_cache=no_cache, run_id=run_id, max_chars=max_chars)
            return self._finalize_envelope(env, ledger_path=ledger_path)

        handler = ADAPTER_HANDLERS.get(source_id)
        if handler is None:
            return Envelope(ok=False, source=source_id, error=f"No handler wired for {source_id!r}").finalize()
        try:
            kwargs = _coerce_kwargs(handler, p)  # before cache and reservation: bad input never dispatches
        except ParamError as exc:
            return _param_error(source_id, exc, spec.tier)

        key = make_cache_key(source_id, {**p, "_max_chars": max_chars})
        if not no_cache and spec.default_ttl_s > 0:
            hit = self.cache.get(key)
            if hit:
                return self._finalize_envelope(Envelope.model_validate(hit), ledger_path=ledger_path)

        estimate = spec.estimated_cost_usd
        if source_id == "agentapigate.call":
            try:
                estimate = float(p.get("max_cost_usd", 0.01))
                if not math.isfinite(estimate) or estimate <= 0:
                    raise ValueError("max_cost_usd must be a finite positive number")
            except (ValueError, TypeError) as exc:
                return _param_error(source_id, exc)

        def invoke() -> Envelope:
            try:
                return handler(**kwargs)
            except TypeError as exc:  # e.g. a missing required parameter; released as unbilled
                return _param_error(source_id, exc, spec.tier)

        env = self._metered(source=source_id, provider=spec.provider, tier=spec.tier, estimate=estimate,
                            allow_paid=allow_paid, rid=run_id or self.run_id, invoke=invoke)

        env = self._apply_compact_spill(env, max_chars=max_chars)
        env = annotate_envelope_tiers(env)
        ttl = spec.default_ttl_s if env.ok else 0
        if ttl > 0:
            self.cache.set(
                key,
                source_id,
                env.model_dump(),
                ttl_s=ttl,
                artifact_path=env.raw_artifact_path,
                content_hash=env.content_hash,
            )
        return self._finalize_envelope(env, ledger_path=ledger_path)

    def recipe(
        self,
        recipe_name: str,
        params: dict[str, Any] | None = None,
        *,
        allow_paid: bool = False,
        no_cache: bool = False,
        ledger_path: pathlib.Path | str | None = None,
        run_id: str | None = None,
    ) -> Envelope:
        p = dict(params or {})
        name = recipe_name.strip().lower()
        if name not in RECIPES:
            return Envelope(ok=False, source=f"recipe.{name}", error=f"Unknown recipe: {recipe_name!r}").finalize()
        if self.daemon_url:
            env = self._remote_operation(f"recipe/{name}", p, allow_paid=allow_paid,
                                         no_cache=no_cache, run_id=run_id)
            return self._finalize_envelope(env, ledger_path=ledger_path)
        for control in ("allow_paid", "no_cache", "gw"):
            p.pop(control, None)
        p["run_id"] = run_id or self.run_id
        if name == "read_urls" and isinstance(p.get("urls"), str):
            p["urls"] = [u.strip() for u in p["urls"].split(",") if u.strip()]
        fn = RECIPE_HANDLERS[name]
        try:
            kwargs = _coerce_kwargs(fn, p)
        except ParamError as exc:
            return _param_error(f"recipe.{name}", exc)
        accepted = inspect.signature(fn).parameters  # academic_scan takes no allow_paid
        kwargs.update({k: v for k, v in (("allow_paid", allow_paid), ("no_cache", no_cache)) if k in accepted})
        return self._finalize_envelope(fn(self, **kwargs), ledger_path=ledger_path)

    def doctor(self) -> dict[str, Any]:
        searx_env = self.search("example", provider="searxng", limit=1, no_cache=True)
        schwab_tok_file = load_env_key("SCHWAB_TOKEN_FILE")
        keys_present = {
            "exa": bool(load_env_key("EXA_API_KEY")),
            "brave": bool(load_env_key("BRAVE_API_KEY")),
            "serper": bool(load_env_key("SERPER_API_KEY")),
            "twitterapi_io": bool(load_env_key("TWITTERAPI_IO_KEY")),
            "firecrawl": bool(load_env_key("FIRECRAWL_API_KEY")),
            "agentapigate": bool(load_env_key("AGENTAPIGATE_API_KEY")),
            "reddit_oauth": bool(load_env_key("REDDIT_CLIENT_ID") and load_env_key("REDDIT_CLIENT_SECRET")),
            "bls": bool(load_env_key("BLS_API_KEY")),
            "openalex": bool(load_env_key("OPENALEX_API_KEY")),
            "stackexchange": bool(load_env_key("STACKEXCHANGE_KEY") or load_env_key("STACKEXCHANGE_API_KEY")),
            "schwab_market_data": bool(schwab_tok_file and pathlib.Path(schwab_tok_file).expanduser().is_file()),
            "finnhub": bool(load_env_key("FINNHUB_API_KEY")),
            "fmp": bool(load_env_key("FMP_API_KEY")),
            "google_api": bool(load_env_key("GOOGLE_API_KEY")),
            "census": bool(load_env_key("CENSUS_API_KEY")),
            "courtlistener": bool(load_env_key("COURTLISTENER_API_KEY")),
            "uk_companies_house": bool(load_env_key("UK_COMPANIES_HOUSE_API_KEY")),
        }
        tier1_count = sum(1 for s in SOURCES.values() if s.tier == "tier1_free")
        tier2_count = sum(1 for s in SOURCES.values() if s.tier == "tier2_paid")
        return {
            "ok": searx_env.ok or keys_present["exa"] or keys_present["serper"],
            "daemon_url": self.daemon_url,
            "sources_registered": {"total": len(SOURCES), "tier1_free": tier1_count, "tier2_paid": tier2_count, "recipes": len(RECIPES)},
            "searxng": {
                "ok": searx_env.ok,
                "stage": searx_env.stage,
                "latency_ms": searx_env.latency_ms,
                "degraded": (searx_env.data or {}).get("degraded"),
                "unresponsive_engines": (searx_env.data or {}).get("unresponsive_engines"),
                "error": searx_env.error,
            },
            "configured_keys": keys_present,
            "cache": self.cache.stats(),
            "budget": self.ledger.summary(),
        }
