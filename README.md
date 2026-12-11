# Research Gateway

Research tools for AI agents, with an evidence trail.

Research Gateway (`rgw`) reads public pages and documents, calls structured data sources, searches prior local research, and helps turn evidence into cited reports and build plans. It is a Python CLI first, with optional MCP and local HTTP interfaces. No hosted account or always-running service is required for the offline example or direct public-page reading.

## Use it with your AI agent

Ask your agent:

> Install Research Gateway from this repository in an isolated environment. Run `rgw doctor --json`, then the offline example. For my research question, inspect previous work and the code first, collect sources into separate citation ledgers, identify evidence gaps, and produce a cited recommendation and a build plan. Do not enable paid calls or publish anything without my approval.

The portable skill lives in [skills/research-gateway/SKILL.md](skills/research-gateway/SKILL.md). With a compatible Skills CLI:

```sh
npx skills add m0ntydad0n/research-gateway
```

Shell-capable agents can start with `rgw guide`. MCP clients can use the [stdio configuration](.mcp.json). Hermes users can optionally install the [native web-provider bridge](integrations/hermes/README.md). The gateway itself does not require Hermes or an LLM subscription.

## Try it without API keys

Python 3.11 or newer; macOS or Linux. The generated `finalize.sh` requires Bash. Install from GitHub (this project is not published on PyPI):

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install "git+https://github.com/m0ntydad0n/research-gateway.git"
rgw doctor --json
rgw quickstart --example --out rgw-example --json
```

Open `rgw-example/review.html`. The example creates a synthetic source, attaches a matching quote, verifies citations, and renders a report and plan. It makes no network requests or API calls. It is a demonstration, not real research evidence.

Reading a public URL needs network access but no gateway subscription:

```sh
rgw read https://example.com --format json
rgw read https://example.com --ledger evidence/ledger.json
rgw call web.docs_scan -P url=https://developers.cloudflare.com/fundamentals -P query="markdown for agents" -P max_pages=2
rgw call github.issues_prs -P repo=pytest-dev/pytest -P query=monkeypatch -P trusted_only=true
```

Some sites block automated access or require JavaScript/login. Those still need an appropriate browser or authorized alternative; `rgw` does not solve access challenges.

## What is included

- 62 source adapters: public web, Google Web/UX APIs (`web.google_intel`: PageSpeed, CrUX, Fact Check, Knowledge Graph, Books), RSS/Atom feeds, SEC EDGAR filings & XBRL, GLEIF LEI detail/Level 2 relationships, U.S. financial regulators (`finance.regulators`: FDIC BankFind/Call Reports, CFPB complaints, CFTC COT, FINRA OTC, OpenFIGI), read-only market quotes/history/options (`market.quotes`: Schwab Market Data OAuth / Finnhub / FMP), ATS job boards, global macro & FX (`macro.global`: World Bank, IMF, ECB, BIS, OECD, Frankfurter), U.S. federal/regulatory/health/legal/census data (`gov` pack: Federal Register, eCFR, USAspending, ProPublica 990s, BLS timeseries & QCEW, Treasury Fiscal Data, `health.fda_trials` ClinicalTrials.gov/openFDA, `gov.census_legal` Census ACS/CourtListener/UK Companies House), developer tools & package registries, Stack Exchange Q&A & top answerers (`qa.stackexchange`), SSRF-hardened Discourse forums (`forum.discourse`), GitHub repo/code/user search, AI hub (`ai.huggingface`), academic & knowledge indexes (OpenAlex works & authors, PubMed/PMC JATS, arXiv, Crossref, Wikidata `research.wikidata`, Open Library `books.openlibrary`), spot crypto (`crypto.coingecko`, `crypto.defillama`), podcasts (`media.podcasts`), public discussions (Reddit/YouTube/HN/Bluesky), archives, and optional metered providers (Exa, Brave, Serper verticals).
- Five multi-source workflows: company dossier, topic sweep, parallel URL reading, academic scan, and human-expert inspiration scan (`expert_scan`).
- Page extraction: native Markdown when offered, HTML extraction, PDF conversion, and a Chrome-TLS fallback. Other document formats depend on installed MarkItDown extras.
- Developer-documentation discovery and GitHub issue/PR retrieval with author-association metadata.
- SQLite response caching, compact output with full-text artifacts, and an estimated-spend ledger.
- Local Markdown recall with explicit project buckets and context-deny rules.
- Citation registration, quote matching, ledger merging, synthesis verification, research scaffolding, and a self-contained HTML review page.
- Optional four-tool MCP server, loopback HTTP API, and Hermes web-provider integration.

List exact source schemas and estimated prices:

```sh
rgw discover
rgw discover --pack academic
rgw recipes
rgw quote search.exa --calls 10
```

## A research-to-build workflow

```sh
rgw-init storage-choice --topic "Which storage approach fits this application?" --streams 2 --out-dir storage-research
rgw read https://www.sqlite.org/wal.html --ledger storage-research/streams/A/ledger.json --format json
```

Use the returned source ID to attach a short supporting quote. It is checked against the page that source read:

```sh
rgw-citations --ledger storage-research/streams/A/ledger.json quote 1 --text "EXACT WORDING FROM THE CAPTURE"
```

Write findings in `SYNTHESIS.tokens.md` using citations such as `{A1}`. Complete `PLAN.md`: verified facts, evidence gaps, tradeoffs, tests, cost, and rollback. Then:

```sh
bash storage-research/finalize.sh
```

The finalizer merges ledgers, verifies citation identity and saved quotes, and creates `review.html`. It does not write your conclusions, perform an adversarial review, or verify the plan's substance. Those are the researcher's job. See [the workflow guide](docs/research-workflow.md).

## Configuration and costs

Direct public-data adapters have no gateway per-call fee, but providers impose their own access requirements, quotas, terms, and availability limits. Search needs your own SearXNG instance or provider key. Metered providers use your account directly; no intermediary markup.

```sh
export SEARXNG_URL=http://127.0.0.1:8888
rgw search "SQLite WAL limitations" --provider searxng
```

For metered search, set `EXA_API_KEY`, `SERPER_API_KEY`, or `BRAVE_API_KEY` in your environment, or use an explicit private `RGW_ENV_FILE`. Never commit that file. `--allow-paid` permits paid/free-credit calls:

```sh
export RGW_RUN_ID=storage-research
export RGW_DAILY_CAP_USD=2.00
export RGW_RUN_CAP_USD=0.50
rgw search "SQLite WAL limitations" --allow-paid
rgw budget --run-id storage-research
```

These are local limits on estimated usage, not a provider billing guarantee or a shared limit across machines. Share the state directory and run ID between trusted workers on the same host. Use provider-side limits too. See [configuration](docs/configuration.md) and [security boundaries](SECURITY.md).

## Prior-research recall

Point `RGW_PROJECTS_ROOT` at a directory whose children are your projects. Copy [the synthetic policy example](examples/recall-policy.json), map exact folder names to buckets, and set `RGW_RECALL_POLICY` to its absolute path.

```sh
rgw recall-index
rgw recall "storage" --format json
rgw recall "storage" --venture client_acme --format json
```

Unmapped projects and `client_*` buckets are excluded from default results. Context-deny rules can block even explicitly requested buckets. This prevents accidental mixing through the recall API; it is not a filesystem sandbox or protection from a process that can read the SQLite database directly.

## Development

```sh
python -m pip install -e ".[dev]"
python -m pytest -q
python -m build
python -m pip_audit --local
```

Tests use synthetic data and mocked provider responses, not paid APIs. CI tests Python 3.11 and 3.14, builds distributions, and exercises the installed wheel. Provider behavior can change independently of this code.

## Limits worth knowing

Source labels are heuristics, not authority. `scholarly` includes preprints and does not establish peer review. A maintainer-authored issue is still untrusted content. A quote check proves text matching, not that the source supports your interpretation. Multi-source summaries are conservatively marked as not having retrieved each linked page; read consequential URLs separately.

The public release includes code and synthetic examples only: no private research corpus, credentials, cached source captures, or personal project configuration.

## License

Apache-2.0 for original gateway code. Adapted Hermes citation tooling retains its MIT notice; see [NOTICE](NOTICE) and [licenses](licenses/). Retrieved content and third-party API access remain subject to their own terms.
