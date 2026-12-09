"""Regression tests for confirmation finding N-1/m1 (snippet marker through recipes, listings and merges)."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

from rgw.core.ledger_bridge import register_envelope_to_ledger
from rgw.core.models import Citation, Envelope
from rgw.core.router import Gateway
from rgw.core.ssrf import SafeHTTPResponse
from rgw.research import sources as S

URL = "https://example.com/okapi"
SNIPPET = "The okapi is also known as the forest giraffe or zebra giraffe"


def _draft(tmp_path, sid, url=URL):
    d = tmp_path / "draft.md"
    d.write_text(f"The okapi is called the forest giraffe [{sid}].\n\n## Sources\n\n[{sid}] {url}\n", encoding="utf-8")
    return d


def _verify(tmp_path, ledger, sid, strict=True, url=URL):
    return S.verify_draft(_draft(tmp_path, sid, url), S.load_ledger(ledger)["sources"], strict=strict, require_evidence=True)


def _search_env(url=URL):
    return Envelope(ok=True, source="search.searxng", citations=[Citation(url=url, title="Okapi", snippet=SNIPPET)],
                    data={"items": [{"url": url, "snippet": SNIPPET}]},
                    markdown=f"1. Okapi\n   URL: {url}\n   {SNIPPET}").finalize()


def test_p1_recipe_topic_sweep_registers_search_urls_without_snippet_marker(tmp_path, monkeypatch):
    def fake_search(self, *a, **k):
        return _search_env()

    def fake_call(self, src, *a, **k):
        return Envelope(ok=False, source=src, error="offline").finalize()

    def fake_read(self, url, *a, **k):
        return Envelope(ok=False, source="web.read", error="offline").finalize()

    monkeypatch.setattr(Gateway, "search", fake_search)
    monkeypatch.setattr(Gateway, "call", fake_call)
    monkeypatch.setattr(Gateway, "read", fake_read)
    gw = Gateway(state_dir=tmp_path / "state", daemon_url="")
    ledger = tmp_path / "ledger.json"
    env = gw.recipe("topic_sweep", {"topic": "okapi"}, ledger_path=ledger)
    assert env.ok
    sid = env.data["ledger_ids"][0]["id"]
    entry = S.load_ledger(ledger)["sources"][0]
    assert entry.get("snippet_only") and entry["retrieved_body"] is False
    S.attach_quote(ledger, sid, "also known as the forest giraffe", env.markdown)  # snippet text from recipe output
    code, errors, _ = _verify(tmp_path, ledger, sid)
    assert code != 0, errors  # snippet-only quote must fail the strict evidence gate


def test_p2_listing_calls_hn_reddit_not_marked(tmp_path):
    ledger = tmp_path / "l.json"
    for src in ("hn.search", "social.reddit_public", "social.reddit_search", "web.feed_read"):
        env = Envelope(ok=True, source=src, citations=[Citation(url=f"https://ex.com/{src}", title="t")],
                       markdown=SNIPPET).finalize()
        register_envelope_to_ledger(env, ledger)
    assert all(s.get("snippet_only") for s in S.load_ledger(ledger)["sources"])


def test_p3_merge_drops_snippet_marker_by_stream_order(tmp_path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    register_envelope_to_ledger(Envelope(ok=True, source="social.reddit_public",
                                         citations=[Citation(url=URL, title="t")], markdown="x").finalize(), a)
    sid = register_envelope_to_ledger(_search_env(), b)[0]["id"]
    S.attach_quote(b, sid, "also known as the forest giraffe", SNIPPET)
    assert _verify(tmp_path, b, sid)[0] != 0  # alone: blocked
    merge = pathlib.Path(S.__file__).with_name("merge_ledgers.py")
    out, idm = tmp_path / "m.json", tmp_path / "m.map"
    subprocess.run([sys.executable, str(merge), str(out), str(idm), f"A={a}", f"B={b}"], check=True,
                   env={"PYTHONPATH": str(pathlib.Path(S.__file__).parents[2])})
    code, errors, _ = _verify(tmp_path, out, 1)
    assert code != 0, errors  # merged A-first: snippet quote must still fail


def _fake_fetch(page: bytes):
    def f(u, **kw):
        return SafeHTTPResponse(url=u, status_code=200, headers={"content-type": "text/markdown"},
                                content=page, pinned_ip="93.184.216.34", redirects=[])
    return f


PAGE1 = b"# Okapi\n\n" + b"The okapi is a giraffid artiodactyl mammal native to the northeast Congo. " * 5
PAGE2 = b"# Okapi\n\n" + b"The okapi is an even-toed ungulate found in the Ituri rainforest region. " * 5


