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
fusion_app = typer.Typer(help="Local DuckDB receipt/claim/diff store, join controls, and exception queues ($0)")
app.add_typer(fusion_app, name="fusion")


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


@fusion_app.command("controls")
def fusion_controls(
    db: Optional[pathlib.Path] = typer.Option(None, "--db", help="DuckDB file path (default: in-memory)"),
    no_mini: bool = typer.Option(False, "--no-mini", help="Skip live read-only Mini NAS Parquet inflation checks"),
) -> None:
    """Run Day 4 join-inflation, revision-first clock, replay-idempotency, and four-control checks ($0)."""
    from rgw.fusion.dossiers import run_day4_controls
    res = run_day4_controls(db_path=db if db is not None else ":memory:", include_mini=not no_mini)
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2, default=str))


@fusion_app.command("lenders")
def fusion_lenders(
    year: int = typer.Option(2024, "--year", help="HMDA report year (dated Reg C threshold applied)"),
    db: Optional[pathlib.Path] = typer.Option(None, "--db", help="DuckDB fusion store path"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file"),
    no_cache: bool = typer.Option(False, "--no-cache"),
) -> None:
    """Run Wave 1 + Wave 2 HMDA/FDIC/GLEIF lender exemption coverage queue ($0)."""
    gw = Gateway()
    params: dict = {"report_year": year}
    if db is not None:
        params["db_path"] = str(db)
    env = gw.recipe("lender_exception_queue", params, no_cache=no_cache)
    _emit(env, fmt, out)


@fusion_app.command("grants")
def fusion_grants(
    org_name: str = typer.Option("BROAD INSTITUTE, INC.", "--org", help="NIH RePORTER ORG_NAME"),
    query: str = typer.Option("Broad Institute", "--query", help="USAspending recipient query"),
    ein: str = typer.Option("263428781", "--ein", help="Nonprofit EIN anchor (never inferred as UEI)"),
    extra_cores: str = typer.Option("U24HG006834", "--extra-cores", help="Comma-separated extra NIH core IDs"),
    limit: int = typer.Option(10, "--limit", "-n"),
    no_pubmed: bool = typer.Option(False, "--no-pubmed", help="Skip Wave 2 PubMed/PMC XML checks"),
    db: Optional[pathlib.Path] = typer.Option(None, "--db", help="DuckDB fusion store path"),
    fmt: str = typer.Option("md", "--format", "-f", help="md | compact | json"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write output to file"),
    no_cache: bool = typer.Option(False, "--no-cache"),
) -> None:
    """Run Wave 1 + Wave 2 Grant funding-family exception queue ($0)."""
    gw = Gateway()
    params: dict = {
        "org_name": org_name,
        "query": query,
        "ein": ein,
        "extra_cores": extra_cores,
        "limit": limit,
        "resolve_pubmed": not no_pubmed,
    }
    if db is not None:
        params["db_path"] = str(db)
    env = gw.recipe("grant_exception_queue", params, no_cache=no_cache)
    _emit(env, fmt, out)


@fusion_app.command("queue")
def fusion_queue(
    db: Optional[pathlib.Path] = typer.Option(None, "--db", help="DuckDB fusion store path (default: RGW state dir)"),
    kind: Optional[str] = typer.Option(None, "--kind", help="Filter by queue_kind"),
    limit: int = typer.Option(25, "--limit", "-n"),
) -> None:
    """List ranked discrepancy review cards with receipt and span references from the local DuckDB store."""
    from rgw.fusion.store import FusionStore
    gw = Gateway()
    target = db if db is not None else (gw.cache.state_dir / "fusion.duckdb")
    with FusionStore(target) as store:
        cards = store.list_review_queue(queue_kind=kind, limit=limit)
        counts = store.summary_counts()
    typer.echo(json.dumps({"store_path": str(target), "counts": counts, "cards": cards}, ensure_ascii=False, indent=2))


@fusion_app.command("prototypes")
def fusion_prototypes(
    datacite_doi: str = typer.Option("10.5061/dryad.hx3ffbgjj", "--datacite-doi", help="DataCite DOI to probe"),
    osti_id: str = typer.Option("3630799", "--osti-id", help="DOE OSTI record ID"),
    ntrs_query: str = typer.Option("solar", "--ntrs-query", help="NASA NTRS search query"),
    hf_repo: str = typer.Option("rajpurkar/squad", "--hf-repo", help="Hugging Face dataset/model repo ID"),
    hf_rev: str = typer.Option("7b6d24c440a36b6815f21b70d25016731768db1f", "--hf-rev", help="Pinned HF git SHA"),
    nsf_award: str = typer.Option("2611922", "--nsf-award", help="NSF award ID to verify against USAspending"),
    osf_provider: str = typer.Option("socarxiv", "--osf-provider", help="OSF preprint provider"),
    hal_query: str = typer.Option("photovoltaic", "--hal-query", help="HAL search query"),
) -> None:
    """Run Day 6 $0 prototypes (DataCite, OSTI/NTRS, OSF/HAL, revision-pinned HF card, NSF<->USAspending)."""
    from rgw.fusion.prototypes import (
        fetch_datacite_doi,
        fetch_hal_works,
        fetch_hf_revision_card,
        fetch_ntrs_records,
        fetch_osf_preprints,
        fetch_osti_records,
        verify_nsf_usaspending_award,
    )
    res = {
        "datacite": fetch_datacite_doi(datacite_doi),
        "osti": fetch_osti_records(osti_id=osti_id),
        "ntrs": fetch_ntrs_records(query=ntrs_query, page_size=2),
        "osf": fetch_osf_preprints(provider=osf_provider, limit=1),
        "hal": fetch_hal_works(query=hal_query, rows=2),
        "hf_card": fetch_hf_revision_card(hf_repo, kind="datasets", revision=hf_rev or None),
        "nsf_usaspending": verify_nsf_usaspending_award(nsf_award),
    }
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2, default=str))


