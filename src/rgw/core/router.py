"""Unified Research Gateway operations layer (shared by CLI, Daemon, and MCP)."""
from __future__ import annotations

import inspect
import json
import math
import os
import pathlib
import uuid
from typing import Any, Callable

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
from rgw.adapters.tier1.company_finance import (
    jobs_ats_board,
    kyb_gleif_lei,
    macro_fred,
    sec_company_filings,
    sec_form4_insiders,
    sec_full_text_search,
    sec_xbrl_facts,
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
from rgw.core.ledger import BudgetExceededError, ProviderCircuitOpenError, SpendLedger
from rgw.core.ledger_bridge import register_envelope_to_ledger, resolve_rgw_ledger_path
from rgw.core.models import Envelope, Quote, SourceSpec, estimate_tokens
from rgw.core.source_tiers import annotate_envelope_tiers
from rgw.extract.pipeline import extract_url
from rgw.recipes.workflows import (
    recipe_academic_scan,
    recipe_company_dossier,
    recipe_read_urls,
    recipe_topic_sweep,
)

DEFAULT_COMPACT_MAX_CHARS = 5_400  # ~1,350-1,420 tokens incl. footer (<1,500 token default gate)

SOURCES: dict[str, SourceSpec] = {
    # --- Pack: web (5) ---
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
        summary="Exa AI search with inline highlights ($10/mo free = ~2.5k Lite/mo; $4/1k Lite)",
        estimated_cost_usd=0.004,
        default_ttl_s=3600,
        params_schema={"query": "str", "limit": "int=10", "search_type": "lite|auto"},
    ),
    "search.brave": SourceSpec(
        id="search.brave",
        pack="web",
        tier="tier2_paid",
        provider="brave",
        summary="Brave Search API independent index ($5/1k; ephemeral ttl=0 per ToS)",
        estimated_cost_usd=0.005,
        default_ttl_s=0,
        params_schema={"query": "str", "limit": "int=10", "freshness": "str|None"},
    ),
    "search.serper": SourceSpec(
        id="search.serper",
        pack="web",
        tier="tier2_paid",
        provider="serper",
        summary="Serper Google Organic SERP + PAA + KG (2.5k free; $1/1k)",
        estimated_cost_usd=0.001,
        default_ttl_s=3600,
        params_schema={"query": "str", "limit": "int=10", "gl": "us", "hl": "en"},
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
        summary="llms.txt + sitemap.xml docs scanner extracting top matching pages in parallel ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"url": "str", "query": "str", "max_pages": "int=5", "allow_subdomains": "bool=True"},
    ),
    # --- Pack: company (7, Tier 1 $0) ---
    "sec.company_filings": SourceSpec(
        id="sec.company_filings",
        pack="company",
        tier="tier1_free",
        provider="sec_edgar",
        summary="SEC EDGAR filings list (10-K, 10-Q, 8-K, DEF 14A) via edgartools ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ticker_or_cik": "str", "form": "str|None", "limit": "int=10"},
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
        summary="SEC EDGAR EFTS full-text search across all filings ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "forms": "str|None", "limit": "int=10"},
    ),
    "kyb.gleif_lei": SourceSpec(
        id="kyb.gleif_lei",
        pack="company",
        tier="tier1_free",
        provider="gleif",
        summary="GLEIF Legal Entity Identifier (LEI) global corporate registry ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str", "limit": "int=5"},
    ),
    "macro.fred": SourceSpec(
        id="macro.fred",
        pack="company",
        tier="tier1_free",
        provider="fred",
        summary="FRED St. Louis Fed macroeconomic CSV time series, zero API key ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"series_id": "str", "limit": "int=24"},
    ),
    "jobs.ats_board": SourceSpec(
        id="jobs.ats_board",
        pack="company",
        tier="tier1_free",
        provider="ats_public",
        summary="Public Greenhouse, Lever (US/EU), and Ashby job board postings JSON ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ats": "greenhouse|lever|ashby", "board_slug": "str", "query": "str|None", "limit": "int=25"},
    ),
    # --- Pack: tech (6, Tier 1 $0) ---
    "intel.domain_rdap_dns_ct": SourceSpec(
        id="intel.domain_rdap_dns_ct",
        pack="tech",
        tier="tier1_free",
        provider="rdap_dns_ct",
        summary="Domain RDAP registration + DNS A/AAAA/NS/MX/TXT + crt.sh CT subdomains ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=21600,
        params_schema={"domain": "str", "include_ct": "bool=True"},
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
        summary="GitHub repositories search sorted by stars/updated ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=1800,
        params_schema={"query": "str", "sort": "stars|updated", "limit": "int=10"},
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
        summary="Hacker News Algolia story/comment search ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "limit": "int=10", "tags": "story|comment"},
    ),
    "registry.package": SourceSpec(
        id="registry.package",
        pack="tech",
        tier="tier1_free",
        provider="pkg_registry",
        summary="PyPI, npm, and Crates.io package version & license lookup ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"ecosystem": "pypi|npm|crates", "name": "str"},
    ),
    "security.cve_osv_kev": SourceSpec(
        id="security.cve_osv_kev",
        pack="tech",
        tier="tier1_free",
        provider="osv_nvd",
        summary="OSV.dev package vulnerability or NVD CVE 2.0 advisory lookup ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=3600,
        params_schema={"query": "str (pkg or CVE-ID)", "ecosystem": "PyPI|npm|crates.io|None", "limit": "int=10"},
    ),
    # --- Pack: academic (5, Tier 1 $0) ---
    "research.openalex": SourceSpec(
        id="research.openalex",
        pack="academic",
        tier="tier1_free",
        provider="openalex",
        summary="OpenAlex scholarly works + citation counts ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str", "limit": "int=8"},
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
        summary="NCBI PubMed biomedical literature search via E-utilities ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str", "limit": "int=8"},
    ),
    "research.crossref": SourceSpec(
        id="research.crossref",
        pack="academic",
        tier="tier1_free",
        provider="crossref",
        summary="Crossref DOI metadata & citation counts ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=86400,
        params_schema={"query": "str", "limit": "int=8"},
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
    # --- Pack: news (7, Tier 1 $0) ---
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
    "social.reddit_public": SourceSpec(
        id="social.reddit_public",
        pack="news",
        tier="tier1_free",
        provider="reddit_rss",
        summary="Reddit public Atom RSS search/subreddit feed ($0)",
        estimated_cost_usd=0.0,
        default_ttl_s=900,
        params_schema={"query": "str", "subreddit": "str|None", "limit": "int=10"},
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
    "intel.domain_rdap_dns_ct": intel_domain_rdap_dns_ct,
    "github.repo_intel": github_repo_intel,
    "github.search": github_search,
    "github.issues_prs": github_issues_prs,
    "hn.search": hn_search,
    "registry.package": registry_package,
    "security.cve_osv_kev": security_cve_osv_kev,
    "research.openalex": research_openalex,
    "research.arxiv": research_arxiv,
    "research.pubmed": research_pubmed,
    "research.crossref": research_crossref,
    "research.wikipedia": research_wikipedia,
    "web.wayback_cdx": web_wayback_cdx,
    "news.gdelt": news_gdelt,
    "social.youtube_transcript": social_youtube_transcript,
    "social.reddit_public": social_reddit_public,
    "social.bluesky": social_bluesky,
    "crypto.defillama": crypto_defillama,
    "prediction.polymarket": prediction_polymarket,
    "x.tweet.search": x_tweet_search,
    "x.user.info": x_user_info,
    "x.tweet.thread": x_tweet_thread,
    "x.article": x_article,
    "agentapigate.call": agentapigate_call,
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
        "summary": "Parallel literature scan across OpenAlex, arXiv, PubMed, and Crossref ($0)",
        "params_schema": {"query": "str", "limit": "int=5"},
    },
}


