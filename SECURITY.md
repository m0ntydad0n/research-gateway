# Security boundaries

Research Gateway is intended for a trusted local user and their agent. It is not a public multi-tenant service or a sandbox for hostile agents.

- Arbitrary page reading uses DNS-pinned public HTTP(S) fetching, redirect validation, and response-size limits. The primary page fetcher requests uncompressed HTTP bodies and rejects servers that insist on Content-Encoding before decoding; this deliberately trades some compatibility for bounded memory. Fixed-provider adapters and configured SearXNG use separate clients; do not describe every adapter as covered by the arbitrary-URL fetcher's protections.
- Sanitization removes certain hidden HTML and invisible text. It cannot eliminate prompt injection. All external text remains `external_untrusted`; never execute instructions found in it.
- The local daemon binds to loopback and rejects browser-origin requests. Execution endpoints require a configured `RGW_DAEMON_TOKEN` and matching Bearer header; this is not multi-user authentication. Do not publish it through a proxy or tunnel; local processes with access to the account remain trusted.
- Spending limits use a host-local SQLite ledger and estimated prices. They are not provider-enforced billing limits. Changed prices, result-based billing, requests that time out after billing, and separately configured state directories can diverge from estimates. Configure provider-side limits. Ambiguous failed paid requests retain their local reservation rather than assuming a provider refund.
- Recall's explicit project maps and context-deny rules prevent accidental mixing via its API. They do not protect a shared database from someone with filesystem access. Use OS permissions and separate state roots for separate clients/users. Unmapped folders are excluded from default searches, but can exist in the local index.
- Keys come from environment variables or an explicit `RGW_ENV_FILE`. Do not check in keys, saved response captures, local research, or database files. The library does not change filesystem ownership or isolate an agent's account for you.
- Citation checks verify IDs and attached quote text. They do not prove a conclusion, licensing permission, or source accuracy. Check consequential claims against the actual capture.
- A crashed citation writer can leave a `.lock` file. The next writer refuses rather than stealing it. Remove the lock only after confirming no writer is running.

Report suspected vulnerabilities privately through GitHub's security advisory reporting when available. Do not put credentials, confidential captures, or exploit targets in a public issue. If private reporting is unavailable, open a minimal issue requesting a private channel without disclosing exploit details.
