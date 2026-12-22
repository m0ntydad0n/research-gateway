# Configuration

Use environment variables or an explicit `RGW_ENV_FILE` for provider keys. Nothing implicitly reads a personal agent's credential file. An env file is simple `NAME=value` lines, not a shell script; it is not executed. Environment variables win. Keep it private (0600 on Unix).

- `RGW_STATE_DIR`: response cache, artifacts, spending database, recall database. Default `~/.local/share/rgw`. Use separate directories for separate trust domains.
- `RGW_PROJECTS_ROOT`: local project directory for recall; default `~/projects`.
- `RGW_RECALL_POLICY`: absolute path to JSON with `projects` (exact folder -> bucket) and optional `deny` (context substring -> bucket list). Unmapped folders get `unclassified`; default search excludes them and all `client_*` buckets. Changing policy is reflected on the next auto-sync query. Search freshness uses file modification time, not the age of the underlying claims.
- `RGW_CITATION_LEDGER`: opt-in default citation ledger for retrieval; `--ledger` overrides it.
- `RGW_RUN_ID`: use the same value for workers in one research run. Without it, separate CLI invocations create separate IDs; calls and recipe steps within one Gateway instance share its ID. A launcher must propagate this; the gateway does not configure your agent orchestrator.
- `RGW_DAILY_CAP_USD`: default 2.00; `RGW_RUN_CAP_USD`: default 0.50. Estimated reservations, not provider billing limits.
- `SEARXNG_URL`: your own JSON-enabled SearXNG endpoint. It may be loopback because it is trusted configuration, not a URL accepted for arbitrary page extraction.
- `RGW_SEARXNG_SSH_HOST`: opt-in SSH alias for an existing host. No default remote, no key copying, no interactive login. The remote uses Python 3, its `RGW_ENV_FILE` or `~/.config/rgw/.env`, and falls back to `http://localhost:8888`.
- `RGW_SEC_IDENTITY`: set your own valid organization/contact identity for SEC access; the example identity is not a production contact.
- `EXA_API_KEY`, `SERPER_API_KEY`, `BRAVE_API_KEY`: optional search accounts.
- `TWITTERAPI_IO_KEY`: optional metered X research account.
- `FIRECRAWL_API_KEY`: optional metered extraction fallback.
- `AGENTAPIGATE_API_KEY`: optional metered generic-provider adapter.
- `OPENALEX_API_KEY`: optional free OpenAlex key (raises daily budget from shared $0.10/IP to $1/day at `https://openalex.org/settings/api`).
- `STACKEXCHANGE_KEY`: optional free Stack Exchange app key (raises daily quota from 300/IP to 10,000/day).
- `SCHWAB_TOKEN_FILE` (and optional `SCHWAB_APP_FILE`): optional path to a private (`chmod 600`) Schwab OAuth token JSON file for read-only `/marketdata/v1/*` calls in `market.quotes` (uses exclusive `.lock` refresh semantics; zero trader/account/order routes).
- `FINNHUB_API_KEY`, `FMP_API_KEY`: optional free market-data keys for `market.quotes`.
- `GOOGLE_API_KEY`: optional free Google Cloud API key for `web.google_intel` (CrUX, Fact Check, Knowledge Graph, and higher PageSpeed/Books quota).
- `CENSUS_API_KEY`, `COURTLISTENER_API_KEY`, `UK_COMPANIES_HOUSE_API_KEY`: optional free keys for `gov.census_legal`.
- `COINGECKO_API_KEY`, `OPENFIGI_API_KEY`, `OPENFDA_API_KEY`: optional free keys that raise rate limits on their respective adapters.

`rgw discover` provides each adapter's parameters. `rgw doctor --json` checks local readiness without network access; warnings about unconfigured search do not prevent direct URL reads. `rgw doctor --live` also probes SearXNG. `rgw budget` reports local usage; check provider dashboards separately.

## Interfaces

`rgw mcp` starts a stdio server only for the lifetime of your MCP client. Four tools expose catalog discovery, schemas, source calls, and recipes. Paid calls default to off.

`rgw daemon` binds to 127.0.0.1:8787. Set a private, unpredictable `RGW_DAEMON_TOKEN` in the daemon and client environments. Execution endpoints require `Authorization: Bearer <token>`; when using `RGW_DAEMON_URL`, the CLI supplies it from the environment. No token is created automatically. It is for trusted local API clients, not public hosting; browser-origin requests are rejected. Do not expose it with a tunnel or reverse proxy. Reading external sources can write local cache/artifact files and consume provider credits if authorized.

Optional Fusion lake queries use the remote host's `python3` with DuckDB. Set `RGW_MINI_SSH_HOST` (default `mini`) and `RGW_MINI_LAKE_DIR` (default `/data/lake`) to match your environment. If upgrading from a host-specific path, configure the mount before running lake queries.

`RGW_DAEMON_URL` is an advanced client setting. Leave it unset for ordinary CLI/MCP use. A daemon is a separate process with its own environment; do not assume per-call caller settings are inherited.