def _coerce_kwargs(fn: Callable[..., Any], params: dict[str, Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    accepted = {k: v for k, v in params.items() if k in sig.parameters}
    # Basic scalar coercion for CLI/querystring string values
    coerced: dict[str, Any] = {}
    for k, v in accepted.items():
        if isinstance(v, str):
            ann = str(sig.parameters[k].annotation)
            if "int" in ann and v.lstrip("-").isdigit():
                coerced[k] = int(v)
                continue
            if "float" in ann:
                try:
                    coerced[k] = float(v)
                    continue
                except ValueError:
                    pass
            if "bool" in ann and v.lower() in ("true", "false", "1", "0"):
                coerced[k] = v.lower() in ("true", "1")
                continue
            if "list" in ann and "," in v:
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

    def _pick_auto_search_provider(self, allow_paid: bool) -> str:
        return self._auto_search_candidates(allow_paid)[0]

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
    ) -> Envelope:
        if self.daemon_url:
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
        rid = run_id or os.environ.get("RGW_RUN_ID", "").strip() or self.run_id
        params = {"query": query, "limit": limit, "categories": categories, "time_range": time_range}
        last_error_env: Envelope | None = None

        for chosen in candidates:
            source_id = f"search.{chosen}"
            spec = SOURCES.get(source_id)
            if not spec:
                return Envelope(ok=False, source=source_id, error=f"Unknown search provider: {provider!r}").finalize()

            key = make_cache_key(source_id, params)
            if not no_cache and spec.default_ttl_s > 0:
                hit = self.cache.get(key)
                if hit:
                    return self._finalize_envelope(Envelope.model_validate(hit), ledger_path=ledger_path)

            res_id: int | None = None
            if spec.tier == "tier2_paid":
                try:
                    res_id = self.ledger.reserve(
                        run_id=rid,
                        source=source_id,
                        provider=spec.provider,
                        tier=spec.tier,
                        estimated_usd=spec.estimated_cost_usd,
                        allow_paid=allow_paid,
                    )
                except (BudgetExceededError, ProviderCircuitOpenError) as exc:
                    last_error_env = Envelope(ok=False, source=source_id, tier=spec.tier, stage="budget_guard", error=str(exc)).finalize()
                    if is_auto:
                        # Budget cap or open circuit: skip remaining paid providers on cap, fall back to free SearXNG.
                        continue
                    return last_error_env

            try:
                if chosen == "searxng":
                    env = search_searxng(query, limit=limit, categories=categories, time_range=time_range)
                elif chosen == "exa":
                    env = search_exa(query, limit=limit)
                elif chosen == "brave":
                    env = search_brave(query, limit=limit)
                elif chosen == "serper":
                    env = search_serper(query, limit=limit)
                else:
                    raise ValueError(f"Unsupported search provider: {chosen!r}")
            except PaymentRequiredError as exc:
                self.ledger.trip_circuit(spec.provider, str(exc))
                if res_id is not None:
                    self.ledger.settle(res_id, actual_usd=0.0, http_status=402, release=True)
                last_error_env = Envelope(
                    ok=False,
                    source=source_id,
                    tier=spec.tier,
                    stage="circuit_tripped_402",
                    error=str(exc),
                ).finalize()
                if is_auto:
                    continue
                return last_error_env

            if res_id is not None and env.ok:
                paid = env.cost_usd > 0
                self.ledger.settle(res_id, actual_usd=env.cost_usd if paid else 0.0, http_status=200 if env.ok else 500, release=not paid)

            if env.ok:
                env = annotate_envelope_tiers(env)
                ttl = spec.default_ttl_s
                if ttl > 0:
                    self.cache.set(key, source_id, env.model_dump(), ttl_s=ttl, content_hash=env.content_hash)
                return self._finalize_envelope(env, ledger_path=ledger_path)

            last_error_env = env
            if not is_auto:
                return env

        return last_error_env or Envelope(ok=False, source="search.auto", error="No search provider succeeded").finalize()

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
                return self._finalize_envelope(env_hit, ledger_path=lpath)

        rid = run_id or os.environ.get("RGW_RUN_ID", "").strip() or self.run_id
        res_id = None
        try:
            if allow_paid:
                res_id = self.ledger.reserve(
                    run_id=rid,
                    source="web.read",
                    provider="firecrawl_cloud",
                    tier="tier2_paid",
                    estimated_usd=0.005,
                    allow_paid=True,
                )
        except (BudgetExceededError, ProviderCircuitOpenError):
            allow_paid = False

        try:
            env = extract_url(url, cache=self.cache, max_chars=max_chars, allow_paid_fallback=allow_paid, force_artifact=lpath is not None)
        except PaymentRequiredError as exc:
            self.ledger.trip_circuit("firecrawl_cloud", str(exc))
            if res_id is not None:
                self.ledger.settle(res_id, actual_usd=0.0, http_status=402, release=True)
            return Envelope(
                ok=False,
                source="web.read",
                tier="tier2_paid",
                stage="circuit_tripped_402",
                error=str(exc),
            ).finalize()

        if res_id is not None and env.ok:
            paid_used = env.tier == "tier2_paid"
            self.ledger.settle(res_id, actual_usd=env.cost_usd if paid_used else 0.0, http_status=200 if env.ok else 500, release=not paid_used)

        env = annotate_envelope_tiers(env)
        ttl = SOURCES["web.read"].default_ttl_s if env.ok else (60 if env.stage == "ssrf_guard" else 0)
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
        return self._finalize_envelope(env, ledger_path=lpath)

    def _remote_operation(self, path: str, params: dict[str, Any], *, allow_paid: bool,
                          no_cache: bool, run_id: str | None, max_chars: int | None = None) -> Envelope:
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
            return Envelope(ok=False, source=source_id, error=f"Unknown source: {source_id!r}").finalize()

        p = dict(params or {})
        if source_id == "web.read":
            return self.read(
                str(p.get("url", "")),
                max_chars=int(p.get("max_chars", 24_000)),
                no_cache=no_cache,
                allow_paid=allow_paid,
                run_id=run_id,
                ledger_path=ledger_path,
            )
        if source_id.startswith("search."):
            prov = source_id.split(".", 1)[1]
            return self.search(
                str(p.get("query", "")),
                provider=prov,
                limit=int(p.get("limit", 10)),
                categories=str(p.get("categories", "general")),
                time_range=p.get("time_range"),
                no_cache=no_cache,
                allow_paid=allow_paid,
                run_id=run_id,
                ledger_path=ledger_path,
            )

        if self.daemon_url:
            env = self._remote_operation(f"call/{source_id}", p, allow_paid=allow_paid,
                                         no_cache=no_cache, run_id=run_id, max_chars=max_chars)
            return self._finalize_envelope(env, ledger_path=ledger_path)

        handler = ADAPTER_HANDLERS.get(source_id)
        if handler is None:
            return Envelope(ok=False, source=source_id, error=f"No handler wired for {source_id!r}").finalize()

        key = make_cache_key(source_id, {**p, "_max_chars": max_chars})
        if not no_cache and spec.default_ttl_s > 0:
            hit = self.cache.get(key)
            if hit:
                return self._finalize_envelope(Envelope.model_validate(hit), ledger_path=ledger_path)

        rid = run_id or os.environ.get("RGW_RUN_ID", "").strip() or self.run_id
        estimate = spec.estimated_cost_usd
        if source_id == "agentapigate.call":
            try:
                estimate = float(p.get("max_cost_usd", 0.01))
                if not math.isfinite(estimate) or estimate <= 0:
                    raise ValueError("max_cost_usd must be a finite positive number")
            except (ValueError, TypeError) as exc:
                return Envelope(ok=False, source=source_id, stage="param_error", error=str(exc)).finalize()
        res_id: int | None = None
        if spec.tier == "tier2_paid":
            try:
                res_id = self.ledger.reserve(
                    run_id=rid,
                    source=source_id,
                    provider=spec.provider,
                    tier=spec.tier,
                    estimated_usd=estimate,
                    allow_paid=allow_paid,
                )
            except (BudgetExceededError, ProviderCircuitOpenError) as exc:
                return Envelope(ok=False, source=source_id, tier=spec.tier, stage="budget_guard", error=str(exc)).finalize()

        try:
            kwargs = _coerce_kwargs(handler, p)
            env = handler(**kwargs)
        except PaymentRequiredError as exc:
            self.ledger.trip_circuit(spec.provider, str(exc))
            if res_id is not None:
                self.ledger.settle(res_id, actual_usd=0.0, http_status=402, release=True)
            return Envelope(
                ok=False,
                source=source_id,
                tier=spec.tier,
                stage="circuit_tripped_402",
                error=str(exc),
            ).finalize()
        except TypeError as exc:
            if res_id is not None:
                self.ledger.settle(res_id, actual_usd=0.0, http_status=400, release=True)
            return Envelope(ok=False, source=source_id, tier=spec.tier, stage="param_error", error=str(exc)).finalize()

        if res_id is not None and env.ok:
            paid = env.cost_usd > 0
            self.ledger.settle(res_id, actual_usd=env.cost_usd if paid else 0.0, http_status=200 if env.ok else 500, release=not paid)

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
        if name == "company_dossier":
            kwargs = _coerce_kwargs(recipe_company_dossier, p)
            env = recipe_company_dossier(self, allow_paid=allow_paid, no_cache=no_cache, **kwargs)
            return self._finalize_envelope(env, ledger_path=ledger_path)
        if name == "topic_sweep":
            kwargs = _coerce_kwargs(recipe_topic_sweep, p)
            env = recipe_topic_sweep(self, allow_paid=allow_paid, no_cache=no_cache, **kwargs)
            return self._finalize_envelope(env, ledger_path=ledger_path)
        if name == "read_urls":
            if isinstance(p.get("urls"), str):
                p["urls"] = [u.strip() for u in p["urls"].split(",") if u.strip()]
            kwargs = _coerce_kwargs(recipe_read_urls, p)
            env = recipe_read_urls(self, allow_paid=allow_paid, no_cache=no_cache, **kwargs)
            return self._finalize_envelope(env, ledger_path=ledger_path)
        if name == "academic_scan":
            kwargs = _coerce_kwargs(recipe_academic_scan, p)
            env = recipe_academic_scan(self, no_cache=no_cache, **kwargs)
            return self._finalize_envelope(env, ledger_path=ledger_path)
        return Envelope(ok=False, source=f"recipe.{name}", error=f"Unknown recipe: {recipe_name!r}").finalize()

    def doctor(self) -> dict[str, Any]:
        searx_env = self.search("example", provider="searxng", limit=1, no_cache=True)
        keys_present = {
            "exa": bool(load_env_key("EXA_API_KEY")),
            "brave": bool(load_env_key("BRAVE_API_KEY")),
            "serper": bool(load_env_key("SERPER_API_KEY")),
            "twitterapi_io": bool(load_env_key("TWITTERAPI_IO_KEY")),
            "firecrawl": bool(load_env_key("FIRECRAWL_API_KEY")),
            "agentapigate": bool(load_env_key("AGENTAPIGATE_API_KEY")),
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
