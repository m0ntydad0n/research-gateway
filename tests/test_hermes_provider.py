from __future__ import annotations

from pathlib import Path

from rgw.adapters.search_providers import PaymentRequiredError
from rgw.core.models import Envelope
from rgw.core.router import Gateway
from rgw.server.hermes_provider import RgwWebSearchProvider


def test_hermes_provider_search_and_extract_contracts():
    calls: list[list[str]] = []

    def fake_runner(args: list[str], *, rgw_bin: str, timeout: float):
        calls.append(args)
        if args[0] == "search":
            return {
                "ok": True,
                "source": "search.exa",
                "stage": "exa_lite",
                "cached": False,
                "cost_usd": 0.004,
                "latency_ms": 210,
                "data": {
                    "items": [
                        {"rank": 1, "title": "MCP Spec", "url": "https://modelcontextprotocol.io/spec", "snippet": "Streamable HTTP transport"},
                    ]
                },
            }, None
        if args[0] == "read":
            url = args[1]
            if "127.0.0.1" in url:
                return {"ok": False, "source": "web.read", "error": "SSRF blocked: private IP 127.0.0.1"}, None
            return {
                "ok": True,
                "source": "web.read",
                "stage": "http_trafilatura",
                "cached": True,
                "content_trust": "external_untrusted",
                "raw_artifact_path": None,
                "data": {"final_url": url, "title": "Example"},
                "markdown": "# Example\n\nClean body text.",
            }, None
        raise AssertionError(f"Unexpected args: {args}")

    prov = RgwWebSearchProvider(rgw_bin="/fake/rgw", runner=fake_runner, run_id="hermes-test")
    assert prov.name == "rgw"
    assert prov.is_available() is True
    assert prov.supports_search() is True
    assert prov.supports_extract() is True

    sr = prov.search("mcp spec", limit=5)
    assert sr["success"] is True
    assert sr["data"]["web"][0]["url"] == "https://modelcontextprotocol.io/spec"
    assert sr["data"]["web"][0]["description"] == "Streamable HTTP transport"
    assert "--run-id" in calls[0] and "hermes-test" in calls[0]

    ex = prov.extract(["https://example.com", "http://127.0.0.1:8888/"])
    assert len(ex) == 2
    assert ex[0]["url"] == "https://example.com"
    assert ex[0]["content"] == "# Example\n\nClean body text."
    assert "--allow-paid" not in calls[1]
    assert "SSRF blocked" in ex[1]["error"]


def test_auto_search_falls_back_on_402_and_budget_cap(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("rgw.core.router.load_env_key", lambda k: "k" if k in ("EXA_API_KEY", "SERPER_API_KEY") else "")

    def exa_402(query: str, limit: int = 10):
        raise PaymentRequiredError("Exa 402 credits exhausted")

    def serper_ok(query: str, limit: int = 10):
        return Envelope(
            ok=True,
            source="search.serper",
            tier="tier2_paid",
            cost_usd=0.001,
            data={"items": [{"title": "Serper hit", "url": "https://example.org", "snippet": "ok"}]},
            markdown="# Serper",
        ).finalize()

    def searxng_ok(query: str, **kwargs):
        return Envelope(
            ok=True,
            source="search.searxng",
            tier="tier1_free",
            cost_usd=0.0,
            data={"items": [{"title": "SearXNG hit", "url": "https://example.net", "snippet": "free"}]},
            markdown="# SearXNG",
        ).finalize()

    monkeypatch.setattr("rgw.core.router.search_exa", exa_402)
    monkeypatch.setattr("rgw.core.router.search_serper", serper_ok)
    monkeypatch.setattr("rgw.core.router.search_searxng", searxng_ok)

    gw = Gateway(state_dir=tmp_path, daily_cap_usd=2.0, run_cap_usd=0.004, daemon_url="")

    # 1. Exa returns 402 -> trips circuit, refunds, falls through to Serper
    e1 = gw.search("query one", provider="auto", allow_paid=True, run_id="r1", no_cache=True)
    assert e1.ok is True
    assert e1.source == "search.serper"
    assert gw.ledger.is_circuit_open("exa")[0] is True

    # 2. Exhaust tiny per-run cap -> falls back to free SearXNG instead of failing or overspending
    gw2 = Gateway(state_dir=tmp_path, daily_cap_usd=2.0, run_cap_usd=0.0005, daemon_url="")
    e2 = gw2.search("query two", provider="auto", allow_paid=True, run_id="r2", no_cache=True)
    assert e2.ok is True
    assert e2.source == "search.searxng"
    assert e2.cost_usd == 0.0
