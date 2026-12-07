from __future__ import annotations

import json
import httpx
import pytest

from rgw.adapters.search_providers import PaymentRequiredError, search_brave, search_exa, search_serper
from rgw.core.router import Gateway


def test_exa_adapter_parses_sanitizes_and_costs():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == "exa_test_key_123"
        body = json.loads(req.content)
        assert body["type"] == "lite"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "MCP Spec\u200b",
                        "url": "https://modelcontextprotocol.io/spec",
                        "highlights": ["Streamable HTTP replaces SSE."],
                        "publishedDate": "2026-07-28",
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        env = search_exa("MCP spec", api_key="exa_test_key_123", client=c)
    assert env.ok is True
    assert env.source == "search.exa"
    assert env.cost_usd == 0.004
    assert env.data["items"][0]["title"] == "MCP Spec"
    assert env.sanitizer_stats["invisible_chars_removed"] == 1
    assert len(env.citations) == 1


def test_brave_adapter_parses_and_sets_ephemeral_policy():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["X-Subscription-Token"] == "synthetic"
        return httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Brave Result",
                            "url": "https://example.org/brave",
                            "description": "Clean snippet",
                            "extra_snippets": ["Extra grounding text"],
                        }
                    ]
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        env = search_brave("test", api_key="synthetic", client=c)
    assert env.ok is True
    assert env.cost_usd == 0.005
    assert env.data["cache_policy"] == "ephemeral_per_brave_tos"
    assert "Extra grounding text" in env.data["items"][0]["snippet"]


def test_serper_adapter_parses_organic_and_paa():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["X-API-KEY"] == "serper_test_key_123"
        return httpx.Response(
            200,
            json={
                "organic": [
                    {
                        "position": 1,
                        "title": "Google Result",
                        "link": "https://example.net/serp",
                        "snippet": "Google organic snippet",
                    }
                ],
                "peopleAlsoAsk": [{"question": "What is Streamable HTTP?"}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        env = search_serper("mcp", api_key="serper_test_key_123", client=c)
    assert env.ok is True
    assert env.cost_usd == 0.001
    assert env.data["people_also_ask"] == ["What is Streamable HTTP?"]
    assert "People Also Ask" in (env.markdown or "")


def test_exa_402_raises_payment_required():
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(402, text="out of credits"))) as c:
        with pytest.raises(PaymentRequiredError):
            search_exa("mcp", api_key="exa_test_key_123", client=c)


def test_gateway_blocks_paid_search_without_allow_paid_and_trips_circuit_on_402(tmp_path, monkeypatch):
    gw = Gateway(tmp_path, daily_cap_usd=1.00, run_cap_usd=0.20, daemon_url="")
    # Without allow_paid -> refused cleanly
    env = gw.search("mcp", provider="exa", allow_paid=False, no_cache=True)
    assert env.ok is False
    assert "allow-paid" in (env.error or "")

    # Mock 402 from Exa -> trips circuit breaker
    def boom(*_args, **_kwargs):
        raise PaymentRequiredError("Exa HTTP 402")

    monkeypatch.setattr("rgw.core.router.search_exa", boom)
    env2 = gw.search("mcp", provider="exa", allow_paid=True, no_cache=True)
    assert env2.ok is False
    assert env2.stage == "circuit_tripped_402"
    open_flag, _ = gw.ledger.is_circuit_open("exa")
    assert open_flag is True
