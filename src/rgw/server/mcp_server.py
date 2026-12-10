"""Thin 4-tool FastMCP Meta-Hub for rgw (<800 tokens total tool schema).

Exposes progressive discovery instead of dumping 35+ schemas into LLM context:
  1. discover_sources — search catalog by keyword or pack
  2. describe_source  — get exact parameter schema, tier, and cost quote
  3. call_source      — execute any source with compact Markdown/JSON output
  4. run_recipe       — run a parallel composite deep-research workflow

Spend scope: one Gateway (one run_id) serves the whole server lifetime, so RGW_RUN_CAP_USD caps
cumulative paid spend until the server restarts (set RGW_RUN_ID to share a run with a parent).
"""
from __future__ import annotations

import json
from typing import Any

from fastmcp import FastMCP

from rgw.core.router import Gateway

mcp = FastMCP(
    name="rgw",
    instructions=(
        "Personal Read-Only Deep Research Gateway. Use discover_sources to find "
        "free Tier 1 APIs ($0) or paid Tier 2 sources, describe_source for params "
        "and cost, call_source to execute, or run_recipe for multi-source briefs. "
        "All returned text carries content_trust=external_untrusted."
    ),
)

_gw: Gateway | None = None


def _get_gw() -> Gateway:
    global _gw
    if _gw is None:
        _gw = Gateway()
    return _gw


@mcp.tool()
def discover_sources(query: str = "", pack: str = "") -> str:
    """Search registered research sources by keyword or pack (web, company, tech, academic, news, gov, x)."""
    matches = _get_gw().discover(query=query, pack=pack)
    compact = [
        {"id": s.id, "pack": s.pack, "tier": s.tier, "cost_usd": s.estimated_cost_usd, "summary": s.summary}
        for s in matches
    ]
    return json.dumps({"count": len(compact), "sources": compact}, indent=2)


@mcp.tool()
def describe_source(source_id: str) -> str:
    """Get exact parameter schema, TTL, circuit state, and $0 cost quote for a source_id."""
    gw = _get_gw()
    spec = gw.get_source(source_id)
    quote = gw.quote(source_id, calls=1)
    return json.dumps({"spec": spec.model_dump(), "quote": quote.model_dump()}, indent=2)


@mcp.tool()
def call_source(
    source_id: str,
    params: dict[str, Any] | None = None,
    format: str = "md",
    allow_paid: bool = False,
) -> str:
    """Execute any rgw source (e.g. web.read, search.exa, sec.company_filings, hn.search, x.tweet.search)."""
    env = _get_gw().call(source_id, params or {}, allow_paid=allow_paid)
    if format == "md" and env.ok and env.markdown:
        header = f"[rgw source={env.source} cached={env.cached} cost=${env.cost_usd:.4f} trust={env.content_trust}]\n"
        return header + env.markdown
    return json.dumps(env.model_dump(), ensure_ascii=False, indent=2)


@mcp.tool()
def run_recipe(
    recipe_name: str,
    params: dict[str, Any] | None = None,
    allow_paid: bool = False,
) -> str:
    """Run a parallel composite recipe: company_dossier, topic_sweep, read_urls, academic_scan, or expert_scan."""
    env = _get_gw().recipe(recipe_name, params or {}, allow_paid=allow_paid)
    if env.ok and env.markdown:
        header = f"[rgw recipe={recipe_name} cost=${env.cost_usd:.4f} citations={len(env.citations)} trust={env.content_trust}]\n"
        return header + env.markdown
    return json.dumps(env.model_dump(), ensure_ascii=False, indent=2)


def run_stdio() -> None:
    mcp.run()
