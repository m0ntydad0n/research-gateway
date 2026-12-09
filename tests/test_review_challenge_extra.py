"""Regression tests for challenge findings X-5 (paid search filters) and X-6 (SIIT addresses)."""
from rgw.core.router import Gateway
from rgw.core.ssrf import is_ip_public


def test_x5_paid_search_rejects_filters_it_cannot_apply(tmp_path):
    gw = Gateway(state_dir=tmp_path / "state", daemon_url="")
    env = gw.call("search.brave", {"query": "x", "time_range": "day"}, allow_paid=True, no_cache=True)
    assert not env.ok and env.stage == "param_error" and "time_range" in env.error


def test_x6_siit_translated_loopback_is_not_public():
    assert is_ip_public("::ffff:0:7f00:1") is False
    assert is_ip_public("::ffff:0:a00:1") is False


def test_b02_search_registered_snippet_quote_fails_evidence_gate_end_to_end(tmp_path):
    from rgw.core.ledger_bridge import register_envelope_to_ledger
    from rgw.core.models import Citation, Envelope
    from rgw.research import sources as S

    url = "https://en.wikipedia.org/wiki/Okapi"
    ledger = tmp_path / "ledger.json"
    env = Envelope(ok=True, source="search.searxng", citations=[Citation(url=url, title="Okapi")],
                   data={"items": [{"url": url}]}, markdown="1. Okapi - also known as forest giraffe").finalize()
    sid = register_envelope_to_ledger(env, ledger)[0]["id"]
    S.attach_quote(ledger, sid, "also known as forest giraffe", env.markdown)
    draft = tmp_path / "draft.md"
    draft.write_text(f"The okapi is also known as the forest giraffe [{sid}].\n\n## Sources\n\n[{sid}] {url}\n")
    entries = S.load_ledger(ledger)["sources"]
    code, errors, _ = S.verify_draft(draft, entries, strict=True, require_evidence=True)
    assert code != 0 and any("snippet" in e for e in errors), errors
