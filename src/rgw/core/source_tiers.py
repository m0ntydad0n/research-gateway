"""Deterministic source-tier classification for evidence quality weighting.

Tags envelopes and citations with a standardized evidence tier:
  - primary_spec       Official docs, RFCs/standards, GitHub repos/releases
  - primary_filing     SEC EDGAR, GLEIF, FRED, government domains (*.gov)
  - scholarly      arXiv, PubMed, OpenAlex, Crossref, DOI, PMC
  - practitioner_forum HN, Reddit, X/Twitter, Bluesky, GitHub issues/PRs
  - archive_snapshot   Internet Archive Wayback Machine
  - secondary_web      General web articles, news, vendor blogs
"""
from __future__ import annotations

from urllib.parse import urlparse

from rgw.core.models import Envelope

PRIMARY_FILING_SOURCES = {
    "sec.company_filings",
    "sec.xbrl_facts",
    "sec.form4_insiders",
    "sec.full_text_search",
    "kyb.gleif_lei",
    "macro.fred",
    "macro.global",
    "finance.regulators",
    "gov.federal_register",
    "gov.ecfr",
    "gov.usaspending",
    "org.nonprofit_990",
    "macro.bls",
    "macro.treasury_fiscal",
    "health.fda_trials",
    "gov.census_legal",
    "gov.nsf_awards",
}

SCHOLARLY_SOURCES = {
    "research.openalex",
    "research.arxiv",
    "research.pubmed",
    "research.crossref",
    "research.wikidata",
    "books.openlibrary",
    "research.datacite",
    "research.tech_reports",
    "research.preprints",
}

PRIMARY_SPEC_SOURCES = {
    "web.docs_scan",
    "web.google_intel",
    "github.repo_intel",
    "registry.package",
    "security.cve_osv_kev",
    "intel.domain_rdap_dns_ct",
    "jobs.ats_board",
    "ai.huggingface",
    "market.quotes",
}

PRACTITIONER_FORUM_SOURCES = {
    "hn.search",
    "qa.stackexchange",
    "forum.discourse",
    "media.podcasts",
    "github.issues_prs",
    "social.reddit_public",
    "social.reddit_search",
    "social.reddit_thread",
    "social.bluesky",
    "x.tweet.search",
    "x.user.info",
    "x.tweet.thread",
    "x.article",
}

ARCHIVE_SOURCES = {"web.wayback_cdx"}

PRIMARY_SPEC_HOSTS = {
    "modelcontextprotocol.io",
    "w3.org",
    "www.w3.org",
    "ietf.org",
    "datatracker.ietf.org",
    "rfc-editor.org",
    "www.rfc-editor.org",
    "spec.openapis.org",
    "json-schema.org",
    "python.org",
    "docs.python.org",
    "peps.python.org",
    "developer.mozilla.org",
    "hermes-agent.nousresearch.com",
}

PRIMARY_SPEC_PREFIXES = ("docs.", "developer.", "developers.", "spec.", "api.", "reference.", "man7.")

SCHOLARLY_HOSTS = {
    "arxiv.org",
    "pubmed.ncbi.nlm.nih.gov",
    "pmc.ncbi.nlm.nih.gov",
    "doi.org",
    "dx.doi.org",
    "openalex.org",
    "nature.com",
    "www.nature.com",
    "science.org",
    "www.science.org",
    "nejm.org",
    "thelancet.com",
    "ieee.org",
    "ieeexplore.ieee.org",
    "dl.acm.org",
}

PRACTITIONER_HOSTS = {
    "news.ycombinator.com",
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "x.com",
    "twitter.com",
    "bsky.app",
    "lobste.rs",
    "stackoverflow.com",
    "serverfault.com",
    "superuser.com",
    "askubuntu.com",
    "mathoverflow.net",
    "stackapps.com",
}


def classify_source_tier(source_id: str | None = None, url: str | None = None) -> str:
    """Classify a source or URL into a deterministic evidence tier."""
    src = (source_id or "").strip().lower()
    try:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
    except ValueError:
        host = ""
        path = ""

    # URL-specific overrides first for web.read / search / general URLs
    if host:
        if host == "web.archive.org" or host.endswith(".archive.org"):
            return "archive_snapshot"
        if host.endswith(".gov") or host in ("sec.gov", "www.sec.gov", "fred.stlouisfed.org", "api.gleif.org"):
            return "primary_filing"
        if host in SCHOLARLY_HOSTS or host.endswith(".arxiv.org"):
            return "scholarly"
        if host == "github.com":
            if "/issues" in path or "/pull" in path or "/discussions" in path:
                return "practitioner_forum"
            return "primary_spec"
        if host in PRACTITIONER_HOSTS or host.endswith((".reddit.com", ".stackexchange.com")):
            return "practitioner_forum"
        if host in PRIMARY_SPEC_HOSTS or host.startswith(PRIMARY_SPEC_PREFIXES):
            return "primary_spec"
        if "/docs/" in path or path.endswith("/docs") or "/specification" in path or "/reference/" in path:
            return "primary_spec"

    # Fall back to adapter source_id classification
    if src in PRIMARY_FILING_SOURCES:
        return "primary_filing"
    if src in SCHOLARLY_SOURCES:
        return "scholarly"
    if src in ARCHIVE_SOURCES:
        return "archive_snapshot"
    if src in PRACTITIONER_FORUM_SOURCES:
        return "practitioner_forum"
    if src in PRIMARY_SPEC_SOURCES:
        return "primary_spec"

    return "secondary_web"


def annotate_envelope_tiers(env: Envelope) -> Envelope:
    """Populate source_tier on each citation and on the envelope itself."""
    updated_citations = []
    for c in env.citations:
        tier = c.source_tier or classify_source_tier(env.source, c.url)
        updated_citations.append(c.model_copy(update={"source_tier": tier}))

    env_tier = env.source_tier
    if not env_tier:
        if updated_citations:
            env_tier = updated_citations[0].source_tier
        else:
            url_hint = None
            if isinstance(env.data, dict):
                url_hint = env.data.get("final_url") or env.data.get("url")
            env_tier = classify_source_tier(env.source, str(url_hint) if url_hint else None)

    return env.model_copy(update={"source_tier": env_tier, "citations": updated_citations})
