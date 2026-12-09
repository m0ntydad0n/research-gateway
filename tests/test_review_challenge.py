"""Adversarial tests written by the Claude reviewer (challenge round, 2026-12-09).

Run against both trees (baseline and candidate) with the candidate's hermetic conftest.
Each test documents its expected result on baseline vs candidate.
"""
from __future__ import annotations

import pathlib

import httpx
import pytest

from rgw.core.ledger_bridge import register_envelope_to_ledger
from rgw.core.models import Citation, Envelope
from rgw.core.router import Gateway
from rgw.core.ssrf import SafeHTTPResponse
from rgw.research import sources as S


def _draft(tmp_path: pathlib.Path, sid: int, url: str, claim: str) -> pathlib.Path:
    d = tmp_path / "draft.md"
    d.write_text(f"{claim} [{sid}].\n\nSources:\n[{sid}] {url}\n", encoding="utf-8")
    return d


def _verify_evidence(tmp_path, ledger, sid, url, claim):
    draft = _draft(tmp_path, sid, url, claim)
    return S.verify_draft(draft, S.load_ledger(ledger)["sources"], require_evidence=True)


# ---------------------------------------------------------------------------
# X-1  REGRESSION: B-02 makes `verify --evidence` fail every structured-data source
# registered through `rgw call ... --ledger` (FRED/BLS/SEC/eCFR...).  The bridge marks
# every non-web.read envelope retrieved_body=False, so the new "never read" check fires
# for the data the gateway itself returned.  Baseline: passes.  Candidate: fails.
# ---------------------------------------------------------------------------
def test_x1_structured_call_source_still_passes_evidence_gate(tmp_path, monkeypatch):
    csv_body = "observation_date,CPIAUCSL\n2026-08-01,335.9\n2026-09-01,336.6\n2026-10-01,337.476\n"

    def fake_get(url, *a, **kw):
        return httpx.Response(200, text=csv_body, headers={"content-type": "text/csv"},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr("rgw.adapters.tier1.company_finance.httpx.get", fake_get)
    gw = Gateway(state_dir=tmp_path / "state", daemon_url="")
    ledger = tmp_path / "ledger.json"
    env = gw.call("macro.fred", {"series_id": "CPI"}, no_cache=True, ledger_path=ledger)
    assert env.ok, env.error
    sid = env.data["ledger_ids"][0]["id"]
    url = env.data["ledger_ids"][0]["url"]
    # Documented flow: quote --from the saved `rgw call` output (entry has no artifact).
    S.attach_quote(ledger, sid, "Latest: 2026-10-01 = 337.476", env.markdown)
    code, errors, _ = _verify_evidence(tmp_path, ledger, sid, url, "CPI-U (SA) was 337.476 in October 2026")
    assert code == 0, errors


# ---------------------------------------------------------------------------
# X-2  NOT FIXED: B-01 is bypassable by ordering.  Quote a search-registered id with text
# from ANY file (allowed: no artifact yet), then read the real page through rgw.  The read
# upgrades the entry to retrieved_body=True with an artifact that does not contain the
# quote, and `verify --evidence` passes.  Fails on baseline and candidate.
# ---------------------------------------------------------------------------
def test_x2_quote_attached_before_read_must_match_the_read_artifact(tmp_path, monkeypatch):
    url = "https://example.com/post"
    ledger = tmp_path / "ledger.json"
    search_env = Envelope(ok=True, source="search.searxng", citations=[Citation(url=url, title="Post")],
                          data={"items": [{"url": url}]}, markdown="1. Post").finalize()
    sid = register_envelope_to_ledger(search_env, ledger)[0]["id"]
    # Evidence lifted from a different page.
    S.attach_quote(ledger, sid, "the moon is made of green cheese",
                   "A different site claims the moon is made of green cheese.")

    page = (b"# Post\n\n" + b"This page discusses quarterly revenue and says nothing about astronomy at all. " * 6)

    def fake_safe_fetch(u, **kw):
        return SafeHTTPResponse(url=u, status_code=200, headers={"content-type": "text/markdown"},
                                content=page, pinned_ip="93.184.216.34", redirects=[])

    monkeypatch.setattr("rgw.extract.pipeline.safe_fetch", fake_safe_fetch)
    gw = Gateway(state_dir=tmp_path / "state", daemon_url="")
    read_env = gw.read(url, ledger_path=ledger, no_cache=True)
    assert read_env.ok and read_env.data["ledger_ids"][0]["retrieved_body"] is True
    code, errors, _ = _verify_evidence(tmp_path, ledger, sid, url, "The moon is made of green cheese")
    assert code != 0, "a quote the read page does not contain passed verify --evidence"


# ---------------------------------------------------------------------------
# X-3  MISLEADING (new in candidate, B-05): a redirect binds the FINAL page's body to the
# requested URL's id, but that entry keeps no record of which URL was actually read, so
# `render --style evidence` attributes the final page's text to the requested URL.
# ---------------------------------------------------------------------------
def test_x3_redirect_upgrade_records_what_was_actually_read(tmp_path, monkeypatch):
    requested = "https://news.example.com/article-123"
    final = "https://news.example.com/"
    ledger = tmp_path / "ledger.json"
    search_env = Envelope(ok=True, source="search.searxng", citations=[Citation(url=requested, title="Article")],
                          data={}, markdown="1. Article").finalize()
    sid = register_envelope_to_ledger(search_env, ledger)[0]["id"]
    page = b"# Home\n\n" + b"Welcome to the front page with today's unrelated headlines and site navigation. " * 6

    def fake_safe_fetch(u, **kw):  # deleted article -> 301 to the homepage
        return SafeHTTPResponse(url=final, status_code=200, headers={"content-type": "text/markdown"},
                                content=page, pinned_ip="93.184.216.34", redirects=[requested])

    monkeypatch.setattr("rgw.extract.pipeline.safe_fetch", fake_safe_fetch)
    gw = Gateway(state_dir=tmp_path / "state", daemon_url="")
    gw.read(requested, ledger_path=ledger, no_cache=True)
    entry = next(s for s in S.load_ledger(ledger)["sources"] if s["id"] == sid)
    if entry.get("retrieved_body"):
        assert any(final.rstrip("/") in str(v) for k, v in entry.items() if k != "url"), (
            f"[{sid}] {requested} now claims a read body, but nothing records that the body is {final}: {entry}")


# ---------------------------------------------------------------------------
# X-4  MISLEADING (C-06 marker): the deep-read marker reports the size of the already
# truncated read view ("of 8xxx chars"), not the page size.
# ---------------------------------------------------------------------------
def test_x4_topic_sweep_deep_read_marker_reports_page_size():
    from rgw.recipes.workflows import recipe_topic_sweep

    url = "https://example.com/long"
    view = "x" * 8000 + "\n\n[... truncated at 8000 chars; full text at /tmp/art.md]"

    class FakeGW:
        def search(self, *a, **k):
            return Envelope(ok=True, source="search.searxng", citations=[Citation(url=url, title="Long")],
                            data={"items": [{"url": url}]}, markdown="# web").finalize()

        def call(self, *a, **k):
            return Envelope(ok=True, source="hn.search", markdown="# hn").finalize()

        def read(self, *a, **k):
            return Envelope(ok=True, source="web.read", raw_artifact_path="/tmp/art.md",
                            data={"chars": 30000, "truncated": True}, markdown=view).finalize()

    env = recipe_topic_sweep(FakeGW(), topic="t", read_top=1)
    assert "of 30000 chars" in env.markdown or "of 30,000" in env.markdown, \
        [ln for ln in env.markdown.splitlines() if "truncated at 4000" in ln]
