"""Wave 2 & Wave 3 verification gates:
- 35-source catalog & discovery
- Compact default projection (<1,500 tokens) + disk artifact spill
- Tier 2 spend guard, exact billing, 5xx refund, and HTTP 402 parallel circuit breaker
- 4-tool FastMCP schema budget (<800 tokens)
- Composite recipe fan-out & citation dedup
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import pathlib
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from rgw.adapters.search_providers import PaymentRequiredError
from rgw.adapters.tier2.agentapigate import agentapigate_call
from rgw.adapters.tier2.twitterapi_io import x_tweet_search
from rgw.core.models import Citation, Envelope, estimate_tokens
from rgw.core.router import ADAPTER_HANDLERS, DEFAULT_COMPACT_MAX_CHARS, RECIPES, SOURCES, Gateway
from rgw.server.daemon import app
from rgw.server.mcp_server import describe_source, discover_sources, mcp


def test_catalog_and_discovery(tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    assert len(SOURCES) == 66
    assert len(RECIPES) == 8
    assert len(gw.discover(pack="web")) == 8
    assert len(gw.discover(pack="company")) == 9
    assert len(gw.discover(pack="tech")) == 10
    assert len(gw.discover(pack="academic")) == 10
    assert len(gw.discover(pack="news")) == 14
    assert len(gw.discover(pack="gov")) == 10
    assert len(gw.discover(pack="x")) == 4
    assert any(s.id == "sec.company_filings" for s in gw.discover(query="edgar"))
    assert any(s.id == "web.docs_scan" for s in gw.discover(query="llms.txt"))
    assert any(s.id == "github.issues_prs" for s in gw.discover(query="issues"))


def test_compact_spill_under_1500_tokens(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    raw_big = "# Huge Filing\n\n" + ("Revenue grew 22% YoY across cloud services. " * 900)
    assert estimate_tokens(raw_big) > 9000

    def fake_handler(query: str = "test") -> Envelope:
        return Envelope(ok=True, source="hn.search", markdown=raw_big, data={"count": 1}).finalize()

    monkeypatch.setitem(ADAPTER_HANDLERS, "hn.search", fake_handler)
    env = gw.call("hn.search", {"query": "big"}, no_cache=True)
    assert env.ok is True
    assert env.tokens_est < 1500
    # At least 65% token reduction vs raw
    reduction = 1.0 - (env.tokens_est / estimate_tokens(raw_big))
    assert reduction >= 0.65
    assert env.raw_artifact_path is not None
    saved = pathlib.Path(env.raw_artifact_path).read_text(encoding="utf-8")
    assert saved == raw_big


def test_tier2_refused_without_allow_paid(tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.call("x.tweet.search", {"query": "mcp"}, allow_paid=False)
    assert env.ok is False
    assert env.stage == "budget_guard"
    assert "--allow-paid" in (env.error or "")


def test_http_402_circuit_breaker_halts_queued_parallel_calls(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    """Wave 3 Gate: first HTTP 402 trips provider circuit and halts queued parallel calls."""
    gw = Gateway(state_dir=tmp_path, daily_cap_usd=5.0, run_cap_usd=2.0, daemon_url="")
    call_counter = {"hits": 0}
    lock = threading.Lock()
    first_tripped = threading.Event()

    def mock_402_handler(query: str, query_type: str = "Top", limit: int = 20) -> Envelope:
        with lock:
            call_counter["hits"] += 1
        raise PaymentRequiredError("TwitterAPI.io HTTP 402: insufficient credits")

    monkeypatch.setitem(ADAPTER_HANDLERS, "x.tweet.search", mock_402_handler)

    # Trigger #1 trips the circuit
    env1 = gw.call("x.tweet.search", {"query": "q0"}, allow_paid=True, no_cache=True)
    first_tripped.set()
    assert env1.ok is False
    assert env1.stage == "circuit_tripped_402"
    assert call_counter["hits"] == 1

    # Queued parallel wave of 8 calls must all halt at budget_guard with 0 upstream hits
    def worker(i: int) -> Envelope:
        first_tripped.wait()
        return gw.call("x.tweet.search", {"query": f"q{i}"}, allow_paid=True, no_cache=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(1, 9)))

    assert all(not r.ok and r.stage == "budget_guard" for r in results)
    assert call_counter["hits"] == 1  # ZERO extra upstream calls after 402!
    summary = gw.ledger.summary()
    assert summary["daily_spent_usd"] == 0.0
    assert any(c["provider"] == "twitterapi_io" for c in summary["open_circuits"])


def test_twitterapi_adapter_and_503_retry():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.headers.get("x-api-key") == "secret_test_key"
        assert "curl" not in (request.headers.get("user-agent") or "").lower()
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "transient"})
        return httpx.Response(
            200,
            json={
                "tweets": [
                    {"id": "12345", "text": "MCP gateway test", "likeCount": 10, "retweetCount": 2, "viewCount": 500, "author": {"userName": "dev1"}}
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    env = x_tweet_search("mcp", api_key="secret_test_key", client=client)
    assert env.ok is True
    assert calls["n"] == 2
    assert env.cost_usd == 0.00015
    assert env.citations[0].url == "https://x.com/dev1/status/12345"


def test_agentapigate_adapter_402_and_headers():
    def handler_402(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-AAG-Max-Cost") == "0.0050"
        assert "format=md" in str(request.url)
        return httpx.Response(402, json={"error": "balance exhausted"})

    client = httpx.Client(transport=httpx.MockTransport(handler_402))
    with pytest.raises(PaymentRequiredError):
        agentapigate_call("/v1/linkedin/profile", {"url": "https://linkedin.com/in/test"}, max_cost_usd=0.005, api_key="aag_test", client=client)


def test_fastmcp_4_tools_under_800_tokens():
    """Wave 3 Gate: FastMCP hub exposes exactly 4 tools with total tools/list schema < 800 tokens."""
    async def _get_tools():
        if hasattr(mcp, "list_tools"):
            return await mcp.list_tools()
        return await mcp.get_tools()

    tools = asyncio.run(_get_tools())
    if isinstance(tools, dict):
        tool_list = list(tools.values())
    else:
        tool_list = list(tools)

    names = {getattr(t, "name", str(t)) for t in tool_list}
    assert names == {"discover_sources", "describe_source", "call_source", "run_recipe"}
    assert len(tool_list) == 4

    # Serialize MCP tool schemas the same way tools/list returns them
    serialized_tools = []
    for t in tool_list:
        if hasattr(t, "to_mcp_tool"):
            serialized_tools.append(t.to_mcp_tool().model_dump())
        elif hasattr(t, "model_dump"):
            serialized_tools.append(t.model_dump())
        else:
            serialized_tools.append(str(t))
    payload = json.dumps(serialized_tools)
    tokens = estimate_tokens(payload)
    assert tokens < 800, f"MCP tools/list schema too large: {tokens} tokens (gate < 800)"

    # Also verify direct tool invocation returns valid JSON
    disc = json.loads(discover_sources(pack="academic"))
    assert disc["count"] == 10
    desc = json.loads(describe_source("sec.company_filings"))
    assert desc["quote"]["estimated_cost_usd"] == 0.0


def test_recipe_academic_scan_dedup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    shared_url = "https://arxiv.org/abs/1706.03762"

    def make_fake(src: str):
        def _fn(query: str, limit: int = 5) -> Envelope:
            return Envelope(
                ok=True,
                source=src,
                markdown=f"## {src}\n- Attention Is All You Need",
                citations=[Citation(url=shared_url, title="Attention Is All You Need")],
                data={"count": 1},
            ).finalize()
        return _fn

    for src in ("research.openalex", "research.arxiv", "research.pubmed", "research.crossref"):
        monkeypatch.setitem(ADAPTER_HANDLERS, src, make_fake(src))

    env = gw.recipe("academic_scan", {"query": "transformer", "limit": 3}, no_cache=True)
    assert env.ok is True
    assert env.cost_usd == 0.0
    assert len(env.citations) == 1  # Deduplicated across 4 sources


def test_daemon_new_discovery_and_recipes_endpoints():
    client = TestClient(app)
    r = client.get("/v1/discover", params={"pack": "company"})
    assert r.status_code == 200
    assert len(r.json()) == 9
    r2 = client.get("/v1/recipes")
    assert r2.status_code == 200
    assert set(r2.json().keys()) == {
        "company_dossier", "topic_sweep", "read_urls", "academic_scan", "expert_scan",
        "macro_issuers", "lender_exception_queue", "grant_exception_queue",
    }
