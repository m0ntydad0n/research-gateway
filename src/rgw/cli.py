"""rgw CLI — agent-first deep research gateway command-line interface."""
from __future__ import annotations

import json
import pathlib
import warnings
from typing import List, Optional

warnings.filterwarnings("ignore", message=".*SOCKS support in urllib3.*")

import typer

from rgw.core.models import Envelope
from rgw.core.recall import RecallIndex, VentureFirewallError
from rgw.core.router import DEFAULT_COMPACT_MAX_CHARS, Gateway

app = typer.Typer(name="rgw", help="Personal Deep-Research Data Gateway (read-only, SSRF-hardened)", add_completion=False)
cache_app = typer.Typer(help="Inspect or manage local SQLite cache")
app.add_typer(cache_app, name="cache")


def _parse_params(param_list: Optional[List[str]], json_params: Optional[str]) -> dict:
    out: dict = {}
    if json_params:
        try:
            decoded = json.loads(json_params)
            if not isinstance(decoded, dict):
                raise ValueError("expected a JSON object")
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--json-params") from exc
        out.update(decoded)
    for kv in param_list or []:
        if "=" not in kv:
            raise typer.BadParameter(f"Expected key=value, got {kv!r}")
        k, v = kv.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _emit(env: Envelope, fmt: str, out_path: Optional[pathlib.Path]) -> None:
    if fmt == "md" and env.markdown is not None:
        rendered = env.markdown
    elif fmt == "compact":
        rendered = json.dumps(
            {
                "ok": env.ok,
                "source": env.source,
                "source_tier": env.source_tier,
                "cached": env.cached,
                "cost_usd": env.cost_usd,
                "tokens_est": env.tokens_est,
                "latency_ms": env.latency_ms,
                "stage": env.stage,
                "content_trust": env.content_trust,
                "raw_artifact_path": env.raw_artifact_path,
                "coverage": env.coverage,
                "data": env.data,
                "error": env.error,
            },
            ensure_ascii=False,
            indent=2,
        )
    else:
        rendered = json.dumps(env.model_dump(), ensure_ascii=False, indent=2)

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        typer.echo(
            json.dumps(
                {
                    "ok": env.ok,
                    "written_to": str(out_path.resolve()),
                    "bytes": len(rendered.encode("utf-8")),
                    "tokens_est": env.tokens_est,
                    "cached": env.cached,
                    "cost_usd": env.cost_usd,
                    "stage": env.stage,
                    "error": env.error,
                },
                indent=2,
            )
        )
    else:
        typer.echo(rendered)

    if not env.ok:
        raise typer.Exit(code=1)


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query"),
    provider: str = typer.Option("auto", "--provider", "-p", help="auto | exa | serper | brave | searxng"),
    limit: int = typer.Option(10, "--limit", "-n", help="Max results"),
    categories: str = typer.Option("general", "--categories", "-c", help="SearXNG categories (general, news, it, science)"),
    time_range: Optional[str] = typer.Option(None, "--time-range", "-t", help="day, week, month, year"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file instead of stdout"),
    ledger: Optional[pathlib.Path] = typer.Option(None, "--ledger", "-L", help="Auto-register citations into grounded-citations ledger.json"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass SQLite cache"),
    allow_paid: bool = typer.Option(False, "--allow-paid", help="Authorize Tier 2/free-credit API search (Exa/Serper/Brave)"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Optional run ID for per-run spend cap tracking"),
) -> None:
    """Search the web via auto-routed provider (Exa/Serper/Brave or self-hosted SearXNG)."""
    gw = Gateway()
    env = gw.search(
        query,
        provider=provider,
        limit=limit,
        categories=categories,
        time_range=time_range,
        no_cache=no_cache,
        allow_paid=allow_paid,
        run_id=run_id,
        ledger_path=ledger,
    )
    _emit(env, fmt, out)


@app.command()
def read(
    url: str = typer.Argument(..., help="Public http(s) URL to fetch and convert to clean Markdown"),
    max_chars: int = typer.Option(24000, "--max-chars", help="Max inline characters before spilling full text to artifact"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file instead of stdout"),
    ledger: Optional[pathlib.Path] = typer.Option(None, "--ledger", "-L", help="Auto-register citation + artifact into grounded-citations ledger.json"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass SQLite cache"),
    allow_paid: bool = typer.Option(False, "--allow-paid", help="Allow Tier 2 paid fallback (Firecrawl Cloud)"),
) -> None:
    """Fetch a web page or PDF/Office document through the SSRF-hardened extraction ladder."""
    gw = Gateway()
    env = gw.read(url, max_chars=max_chars, no_cache=no_cache, allow_paid=allow_paid, ledger_path=ledger)
    _emit(env, fmt, out)


@app.command()
def call(
    source_id: str = typer.Argument(..., help="Source ID (e.g. sec.company_filings, web.docs_scan, github.issues_prs)"),
    param: Optional[List[str]] = typer.Option(None, "--param", "-P", help="Repeatable key=value parameter"),
    json_params: Optional[str] = typer.Option(None, "--json-params", "-j", help="JSON object of parameters"),
    max_chars: int = typer.Option(DEFAULT_COMPACT_MAX_CHARS, "--max-chars", help="Max inline chars before spilling to disk"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file"),
    ledger: Optional[pathlib.Path] = typer.Option(None, "--ledger", "-L", help="Auto-register citations into grounded-citations ledger.json"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass SQLite cache"),
    allow_paid: bool = typer.Option(False, "--allow-paid", help="Authorize Tier 2 paid spend"),
) -> None:
    """Invoke any registered Tier 1 ($0) or Tier 2 (paid) research adapter."""
    params = _parse_params(param, json_params)
    gw = Gateway()
    env = gw.call(source_id, params, allow_paid=allow_paid, no_cache=no_cache, max_chars=max_chars, ledger_path=ledger)
    _emit(env, fmt, out)


@app.command()
def recipe(
    recipe_name: str = typer.Argument(..., help="company_dossier | topic_sweep | read_urls | academic_scan | expert_scan"),
    param: Optional[List[str]] = typer.Option(None, "--param", "-P", help="Repeatable key=value parameter"),
    json_params: Optional[str] = typer.Option(None, "--json-params", "-j", help="JSON object of parameters"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file"),
    ledger: Optional[pathlib.Path] = typer.Option(None, "--ledger", "-L", help="Auto-register citations into grounded-citations ledger.json"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass SQLite cache"),
    allow_paid: bool = typer.Option(False, "--allow-paid", help="Authorize Tier 2 paid spend inside recipe"),
) -> None:
    """Run a parallel multi-source composite research recipe."""
    params = _parse_params(param, json_params)
    gw = Gateway()
    env = gw.recipe(recipe_name, params, allow_paid=allow_paid, no_cache=no_cache, ledger_path=ledger)
    _emit(env, fmt, out)


@app.command()
def recall(
    query: str = typer.Argument(..., help="Search prior local research/plan files (FTS5 BM25)"),
    venture: Optional[str] = typer.Option(None, "--venture", "-v", help="Filter to one venture bucket (client_* excluded by default)"),
    max_age_days: Optional[int] = typer.Option(None, "--max-age-days", help="Only include files modified within N days"),
    limit: int = typer.Option(8, "--limit", "-n", help="Max results (1-25)"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | json"),
) -> None:
    """Search local research using explicit project-bucket policy ($0)."""
    idx = RecallIndex()
    try:
        res = idx.search(query, venture=venture, max_age_days=max_age_days, limit=limit)
    except VentureFirewallError as exc:
        typer.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        raise typer.Exit(code=2)
    if fmt == "json":
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    lines = [
        f"# Prior Research Recall: {query}",
        f"Filter: {res['venture_filter']} | Hits: {res['count']} | Latency: {res['latency_ms']}ms",
        "",
    ]
    for i, item in enumerate(res["items"], 1):
        lines.append(
            f"{i}. [{item['venture']} | {item['staleness']} ({item['age_days']}d)] {item['project']} :: {item['heading']}"
        )
        lines.append(f"   Path: {item['path']}")
        if item["snippet"]:
            lines.append(f"   {item['snippet']}")
    typer.echo("\n".join(lines))


@app.command("recall-index")
def recall_index(
    rebuild: bool = typer.Option(False, "--rebuild", help="Drop and rebuild the FTS5 index from scratch"),
) -> None:
    """Build or incrementally refresh the local SQLite FTS5 prior-research index."""
    idx = RecallIndex()
    res = idx.sync_index(rebuild=rebuild)
    typer.echo(json.dumps(res, indent=2))
    if not res.get("ok"):
        raise typer.Exit(code=1)


@app.command()
def resolve(
    doi: Optional[str] = typer.Option(None, "--doi", help="Exact DOI to resolve ($0 waterfall)"),
    pmid: Optional[str] = typer.Option(None, "--pmid", help="Exact PubMed PMID"),
    pmcid: Optional[str] = typer.Option(None, "--pmcid", help="Exact PMC ID (e.g. PMC1817752)"),
    arxiv_id: Optional[str] = typer.Option(None, "--arxiv", help="Exact arXiv ID (e.g. 1706.03762)"),
    url: Optional[str] = typer.Option(None, "--url", help="Direct $0 issuer URL"),
    no_full_text: bool = typer.Option(False, "--no-full-text", help="Metadata & rights only; skip full-text fetch"),
    max_chars: int = typer.Option(24000, "--max-chars", help="Max inline characters for web-extracted files"),
    fmt: str = typer.Option("json", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file"),
    ledger: Optional[pathlib.Path] = typer.Option(None, "--ledger", "-L", help="Auto-register citations into grounded-citations ledger.json"),
) -> None:
    """Resolve a scholarly work through the $0 free-academia waterfall (separate work, version, file & rights)."""
    gw = Gateway()
    env = gw.resolve_work(
        doi=doi,
        pmid=pmid,
        pmcid=pmcid,
        arxiv_id=arxiv_id,
        url=url,
        fetch_full_text=not no_full_text,
        max_chars=max_chars,
        ledger_path=ledger,
    )
    _emit(env, fmt, out)


@app.command()
def discover(
    query: str = typer.Option("", "--query", "-q", help="Keyword filter"),
    pack: str = typer.Option("", "--pack", "-p", help="Pack filter: web|company|tech|academic|news|gov|x|paid_fallback"),
    dispositions: bool = typer.Option(False, "--dispositions", help="Include explicit route dispositions (eligible/missing_key/paid_disabled/blocked)"),
    allow_paid: bool = typer.Option(False, "--allow-paid", help="Evaluate dispositions with paid sources enabled"),
) -> None:
    """Search registered data sources by keyword or pack."""
    gw = Gateway()
    if dispositions:
        disp_map = {row["id"]: row for row in gw.route_dispositions(allow_paid=allow_paid)}
        out_rows = []
        for s in gw.discover(query=query, pack=pack):
            d = s.model_dump()
            row = disp_map.get(s.id, {})
            d["disposition"] = row.get("disposition")
            d["disposition_reason"] = row.get("reason")
            d["optional_key_present"] = row.get("optional_key_present")
            out_rows.append(d)
        typer.echo(json.dumps(out_rows, indent=2))
        return
    typer.echo(json.dumps([s.model_dump() for s in gw.discover(query=query, pack=pack)], indent=2))


@app.command()
def sources() -> None:
    """List all registered data sources and pricing."""
    gw = Gateway()
    typer.echo(json.dumps([s.model_dump() for s in gw.list_sources()], indent=2))


@app.command()
def recipes() -> None:
    """List composite deep-research recipes."""
    gw = Gateway()
    typer.echo(json.dumps(gw.list_recipes(), indent=2))


@app.command()
def quote(
    source: str = typer.Argument(..., help="Source ID (e.g. sec.company_filings, x.tweet.search)"),
    calls: int = typer.Option(1, "--calls", "-n", help="Number of calls to estimate"),
) -> None:
    """Dry-run cost & cache-TTL quote ($0)."""
    gw = Gateway()
    try:
        q = gw.quote(source, calls=calls)
    except KeyError as exc:
        typer.echo(json.dumps({"ok": False, "error": exc.args[0], "hint": "rgw sources"}, indent=2))
        raise typer.Exit(code=2)
    typer.echo(json.dumps(q.model_dump(), indent=2))


@app.command()
def budget(run_id: Optional[str] = typer.Option(None, "--run-id")) -> None:
    """Show today's spend ledger, caps, and circuit-breaker status."""
    gw = Gateway()
    typer.echo(json.dumps(gw.ledger.summary(run_id=run_id), indent=2))


@app.command("circuit-reset")
def circuit_reset(provider: str = typer.Argument(..., help="Provider name (e.g. twitterapi_io, exa, firecrawl_cloud)")) -> None:
    """Manually reset an OPEN provider circuit breaker after funding/fixing upstream."""
    gw = Gateway()
    gw.ledger.reset_circuit(provider)
    typer.echo(json.dumps({"reset": provider, "budget": gw.ledger.summary()}, indent=2))


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", help="JSON output (also the default)"),
    live: bool = typer.Option(False, "--live", help="Also contact configured SearXNG; no paid calls"),
) -> None:
    """Check local readiness without network access unless --live is requested."""
    from rgw.onboarding import doctor as local_doctor
    res = Gateway().doctor() if live else local_doctor()
    typer.echo(json.dumps(res, indent=2))
    if not res["ok"]:
        raise typer.Exit(code=1)


@app.command()
def daemon(port: int = typer.Option(8787, "--port", help="Loopback port (always bound to 127.0.0.1)")) -> None:
    """Run the read-only local HTTP daemon on 127.0.0.1."""
    from rgw.server.daemon import serve
    serve(port=port)


@app.command()
def mcp() -> None:
    """Run the 4-tool FastMCP stdio server (<800 tokens total tool schema)."""
    from rgw.server.mcp_server import run_stdio
    run_stdio()


@cache_app.command("stats")
def cache_stats() -> None:
    gw = Gateway()
    typer.echo(json.dumps(gw.cache.stats(), indent=2))


@cache_app.command("purge")
def cache_purge() -> None:
    gw = Gateway()
    removed = gw.cache.purge_expired()
    typer.echo(json.dumps({"purged_expired": removed}))


@app.command()
def quickstart(
    example: bool = typer.Option(False, "--example", help="Run the bundled synthetic, offline example"),
    out: pathlib.Path = typer.Option(pathlib.Path("rgw-example"), "--out"),
    json_output: bool = typer.Option(False, "--json", help="Emit a JSON receipt"),
) -> None:
    """Create a cited synthesis and HTML review without keys or network calls."""
    if not example:
        typer.echo(json.dumps({"ok": False, "error": {"kind": "usage", "message": "Choose --example to run synthetic data", "hint": "rgw quickstart --example --out rgw-example --json", "exit_code": 2}}))
        raise typer.Exit(2)
    from rgw.onboarding import quickstart as run_example
    try:
        result = run_example(out)
    except (ValueError, RuntimeError, OSError) as exc:
        typer.echo(json.dumps({"ok": False, "error": {"kind": "example_failed", "message": str(exc), "hint": "Use a new writable --out directory.", "exit_code": 1}}))
        raise typer.Exit(1)
    typer.echo(json.dumps(result, indent=2))


@app.command()
def guide() -> None:
    """Print the bundled agent onboarding guide."""
    typer.echo((pathlib.Path(__file__).parent / "agent-guide.md").read_text())


def main() -> None:
    app()


if __name__ == "__main__":
    main()
