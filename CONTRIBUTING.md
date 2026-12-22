# Contributing

Use Python 3.11+ and an isolated environment. Install `.[dev,fusion]` for the full suite (`.[dev]` skips only the DuckDB tests), run `ty check src --error-on-warning`, `python -m pytest -q`, `python -m build`, and `python -m pip_audit --local`. Do not use live paid APIs in tests.

New adapters need a catalog entry, bounded/validated parameters, honest cost estimates, failure handling, citation provenance, and deterministic mocked tests. Use `rgw.core.replies.records` for JSON result lists. Test an explicit empty result separately from a missing list, a provider error with HTTP 200, and a clipped result. Preserve provider-specific empty responses only with a fixture. Treat all response text as untrusted. A search result is not a retrieved article. Document API terms and limitations without promising permanent free access.

Add a regression test before fixing a bug. Use synthetic fixtures, never client data or account credentials. Describe the user-visible change and its limits in your pull request. Submitting code implies you have the right to contribute it under this project's license; retain third-party notices.