@fusion_app.command("name-blocks")
def fusion_name_blocks() -> None:
    """Benchmark baseline vs alternate Form 5500 <-> IRS EO BMF blocking keys on Mini NAS ($0, read-only)."""
    from rgw.fusion.prototypes import benchmark_alternate_name_blocks
    res = benchmark_alternate_name_blocks()
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2, default=str))


@fusion_app.command("benchmark")
def fusion_benchmark(
    out_dir: Optional[pathlib.Path] = typer.Option(None, "--out-dir", help="Directory for immutable receipt + manifest.json"),
    no_issuers: bool = typer.Option(False, "--no-issuers", help="Skip separate issuer/Day-6 panel"),
    with_mini: bool = typer.Option(False, "--with-mini", help="Also run live Mini NAS inflation checks"),
) -> None:
    """Run Day 7 $0 decision benchmark (fresh balanced DOIs + issuer panel + release gates + manifest pointer)."""
    from rgw.fusion.benchmark import run_day7_benchmark
    gw = Gateway()
    res = run_day7_benchmark(
        gw,
        out_dir=out_dir,
        include_issuer_panel=not no_issuers,
        include_mini_controls=with_mini,
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    if not res.get("all_gates_passed"):
        raise typer.Exit(code=1)


@fusion_app.command("rollback")
def fusion_rollback(
    manifest: pathlib.Path = typer.Argument(..., help="Path to manifest.json to roll back"),
) -> None:
    """Roll back a Day 7 manifest pointer to previous_run_id."""
    from rgw.fusion.benchmark import rollback_manifest
    res = rollback_manifest(manifest)
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@fusion_app.command("study-freeze")
def fusion_study_freeze(
    study_id: str = typer.Option("hmda_fema_2024_pilot", "--study-id"),
    out: Optional[pathlib.Path] = typer.Option(None, "--out", "-o", help="Write sealed study freeze JSON"),
    family_size: int = typer.Option(12586, "--family-size", help="Preregistered test family size m for BY threshold"),
) -> None:
    """Freeze a SHA-256-sealed study protocol (clocks, controls, BY family, holdouts) before any statistical run."""
    from rgw.fusion.benchmark import freeze_study_protocol
    res = freeze_study_protocol(
        study_id=study_id,
        question="Do post-freeze 2024 FEMA DR declarations improve county mortgage volume forecasts beyond prior lender mix and region?",
        exposure_path="prior_year_hmda_lender_county_shares -> post_freeze_fema_dr_counts",
        outcome_grain="lender_county_year (grain-conserved, collapsed FEMA declarations)",
        admissible_clock="revision_first_bitemporal (GREATEST(published_at, seen_at, ready_at) <= as_of)",
        controls=["prior_year_lender_mix", "census_region", "cdc_svi_county_vintage_frozen"],
        horizons=["annual_2024", "annual_2025_holdout"],
        exclusions=["unmatched_gleif_entities", "unverified_authority_certs", "contemporaneous_post_treatment_shares"],
        effect_floor="material_out_of_sample_r2_lift_over_prior_mix_after_execution_delay",
        dependence_unit="state_quarter_cluster",
        null_simulation="time_block_shift_and_unaffected_county_placebos",
        test_family_size=family_size,
        stopping_rule="single_confirmatory_evaluation_after_holdout_unseal_or_ebh_if_sequential",
        holdout_period="2025-01-01..2025-12-31",
        unseen_entity_families=["20pct_hash_heldout_lender_parent_families"],
        out_path=out,
        repo_dir=pathlib.Path.cwd(),
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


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
