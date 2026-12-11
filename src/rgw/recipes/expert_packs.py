"""Declarative domain packs, anti-slop URL triage, and browser-handoff rules for recipe.expert_scan.

Pure stdlib, zero external dependencies. Encodes empirically verified 2026 access boundaries:
- Work-first personal sites, native-Markdown/SSR partner directories, and empirical teardown hubs
  are prioritized for $0 rgw.read deep extraction.
- WAF-blocked / JS-SPA visual galleries route cleanly into visual_handoff (browser_exec_screenshot)
  instead of wasting direct reads or building brittle scrapers.
- Login-walled networks (LinkedIn, 99designs) route to pivot_name_to_personal_site.
- Verified dead/sunset platforms are excluded from deep reads.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

VALID_MODES: tuple[str, ...] = ("craft", "practitioners", "both")

EXPERT_DOMAIN_PACKS: dict[str, dict[str, Any]] = {
    "design": {
        "label": "UX, UI & Web Design",
        "keywords": {
            "ux", "ui", "design", "designer", "figma", "webflow", "framer", "brand",
            "branding", "website", "landing", "checkout", "booking", "hospitality",
            "mobile", "typography", "color", "palette", "prototype", "wireframe",
            "navigation", "accessibility", "layout", "redesign",
        },
        "craft_domains": [
            "framer.com",
            "webflow.com",
            "contra.com",
            "baymard.com",
            "nngroup.com",
            "goodui.org",
            "growth.design",
            "nicelydone.club",
            "land-book.com",
            "siteinspire.com",
            "curated.design",
        ],
        "practitioner_domains": [
            "contra.com",
            "framer.com",
            "webflow.com",
            "clutch.co",
            "designrush.com",
            "adplist.org",
            "mentorcruise.com",
        ],
        "feeds": [
            "https://www.nngroup.com/feed/rss/",
            "https://www.smashingmagazine.com/feed/",
        ],
        "youtube_channels": ["@NNgroup", "@Figma"],
        "free_adapters": ("reddit", "youtube", "stackexchange", "podcasts"),
        "se_site": "ux",
        "serper_primary": "framer.com/@",
    },
    "engineering": {
        "label": "Software, Systems & AI Engineering",
        "keywords": {
            "api", "backend", "frontend", "architecture", "distributed", "database",
            "postgres", "sqlite", "rust", "python", "typescript", "nextjs", "react",
            "infra", "kubernetes", "compiler", "llm", "agent", "workflow", "automation",
            "n8n", "devops", "security", "performance", "latency", "sdk", "cli",
        },
        "craft_domains": [
            "lobste.rs",
            "n8n.io",
            "github.com",
            "simonwillison.net",
            "newsletter.pragmaticengineer.com",
        ],
        "practitioner_domains": [
            "vercel.com",
            "contra.com",
            "mentorcruise.com",
            "clutch.co",
            "toptal.com",
        ],
        "feeds": [
            "https://lobste.rs/rss",
            "https://newsletter.pragmaticengineer.com/feed",
        ],
        "youtube_channels": ["@AndrejKarpathy", "@ByteByteGo", "@Computerphile"],
        "discourse_forum": "python",
        "free_adapters": ("github", "github_users", "hn_show", "stackexchange", "discourse", "podcasts", "reddit", "bluesky", "huggingface"),
        "se_site": "stackoverflow",
        "serper_primary": "vercel.com/partners/solution-partners",
    },
    "dataviz": {
        "label": "Data Visualization, Analytics & Data Journalism",
        "keywords": {
            "d3", "dataviz", "visualization", "chart", "charts", "journalism",
            "observable", "vega", "plotly", "tableau", "datawrapper", "map",
            "choropleth", "infographic", "scrollytelling", "interactive", "dashboard",
            "statistics", "analytics", "dataset", "notebook", "kaggle",
        },
        "craft_domains": [
            "pudding.cool",
            "flowingdata.com",
            "informationisbeautifulawards.com",
            "observablehq.com",
            "datawrapper.de",
        ],
        "practitioner_domains": [
            "contra.com",
            "github.com",
            "observablehq.com",
        ],
        "feeds": [
            "https://flowingdata.com/feed/",
            "https://pudding.cool/rss.xml",
        ],
        "youtube_channels": ["@3blue1brown", "@StatQuest"],
        "discourse_forum": "julia",
        "free_adapters": ("github", "github_users", "hn_show", "stackexchange", "discourse", "podcasts", "bluesky", "reddit", "youtube"),
        "se_site": "datascience",
        "serper_primary": "flowingdata.com",
    },
    "growth": {
        "label": "Growth, SEO, CRO & Acquisition",
        "keywords": {
            "seo", "aeo", "geo", "cro", "conversion", "growth", "marketing",
            "acquisition", "funnel", "retention", "pricing", "onboarding",
            "copywriting", "attribution", "paid", "ads", "experiment", "ab",
        },
        "craft_domains": [
            "goodui.org",
            "baymard.com",
            "growth.design",
            "cxl.com",
        ],
        "practitioner_domains": [
            "growthmentor.com",
            "intro.co",
            "contra.com",
            "clutch.co",
            "sortlist.com",
        ],
        "feeds": [
            "https://cxl.com/blog/feed/",
        ],
        "youtube_channels": ["@AhrefsCom", "@LennysPodcast"],
        "free_adapters": ("reddit", "youtube", "podcasts", "hn"),
        "serper_primary": "growthmentor.com/mentors",
    },
    "product": {
        "label": "Product Strategy, Leadership & Fractional Advisory",
        "keywords": {
            "product", "pm", "roadmap", "marketplace", "strategy", "fractional",
            "advisor", "executive", "b2b", "saas", "discovery", "positioning",
            "gtm", "monetization", "packaging", "plg", "activation",
        },
        "craft_domains": [
            "growth.design",
            "baymard.com",
            "nngroup.com",
            "lennysnewsletter.com",
        ],
        "practitioner_domains": [
            "growthmentor.com",
            "mentorcruise.com",
            "intro.co",
            "adplist.org",
            "gofractional.com",
        ],
        "feeds": [
            "https://www.lennysnewsletter.com/feed",
        ],
        "youtube_channels": ["@LennysPodcast", "@ycombinator"],
        "free_adapters": ("hn", "reddit", "youtube", "podcasts"),
        "serper_primary": "growthmentor.com/mentors",
    },
    "trades": {
        "label": "Hardware, Physical Crafts & Specialized Trades",
        "keywords": {
            "woodworking", "carpentry", "hardware", "pcb", "electronics", "repair",
            "diy", "3d", "cad", "cnc", "machining", "lighting", "wiring",
            "plumbing", "hvac", "solar", "gardening", "soil", "hydroponics",
            "automotive", "mechanical", "soldering", "fabrication",
        },
        "craft_domains": [
            "ifixit.com",
            "hackaday.com",
            "woodworking.stackexchange.com",
            "diy.stackexchange.com",
            "electronics.stackexchange.com",
        ],
        "practitioner_domains": [
            "clutch.co",
            "goodfirms.co",
        ],
        "feeds": [
            "https://hackaday.com/feed/",
            "https://woodworking.stackexchange.com/feeds",
        ],
        "youtube_channels": ["@iFixit", "@EEVblog", "@StuffMadeHere"],
        "discourse_forum": "homeassistant",
        "free_adapters": ("reddit", "youtube", "stackexchange", "discourse", "podcasts"),
        "se_site": "diy",
        "serper_primary": "ifixit.com/Guide",
    },
    "general": {
        "label": "Cross-Domain Practitioners & Case Studies",
        "keywords": set(),
        "craft_domains": [
            "contra.com",
            "baymard.com",
            "nngroup.com",
            "pudding.cool",
            "ifixit.com",
            "hackaday.com",
        ],
        "practitioner_domains": [
            "contra.com",
            "growthmentor.com",
            "mentorcruise.com",
            "intro.co",
            "clutch.co",
            "gofractional.com",
        ],
        "feeds": [],
        "youtube_channels": ["@ycombinator", "@LennysPodcast"],
        "free_adapters": ("reddit", "youtube", "podcasts", "hn"),
        "serper_primary": "contra.com",
    },
}

VALID_DOMAINS: tuple[str, ...] = ("auto",) + tuple(EXPERT_DOMAIN_PACKS.keys())

# Hosts that are visual-first, JS-SPA shells (<400 chars), or WAF-blocked (HTTP 403/202).
# Route these to visual_handoff (browser_exec_screenshot) rather than scraping via gw.read.
VISUAL_OR_WAF_HOSTS: frozenset[str] = frozenset({
    "behance.net",
    "dribbble.com",
    "awwwards.com",
    "mobbin.com",
    "figma.com",
    "layers.to",
    "builtformars.com",
    "codepen.io",
    "observablehq.com",
    "public.tableau.com",
    "kaggle.com",
    "app.datawrapper.de",
    "printables.com",
    "instructables.com",
    "hackaday.io",
    "upwork.com",
    "fiverr.com",
    "pageflows.com",
    "refero.design",
    "cosmos.so",
    "recent.design",
    "godly.website",
    "malt.com",
    "gun.io",
    "guru.com",
    "clarity.fm",
    "producthunt.com",
})

# Login-walled profile networks: never scrape; pivot discovered expert names to personal sites.
LOGIN_WALL_HOSTS: frozenset[str] = frozenset({
    "linkedin.com",
    "99designs.com",
})

# Empirically dead, sunset, or pivoted platforms (verified Dec 2026): exclude from deep reads.
DEAD_OR_SUNSET_HOSTS: frozenset[str] = frozenset({
    "read.cv",
    "bolster.com",
    "platocommunity.substack.com",
    "superpeer.com",
    "polywork.com",
    "workingnotworking.com",
})

# Agency directories whose top listings include paid Sponsored placements.
SPONSORED_DIRECTORY_HOSTS: frozenset[str] = frozenset({
    "clutch.co",
    "designrush.com",
})

# Hosts that signal concept/staging mockups or unverified agent-SEO content (down-rank, warn).
CONCEPT_OR_SLOP_SUFFIXES: tuple[str, ...] = (
    ".figma.site",
    "-concept.vercel.app",
)
AGENT_SEO_WARN_HOSTS: frozenset[str] = frozenset({
    "hashnode.com",
})

_HN_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "the", "and", "or", "for", "of", "in", "on", "to", "with", "by", "how",
    "best", "top", "good", "great", "expert", "experts", "specialist", "consultant",
    "designer", "designers", "agency", "freelance", "freelancer", "inspiration",
    "examples", "example", "interactive", "platform", "website", "site", "sites",
    "real", "human", "people", "doing", "things", "work",
})

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9.+#-]*")


def parse_url_safe(url: str):
    """Parse an untrusted URL safely, returning None on malformed syntax/ports/IPv6 brackets."""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None
    try:
        parsed = urlparse(text)
        _ = parsed.port  # validates numeric port range
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    return parsed


def normalize_url_key(url: str) -> str | None:
    """Canonical deduplication key: lowercase scheme/host, strip default port & fragment, keep path/query."""
    parsed = parse_url_safe(url)
    if parsed is None:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _normalize_host(url: str) -> str:
    parsed = parse_url_safe(url)
    if parsed is None:
        return ""
    host = (parsed.hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches(host: str, domain_set: frozenset[str]) -> bool:
    if not host:
        return False
    if host in domain_set:
        return True
    return any(host.endswith("." + d) for d in domain_set)


def resolve_domain(topic: str, requested_domain: str = "auto") -> str:
    """Resolve a requested domain or infer the best domain pack from topic keywords."""
    d = (requested_domain or "auto").strip().lower()
    if d != "auto":
        if d not in EXPERT_DOMAIN_PACKS:
            raise ValueError(f"Unsupported domain {requested_domain!r}. Accepted: {', '.join(VALID_DOMAINS)}")
        return d
    tokens = set(_WORD_RE.findall((topic or "").lower()))
    best_domain = "general"
    best_score = 0
    for name, pack in EXPERT_DOMAIN_PACKS.items():
        if name == "general":
            continue
        score = len(tokens & pack["keywords"])
        if score > best_score:
            best_score = score
            best_domain = name
    return best_domain


def pack_domains_for_mode(pack: dict[str, Any], mode: str) -> list[str]:
    """Return deduplicated include_domains list for craft | practitioners | both."""
    m = (mode or "both").strip().lower()
    if m == "craft":
        raw = list(pack["craft_domains"])
    elif m == "practitioners":
        raw = list(pack["practitioner_domains"])
    elif m == "both":
        raw = list(pack["craft_domains"]) + list(pack["practitioner_domains"])
    else:
        raise ValueError(f"Unsupported mode {mode!r}. Accepted: {', '.join(VALID_MODES)}")
    seen: set[str] = set()
    out: list[str] = []
    for d in raw:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def distill_hn_query(topic: str, max_terms: int = 3) -> str:
    """Distill long natural-language topics into 2-3 keywords for HN Algolia AND search."""
    words = _WORD_RE.findall((topic or "").lower())
    filtered = [w for w in words if w not in _HN_STOPWORDS and len(w) >= 2]
    if not filtered:
        filtered = [w for w in words if len(w) >= 2]
    seen: set[str] = set()
    out: list[str] = []
    for w in filtered:
        if w not in seen:
            seen.add(w)
            out.append(w)
        if len(out) >= max_terms:
            break
    return " ".join(out) or (topic or "").strip()


def classify_discovered_url(url: str, title: str = "") -> dict[str, Any]:
    """Classify a discovered URL for deep-read eligibility, anti-slop warnings, and handoff routing."""
    parsed = parse_url_safe(url)
    if parsed is None:
        return {
            "url": str(url),
            "host": "",
            "disposition": "exclude_invalid",
            "readable": False,
            "priority": -200,
            "reason": "malformed_url",
            "recommended_action": "skip_malformed_url",
            "warnings": ["Malformed or non-http(s) URL (excluded)"],
        }
    host = (parsed.hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").lower()
    warnings: list[str] = []

    if _host_matches(host, DEAD_OR_SUNSET_HOSTS):
        return {
            "url": url,
            "host": host,
            "disposition": "exclude_dead",
            "readable": False,
            "priority": -100,
            "reason": "dead_or_sunset_platform",
            "recommended_action": "skip_dead_platform",
            "warnings": ["Verified dead/sunset platform (excluded)"],
        }

    if _host_matches(host, LOGIN_WALL_HOSTS):
        return {
            "url": url,
            "host": host,
            "disposition": "handoff",
            "readable": False,
            "priority": -50,
            "reason": "login_wall_skip_scrape",
            "recommended_action": "pivot_name_to_personal_site",
            "warnings": ["Login-walled profile host; pivot practitioner name to personal site or live work"],
        }

    if _host_matches(host, VISUAL_OR_WAF_HOSTS):
        return {
            "url": url,
            "host": host,
            "disposition": "handoff",
            "readable": False,
            "priority": -10,
            "reason": "visual_or_waf_gallery",
            "recommended_action": "browser_exec_screenshot",
            "warnings": ["Visual/JS-SPA or WAF-blocked gallery; inspect via browser_exec + vision"],
        }

    # Search/tag index pages have low artifact density compared to individual case studies/profiles
    if any(seg in path for seg in ("/search/", "/tag/", "/tags/")):
        warnings.append("Index/search listing URL rather than individual practitioner artifact")
        priority = 10
    else:
        priority = 50

    if _host_matches(host, SPONSORED_DIRECTORY_HOSTS):
        warnings.append("Directory includes Sponsored placements; verify non-sponsored reviews and budgets")
        priority -= 5

    if any(host.endswith(suf) for suf in CONCEPT_OR_SLOP_SUFFIXES) or "concept" in host:
        warnings.append("Staging/concept host; verify live production client domain before citing as shipped craft")
        priority -= 30

    if _host_matches(host, AGENT_SEO_WARN_HOSTS):
        warnings.append("Open blogging platform with high agent-SEO noise; verify author provenance off-platform")
        priority -= 25

    if title and "sponsored" in title.lower():
        warnings.append("Title indicates sponsored placement")
        priority -= 20

    return {
        "url": url,
        "host": host,
        "disposition": "read",
        "readable": True,
        "priority": priority,
        "reason": None,
        "recommended_action": None,
        "warnings": warnings,
    }
