"""Composite multi-source deep-research recipes.

Each recipe fans out across multiple adapters in parallel and returns ONE
grounded, deduplicated Envelope with citations and combined Markdown.
"""
from __future__ import annotations

import concurrent.futures
import time
from typing import TYPE_CHECKING, Any

from rgw.core.models import Citation, Envelope, estimate_tokens, sha256_text, utc_now_iso

if TYPE_CHECKING:
    from rgw.core.router import Gateway


def _dedupe_citations(envelopes: list[Envelope]) -> list[Citation]:
    seen: set[str] = set()
    out: list[Citation] = []
    for env in envelopes:
        for c in env.citations:
            if c.url and c.url not in seen:
                seen.add(c.url)
                out.append(c)
    return out


def _run_parallel(tasks: list[tuple[str, Any]]) -> dict[str, Envelope]:
    results: dict[str, Envelope] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(tasks)))) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                results[name] = Envelope(ok=False, source=name, error=str(exc)).finalize()
    return results


def recipe_company_dossier(
    gw: "Gateway",
    *,
    company: str,
    domain: str | None = None,
    ticker: str | None = None,
    ats: str | None = None,
    ats_slug: str | None = None,
    allow_paid: bool = False,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    t0 = time.monotonic()
    tasks: list[tuple[str, Any]] = [
        ("gleif", lambda: gw.call("kyb.gleif_lei", {"query": company, "limit": 3}, no_cache=no_cache, run_id=run_id)),
        ("github", lambda: gw.call("github.search", {"query": company, "limit": 5}, no_cache=no_cache, run_id=run_id)),
        ("hn", lambda: gw.call("hn.search", {"query": company, "limit": 5}, no_cache=no_cache, run_id=run_id)),
        ("news", lambda: gw.call("news.gdelt", {"query": company, "limit": 5}, no_cache=no_cache, run_id=run_id)),
    ]
    if domain:
        tasks.append(("domain_intel", lambda: gw.call("intel.domain_rdap_dns_ct", {"domain": domain}, no_cache=no_cache, run_id=run_id)))
    if ticker:
        tasks.append(("sec_filings", lambda: gw.call("sec.company_filings", {"ticker_or_cik": ticker, "limit": 8}, no_cache=no_cache, run_id=run_id)))
    if ats and ats_slug:
        tasks.append(("ats_jobs", lambda: gw.call("jobs.ats_board", {"ats": ats, "board_slug": ats_slug, "limit": 15}, no_cache=no_cache, run_id=run_id)))
    if allow_paid:
        tasks.append(("web_search", lambda: gw.search(f"{company} overview product pricing news", provider="auto", limit=5, allow_paid=True, no_cache=no_cache, run_id=run_id)))

    res = _run_parallel(tasks)
    join_note = (
        "Note: GLEIF (name search) and SEC (caller-supplied ticker) are queried independently and are not automatically joined by a verified shared identifier."
        if ticker
        else "Note: sources are queried by company name independently and are not automatically joined by a verified shared identifier."
    )
    sections = [f"# Company Dossier: {company}", join_note, ""]
    total_cost = 0.0
    step_meta = {}
    for name, _ in tasks:
        e = res[name]
        total_cost += e.cost_usd
        step_meta[name] = {"ok": e.ok, "ms": e.latency_ms, "cached": e.cached, "cost_usd": e.cost_usd, "error": e.error}
        if e.ok and e.markdown:
            sections.append(e.markdown)
            sections.append("")
        elif not e.ok:
            sections.append(f"## {name} (unavailable: {e.error})\n")

    md = "\n".join(sections).strip()
    now = utc_now_iso()
    return Envelope(
        ok=any(e.ok for e in res.values()),
        source="recipe.company_dossier",
        tier="tier2_paid" if total_cost > 0 else "tier1_free",
        fetched_at=now,
        content_hash=sha256_text(md),
        cost_usd=round(total_cost, 6),
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="recipe_parallel",
        citations=_dedupe_citations(list(res.values())),
        data={"company": company, "identity_join_verified": False, "steps": step_meta},
        markdown=md,
    ).finalize()


def recipe_topic_sweep(
    gw: "Gateway",
    *,
    topic: str,
    read_top: int = 2,
    allow_paid: bool = False,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    t0 = time.monotonic()
    tasks: list[tuple[str, Any]] = [
        ("web", lambda: gw.search(topic, provider="auto", limit=5, allow_paid=allow_paid, no_cache=no_cache, run_id=run_id)),
        ("hn", lambda: gw.call("hn.search", {"query": topic, "limit": 5}, no_cache=no_cache, run_id=run_id)),
        ("reddit", lambda: gw.call("social.reddit_public", {"query": topic, "limit": 5}, no_cache=no_cache, run_id=run_id)),
        ("news", lambda: gw.call("news.gdelt", {"query": topic, "limit": 5}, no_cache=no_cache, run_id=run_id)),
    ]
    res = _run_parallel(tasks)

    # Extract top N URLs from web results in parallel
    urls_to_read: list[str] = []
    web_env = res.get("web")
    if web_env and web_env.ok and isinstance(web_env.data, dict):
        for it in (web_env.data.get("items") or []):
            u = it.get("url")
            if u and u not in urls_to_read:
                urls_to_read.append(u)
            if len(urls_to_read) >= read_top:
                break

    read_envs: dict[str, Envelope] = {}
    if urls_to_read:
        read_tasks = [(f"read_{i}", (lambda url=u: gw.read(url, max_chars=8000, no_cache=no_cache, run_id=run_id))) for i, u in enumerate(urls_to_read, 1)]
        read_envs = _run_parallel(read_tasks)

    all_envs = list(res.values()) + list(read_envs.values())
    total_cost = sum(e.cost_usd for e in all_envs)
    sections = [f"# Topic Sweep: {topic}", ""]
    for name in ("web", "hn", "reddit", "news"):
        e = res[name]
        if e.ok and e.markdown:
            sections.append(e.markdown)
            sections.append("")
    for name, e in sorted(read_envs.items()):
        if e.ok and e.markdown:
            sections.append(f"## Deep Read ({name})\n" + e.markdown[:4000])
            sections.append("")

    md = "\n".join(sections).strip()
    return Envelope(
        ok=any(e.ok for e in all_envs),
        source="recipe.topic_sweep",
        tier="tier2_paid" if total_cost > 0 else "tier1_free",
        fetched_at=utc_now_iso(),
        content_hash=sha256_text(md),
        cost_usd=round(total_cost, 6),
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="recipe_parallel",
        citations=_dedupe_citations(all_envs),
        data={
            "topic": topic,
            "urls_read": urls_to_read,
            "steps": {k: {"ok": v.ok, "ms": v.latency_ms, "cost_usd": v.cost_usd} for k, v in {**res, **read_envs}.items()},
        },
        markdown=md,
    ).finalize()


def recipe_read_urls(
    gw: "Gateway",
    *,
    urls: list[str],
    max_chars: int = 8000,
    allow_paid: bool = False,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    t0 = time.monotonic()
    tasks = [(f"url_{i}", (lambda url=u: gw.read(url, max_chars=max_chars, allow_paid=allow_paid, no_cache=no_cache, run_id=run_id))) for i, u in enumerate(urls, 1)]
    res = _run_parallel(tasks)
    sections = [f"# Batch Read ({len(urls)} URLs)", ""]
    total_cost = 0.0
    step_meta = []
    for i, u in enumerate(urls, 1):
        e = res[f"url_{i}"]
        total_cost += e.cost_usd
        step_meta.append({"url": u, "ok": e.ok, "stage": e.stage, "ms": e.latency_ms, "tokens": e.tokens_est, "error": e.error})
        if e.ok and e.markdown:
            sections.append(e.markdown)
            sections.append("\n---\n")
        else:
            sections.append(f"## Failed: {u}\nError: {e.error}\n")
    md = "\n".join(sections).strip()
    return Envelope(
        ok=any(e.ok for e in res.values()),
        source="recipe.read_urls",
        tier="tier2_paid" if total_cost > 0 else "tier1_free",
        fetched_at=utc_now_iso(),
        content_hash=sha256_text(md),
        cost_usd=round(total_cost, 6),
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="recipe_batch_read",
        citations=_dedupe_citations(list(res.values())),
        data={"count": len(urls), "succeeded": sum(1 for x in step_meta if x["ok"]), "results": step_meta},
        markdown=md,
    ).finalize()


def recipe_academic_scan(
    gw: "Gateway",
    *,
    query: str,
    limit: int = 5,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    t0 = time.monotonic()
    tasks = [
        ("openalex", lambda: gw.call("research.openalex", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("arxiv", lambda: gw.call("research.arxiv", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("pubmed", lambda: gw.call("research.pubmed", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("crossref", lambda: gw.call("research.crossref", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
    ]
    res = _run_parallel(tasks)
    sections = [f"# Academic Scan: {query}", ""]
    for name in ("openalex", "arxiv", "pubmed", "crossref"):
        e = res[name]
        if e.ok and e.markdown:
            sections.append(e.markdown)
            sections.append("")
    md = "\n".join(sections).strip()
    return Envelope(
        ok=any(e.ok for e in res.values()),
        source="recipe.academic_scan",
        tier="tier1_free",
        fetched_at=utc_now_iso(),
        content_hash=sha256_text(md),
        cost_usd=0.0,
        tokens_est=estimate_tokens(md),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="recipe_academic",
        citations=_dedupe_citations(list(res.values())),
        data={"query": query, "steps": {k: {"ok": v.ok, "ms": v.latency_ms, "count": (v.data or {}).get("count", 0)} for k, v in res.items()}},
        markdown=md,
    ).finalize()
