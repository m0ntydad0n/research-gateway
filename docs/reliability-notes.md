# Reliability notes

This cleanup preserves the CLI, source catalog, default paid refusal, and local SQLite storage. It adds no dependencies or services.

## Corrected behavior

- The Chrome-TLS fallback now sets session options on the session, not on a request wrapper that rejects them. DNS pinning, redirect checks, proxy suppression and the body-size cap remain in place.
- Generic source calls and recipes honor configured daemon routing. Execution and spending stay with the daemon instead of silently mixing local and remote state.
- Caller run IDs reach daemon calls and recipe children. Recipe requests do not mutate the shared gateway's run ID. Across separate CLI processes, use the same `RGW_RUN_ID` for one logical research run.
- Missing or invalid AgentAPIGate billing metadata is an error, not a zero-dollar success. The conservative reservation remains; an explicit finite, nonnegative cost is accepted.
- Citation merging uses registration's URL identity rules. An apex domain and its `www` subdomain are not assumed equivalent.
- A later body capture upgrades a metadata-only source while keeping the artifact and content hash together. With multiple body captures, the first body capture wins; quotes remain a union. This is not a full capture-history model, and a source-level hash does not prove that every unioned quote belongs to that particular capture.
- Plans can cite sources absent from the synthesis. Their numeric IDs refer to `master.ledger.json` / `master-idmap.json`; synthesis still uses its cited-only ledger.
- Non-object or malformed JSON parameters produce a usage error in the CLI or HTTP 400 in the daemon, rather than an internal traceback.

## Boundaries

These are bounded fixes, not security certification. Provider billing and live paid APIs are not verified by synthetic tests. Cost fields on cached envelopes describe the original capture; consult the spend ledger for new debits. Separate state directories do not share budget enforcement.

The generated finalizer points to the installation that created it. Keep that environment available and use its Python through `PYTHON_BIN` when needed. Moving or deleting the installation requires regenerating the scaffold or updating its script path. Citation validation checks IDs and stored evidence presence; it does not establish that a claim is true, or substantively verify a build plan.

More source adapters, a resident browser, vector database, orchestration framework, and default OCR/model downloads are not part of this cleanup.
