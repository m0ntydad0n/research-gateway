"""Composite multi-source deep-research recipes.

Each recipe fans out across multiple adapters in parallel and returns ONE
grounded, deduplicated Envelope with citations and combined Markdown.
"""
from __future__ import annotations

import concurrent.futures
import time
from typing import TYPE_CHECKING, Any

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_markdown, sanitize_text
from rgw.recipes.expert_packs import (
    EXPERT_DOMAIN_PACKS,
    classify_discovered_url,
    distill_hn_query,
    normalize_url_key,
    pack_domains_for_mode,
    resolve_domain,
)

if TYPE_CHECKING:
    from rgw.core.router import Gateway


_DEEP_READ_CHARS = 4000
_THIN_JS_SHELL_CHARS = 400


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


def _section(name: str, e: Envelope) -> list[str]:
    """Markdown for one recipe step: its output, or an explicit unavailable line (never silently dropped)."""
    if e.ok:
        return [e.markdown, ""] if e.markdown else []
    return [f"## {name} (unavailable: {e.error})\n"]


def _recipe_envelope(source: str, stage: str, sections: list[str], envs: list[Envelope], t0: float, data: dict[str, Any]) -> Envelope:
    md = "\n".join(sections).strip()
    total_cost = sum(e.cost_usd for e in envs)
    return Envelope(
        ok=any(e.ok for e in envs),
        source=source,
        tier="tier2_paid" if total_cost > 0 else "tier1_free",
        fetched_at=utc_now_iso(),
        cost_usd=round(total_cost, 6),
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage=stage,
        citations=_dedupe_citations(envs),
        data=data,
        markdown=md,
    ).finalize()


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
    step_meta = {}
    for name, _ in tasks:
        e = res[name]
        step_meta[name] = {"ok": e.ok, "ms": e.latency_ms, "cached": e.cached, "cost_usd": e.cost_usd, "coverage": e.coverage, "error": e.error}
        sections += _section(name, e)
    return _recipe_envelope("recipe.company_dossier", "recipe_parallel", sections, list(res.values()), t0,
                            {"company": company, "identity_join_verified": False, "steps": step_meta})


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

    sections = [f"# Topic Sweep: {topic}", ""]
    for name in ("web", "hn", "reddit", "news"):
        sections += _section(name, res[name])
    for i, url in enumerate(urls_to_read, 1):
        e = read_envs[f"read_{i}"]
        if e.ok and e.markdown:
            body = e.markdown[:_DEEP_READ_CHARS]
            if len(e.markdown) > _DEEP_READ_CHARS:
                total = (e.data or {}).get("chars", len(e.markdown)) if isinstance(e.data, dict) else len(e.markdown)
                body += (f"\n[... truncated at {_DEEP_READ_CHARS} of {total} chars; "
                         f"full text: {e.raw_artifact_path or f'rgw read {url}'}]")
            sections += [f"## Deep Read (read_{i})\n" + body, ""]
        else:
            sections += _section(f"Deep Read (read_{i}) {url}", e)
    return _recipe_envelope(
        "recipe.topic_sweep", "recipe_parallel", sections, list(res.values()) + list(read_envs.values()), t0,
        {
            "topic": topic,
            "urls_read": urls_to_read,
            "steps": {k: {"ok": v.ok, "ms": v.latency_ms, "cost_usd": v.cost_usd, "coverage": v.coverage, "error": v.error} for k, v in {**res, **read_envs}.items()},
        },
    )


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
    step_meta = []
    for i, u in enumerate(urls, 1):
        e = res[f"url_{i}"]
        step_meta.append({"url": u, "ok": e.ok, "stage": e.stage, "ms": e.latency_ms, "tokens": e.tokens_est, "coverage": e.coverage, "error": e.error})
        if e.ok and e.markdown:
            sections.append(e.markdown)
            sections.append("\n---\n")
        else:
            sections.append(f"## Failed: {u}\nError: {e.error}\n")
    return _recipe_envelope("recipe.read_urls", "recipe_batch_read", sections, list(res.values()), t0,
                            {"count": len(urls), "succeeded": sum(1 for x in step_meta if x["ok"]), "results": step_meta})


def recipe_academic_scan(
    gw: "Gateway",
    *,
    query: str = "",
    limit: int = 5,
    doi: str | None = None,
    pmid: str | None = None,
    pmcid: str | None = None,
    arxiv_id: str | None = None,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    t0 = time.monotonic()
    if any([doi, pmid, pmcid, arxiv_id]):
        env = gw.resolve_work(doi=doi, pmid=pmid, pmcid=pmcid, arxiv_id=arxiv_id)
        return env.model_copy(update={"source": "recipe.academic_scan"})
    if not isinstance(query, str) or not query.strip():
        return Envelope(
            ok=False,
            source="recipe.academic_scan",
            stage="param_error",
            error="Provide query for academic scan, or exact doi/pmid/pmcid/arxiv_id for $0 full-text resolution",
        ).finalize()
    tasks = [
        ("openalex", lambda: gw.call("research.openalex", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("arxiv", lambda: gw.call("research.arxiv", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("pubmed", lambda: gw.call("research.pubmed", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
        ("crossref", lambda: gw.call("research.crossref", {"query": query, "limit": limit}, no_cache=no_cache, run_id=run_id)),
    ]
    res = _run_parallel(tasks)
    sections = [f"# Academic Scan: {query}", ""]
    for name in ("openalex", "arxiv", "pubmed", "crossref"):
        sections += _section(name, res[name])
    steps = {
        k: {"ok": v.ok, "ms": v.latency_ms, "count": (v.data or {}).get("count", 0), "coverage": v.coverage, "error": v.error}
        for k, v in res.items()
    }
    return _recipe_envelope("recipe.academic_scan", "recipe_academic", sections, list(res.values()), t0, {"query": query, "steps": steps})


_SECURITY_REFUSAL_STAGES = frozenset({"ssrf_guard", "param_error", "budget_exceeded", "circuit_open", "policy_blocked"})


def _collect_step_urls(res: dict[str, Envelope], step_names: tuple[str, ...]) -> list[dict[str, str]]:
    """Collect deduplicated {url, title, source_step} items in priority order across recipe steps."""
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for name in step_names:
        env = res.get(name)
        if not env or not env.ok:
            continue
        items = env.data.get("items") if isinstance(env.data, dict) else None
        records: list[tuple[str, str]] = []
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    u = str(it.get("url") or "").strip()
                    t = str(it.get("title") or "").strip()
                    if u:
                        records.append((u, t))
        if not records:
            for c in env.citations:
                if c.url:
                    records.append((c.url.strip(), (c.title or "").strip()))
        for u, t in records:
            norm = normalize_url_key(u)
            dedup_key = norm if norm is not None else f"raw:{u}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            clean_title, _ = sanitize_text(t)
            out.append({"url": u, "title": clean_title, "source_step": name, "dedup_key": dedup_key})
    return out


def _expert_param_error(msg: str) -> Envelope:
    return Envelope(ok=False, source="recipe.expert_scan", stage="param_error", error=msg).finalize()


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def recipe_expert_scan(
    gw: "Gateway",
    *,
    topic: str,
    domain: str = "auto",
    mode: str = "both",
    read_top: int = 3,
    limit: int = 8,
    include_feeds: bool = False,
    include_channels: bool = False,
    serper_fallback: bool = False,
    allow_paid: bool = False,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    """Discover real human experts, shipped craft case studies, and practitioner artifacts.

    Routes across domain-matched $0 adapters, optional paid Exa personal-site + curated domain
    packs (never Exa category='people' for craft), $0 deep reads of readable SSR/Markdown pages,
    anti-slop triage, and a structured visual_handoff manifest for blocked/JS-shell galleries.
    """
    t0 = time.monotonic()
    if not isinstance(topic, str) or not topic.strip():
        return _expert_param_error("topic must be a non-empty string")
    if not isinstance(domain, str):
        return _expert_param_error("domain must be a string")
    if not isinstance(mode, str):
        return _expert_param_error("mode must be a string")
    if not _is_strict_int(read_top) or read_top < 0:
        return _expert_param_error(f"read_top={read_top!r} must be a non-negative integer")
    if not _is_strict_int(limit) or limit < 1:
        return _expert_param_error(f"limit={limit!r} must be a positive integer")
    if not isinstance(include_feeds, bool):
        return _expert_param_error(f"include_feeds={include_feeds!r} must be a boolean")
    if not isinstance(include_channels, bool):
        return _expert_param_error(f"include_channels={include_channels!r} must be a boolean")
    if not isinstance(serper_fallback, bool):
        return _expert_param_error(f"serper_fallback={serper_fallback!r} must be a boolean")

    clean_topic = topic.strip()
    try:
        resolved_domain = resolve_domain(clean_topic, domain)
        pack = EXPERT_DOMAIN_PACKS[resolved_domain]
        selected_domains = pack_domains_for_mode(pack, mode)
    except ValueError as exc:
        return _expert_param_error(str(exc))

    normalized_mode = mode.strip().lower()
    clamped_read_top = min(6, read_top)
    clamped_limit = min(15, limit)
    hn_query = distill_hn_query(clean_topic)
    free_limit = min(clamped_limit, 6)

    tasks: list[tuple[str, Any]] = []
    if allow_paid:
        # Work-first Exa: personal practitioner sites + curated pack domains (never category='people')
        tasks.append((
            "exa_personal",
            lambda: gw.call(
                "search.exa",
                {"query": clean_topic, "category": "personal site", "limit": clamped_limit},
                allow_paid=True,
                no_cache=no_cache,
                run_id=run_id,
            ),
        ))
        tasks.append((
            "exa_domains",
            lambda: gw.call(
                "search.exa",
                {"query": clean_topic, "include_domains": selected_domains, "limit": clamped_limit},
                allow_paid=True,
                no_cache=no_cache,
                run_id=run_id,
            ),
        ))
        if serper_fallback:
            primary_site = pack["serper_primary"]
            serper_q = f"site:{primary_site} {clean_topic} -inurl:/search/ -inurl:/tag/"
            tasks.append((
                "serper_site",
                lambda q=serper_q: gw.call(
                    "search.serper",
                    {"query": q, "limit": clamped_limit},
                    allow_paid=True,
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))

    for adapter_key in pack["free_adapters"]:
        if adapter_key == "reddit":
            tasks.append((
                "reddit",
                lambda: gw.call(
                    "social.reddit_search",
                    {"query": clean_topic, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "youtube":
            tasks.append((
                "youtube",
                lambda: gw.call(
                    "social.youtube_search",
                    {"query": clean_topic, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "github":
            tasks.append((
                "github",
                lambda: gw.call(
                    "github.search",
                    {"query": clean_topic, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "github_users" and normalized_mode in ("practitioners", "both"):
            user_q = f"{hn_query} type:user"
            tasks.append((
                "github_users",
                lambda q=user_q: gw.call(
                    "github.search",
                    {"query": q, "scope": "users", "limit": min(free_limit, 5)},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "stackexchange" and pack.get("se_site"):
            se_site = str(pack["se_site"])
            tasks.append((
                "stackexchange",
                lambda s=se_site: gw.call(
                    "qa.stackexchange",
                    {"site": s, "mode": "questions", "query": hn_query, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "discourse" and pack.get("discourse_forum"):
            d_forum = str(pack["discourse_forum"])
            tasks.append((
                "discourse",
                lambda f=d_forum: gw.call(
                    "forum.discourse",
                    {"forum": f, "mode": "search", "query": hn_query, "limit": min(free_limit, 4)},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "podcasts":
            tasks.append((
                "podcasts",
                lambda: gw.call(
                    "media.podcasts",
                    {"query": hn_query, "mode": "shows", "limit": min(free_limit, 4)},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "hn_show":
            tasks.append((
                "hn_show",
                lambda: gw.call(
                    "hn.search",
                    {"query": hn_query, "tags": "show_hn", "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "hn":
            tasks.append((
                "hn",
                lambda: gw.call(
                    "hn.search",
                    {"query": hn_query, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "bluesky":
            tasks.append((
                "bluesky",
                lambda: gw.call(
                    "social.bluesky",
                    {"query": hn_query, "limit": free_limit},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))
        elif adapter_key == "huggingface":
            tasks.append((
                "huggingface",
                lambda: gw.call(
                    "ai.huggingface",
                    {"query": hn_query, "kind": "spaces", "limit": min(clamped_limit, 5)},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))

    if include_feeds:
        for idx, feed_url in enumerate(pack["feeds"][:2], 1):
            tasks.append((
                f"feed_{idx}",
                lambda u=feed_url: gw.call(
                    "web.feed_read",
                    {"url": u, "limit": 5},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))

    if include_channels:
        for idx, handle in enumerate((pack.get("youtube_channels") or [])[:2], 1):
            tasks.append((
                f"yt_channel_{idx}",
                lambda h=handle: gw.call(
                    "social.youtube_channel",
                    {"handle": h, "tab": "videos", "limit": 5, "max_pages": 1},
                    no_cache=no_cache,
                    run_id=run_id,
                ),
            ))

    step_order = [name for name, _ in tasks]
    res = _run_parallel(tasks)

    # Auto-fallback to single-domain Serper if paid mode was authorized but both Exa calls yielded no items
    if allow_paid and not serper_fallback:
        exa_hits = sum(
            len((res[k].data or {}).get("items") or [])
            for k in ("exa_personal", "exa_domains")
            if k in res and res[k].ok and isinstance(res[k].data, dict)
        )
        if exa_hits == 0:
            primary_site = pack["serper_primary"]
            serper_q = f"site:{primary_site} {clean_topic} -inurl:/search/ -inurl:/tag/"
            res["serper_site"] = gw.call(
                "search.serper",
                {"query": serper_q, "limit": clamped_limit},
                allow_paid=True,
                no_cache=no_cache,
                run_id=run_id,
            )
            step_order.append("serper_site")

    # Triage discovered URLs for deep read vs visual_handoff vs dead/invalid exclusions
    candidates = _collect_step_urls(res, ("exa_personal", "exa_domains", "serper_site", "hn_show", "hn"))
    visual_handoff: list[dict[str, Any]] = []
    handoff_urls: set[str] = set()
    excluded_dead: list[dict[str, str]] = []
    excluded_invalid: list[dict[str, str]] = []
    security_refusals: list[dict[str, Any]] = []
    readable_candidates: list[tuple[int, int, dict[str, Any]]] = []

    for idx, cand in enumerate(candidates):
        info = classify_discovered_url(cand["url"], cand["title"])
        if info["disposition"] == "exclude_invalid":
            excluded_invalid.append({"url": cand["url"], "title": cand["title"], "reason": info["reason"]})
            continue
        if info["disposition"] == "exclude_dead":
            excluded_dead.append({"url": cand["url"], "title": cand["title"], "reason": info["reason"]})
            continue
        if info["disposition"] == "handoff":
            norm = cand["dedup_key"]
            if norm not in handoff_urls:
                handoff_urls.add(norm)
                visual_handoff.append({
                    "url": cand["url"],
                    "title": cand["title"],
                    "source_step": cand["source_step"],
                    "reason": info["reason"],
                    "recommended_action": info["recommended_action"],
                })
            continue
        if info["host"] == "news.ycombinator.com":
            continue
        readable_candidates.append((-info["priority"], idx, {**cand, "warnings": info["warnings"]}))

    readable_candidates.sort(key=lambda x: (x[0], x[1]))
    chosen_reads = [item for _, _, item in readable_candidates[:clamped_read_top]]
    urls_to_read = [item["url"] for item in chosen_reads]

    read_envs: dict[str, Envelope] = {}
    if urls_to_read:
        read_tasks = [
            (f"read_{i}", (lambda url=u: gw.read(url, max_chars=8000, no_cache=no_cache, run_id=run_id)))
            for i, u in enumerate(urls_to_read, 1)
        ]
        read_envs = _run_parallel(read_tasks)

    read_warnings: dict[str, list[str]] = {}
    sections = [
        f"# Expert Inspiration Scan: {clean_topic}",
        f"Domain: {resolved_domain} ({pack['label']}; requested={domain}) | Mode: {normalized_mode} | Paid discovery: {'enabled' if allow_paid else 'disabled ($0 free mode)'}",
        "",
    ]
    if not allow_paid:
        sections.append(
            "Note: Free mode ($0) ran domain-matched public adapters only. Pass `--allow-paid` (~$0.008) to add Exa personal-site and curated expert-domain discovery."
        )
        sections.append("")

    for name in step_order:
        sections += _section(name, res[name])

    if chosen_reads:
        sections.append(f"## Deep Reads (Top {len(chosen_reads)} Readable Artifacts)")
        sections.append("")
        for i, item in enumerate(chosen_reads, 1):
            url = item["url"]
            e = read_envs[f"read_{i}"]
            warns = list(item.get("warnings") or [])
            if warns:
                read_warnings[url] = warns
            if not e.ok:
                stage_lower = (e.stage or "").strip().lower()
                err_lower = (e.error or "").lower()
                is_security_refusal = (
                    stage_lower in _SECURITY_REFUSAL_STAGES
                    or "ssrf" in err_lower
                    or "private ip" in err_lower
                    or "loopback" in err_lower
                    or "non-public" in err_lower
                )
                if is_security_refusal:
                    security_refusals.append({
                        "url": url,
                        "title": item["title"],
                        "source_step": item["source_step"],
                        "stage": e.stage or "security_refusal",
                        "error": e.error,
                    })
                elif any(
                    tok in err_lower
                    for tok in ("403", "202", "429", "401", "406", "cloudflare", "captcha", "bot", "forbidden", "waf", "blocked")
                ):
                    norm = item["dedup_key"]
                    if norm not in handoff_urls:
                        handoff_urls.add(norm)
                        visual_handoff.append({
                            "url": url,
                            "title": item["title"],
                            "source_step": item["source_step"],
                            "reason": "http_blocked",
                            "recommended_action": "browser_exec_screenshot",
                            "error": e.error,
                        })
                sections += _section(f"Deep Read (read_{i}) {url}", e)
                continue

            raw_chars = (e.data or {}).get("chars") if isinstance(e.data, dict) else None
            raw_body_chars = (e.data or {}).get("body_chars") if isinstance(e.data, dict) else None
            if isinstance(raw_body_chars, int):
                body_chars = raw_body_chars
            elif isinstance(raw_chars, int):
                body_chars = raw_chars
            else:
                body_chars = len(e.markdown or "")
            is_thin = bool((e.data or {}).get("thin_or_empty_warning")) if isinstance(e.data, dict) else False
            if is_thin or body_chars < _THIN_JS_SHELL_CHARS:
                norm = item["dedup_key"]
                if norm not in handoff_urls:
                    handoff_urls.add(norm)
                    visual_handoff.append({
                        "url": url,
                        "title": item["title"],
                        "source_step": item["source_step"],
                        "reason": "thin_js_shell",
                        "recommended_action": "browser_exec_screenshot",
                        "extracted_chars": body_chars,
                    })
                sections.append(
                    f"### Deep Read (read_{i}): {url}\n[thin/JS-shell extraction ({body_chars} body chars); routed to visual_handoff for browser_exec + vision]\n"
                )
                continue

            body = (e.markdown or "")[:_DEEP_READ_CHARS]
            if len(e.markdown or "") > _DEEP_READ_CHARS:
                total = raw_chars if isinstance(raw_chars, int) else len(e.markdown or "")
                body += (
                    f"\n[... truncated at {_DEEP_READ_CHARS} of {total} chars; "
                    f"full text: {e.raw_artifact_path or f'rgw read {url}'}]"
                )
            warn_prefix = f"Warnings: {'; '.join(warns)}\n" if warns else ""
            sections.append(f"### Deep Read (read_{i}): {url}\n{warn_prefix}{body}\n")

    if visual_handoff:
        sections.append(f"## Visual / Browser Handoff ({len(visual_handoff)} URLs)")
        for vh in visual_handoff:
            title_part = f" — {vh['title']}" if vh.get("title") else ""
            sections.append(f"- {vh['url']}{title_part} [{vh['reason']} -> {vh['recommended_action']}]")
        sections.append("")

    if security_refusals:
        sections.append(f"## Security / Policy Refusals — Not Routed to Browser ({len(security_refusals)})")
        for ref in security_refusals:
            sections.append(f"- {ref['url']} [{ref['stage']}: {ref['error']}]")
        sections.append("")

    if excluded_dead:
        sections.append(f"## Excluded Dead/Sunset Platforms ({len(excluded_dead)})")
        for ex in excluded_dead:
            sections.append(f"- {ex['url']} ({ex['reason']})")
        sections.append("")

    if excluded_invalid:
        sections.append(f"## Excluded Malformed URLs ({len(excluded_invalid)})")
        for ex in excluded_invalid:
            sections.append(f"- {ex['url']} ({ex['reason']})")
        sections.append("")

    if pack["feeds"]:
        sections.append("## Recommended $0 Practitioner Feeds (`web.feed_read`)")
        for f_url in pack["feeds"]:
            sections.append(f"- {f_url}")
        sections.append("")

    yt_channels = list(pack.get("youtube_channels") or [])
    if yt_channels:
        sections.append("## Recommended $0 Practitioner YouTube Channels (`social.youtube_channel`)")
        for ch in yt_channels:
            sections.append(f"- {ch} (https://www.youtube.com/{ch})")
        sections.append("")

    sections.append(
        "Anti-slop check: prefer artifacts with >=2 verifiable signals (live non-staging domain, measured outcomes/constraints, inspectable source/DOM/JSON, peer votes/reviews with Sponsored stripped, cross-platform author provenance)."
    )

    sanitized_md, san_stats = sanitize_markdown("\n".join(sections).strip())
    all_envs = list(res.values()) + list(read_envs.values())
    step_meta = {
        k: {"ok": v.ok, "ms": v.latency_ms, "cached": v.cached, "cost_usd": v.cost_usd, "error": v.error}
        for k, v in {**res, **read_envs}.items()
    }
    env = _recipe_envelope(
        "recipe.expert_scan",
        "recipe_expert_scan",
        [sanitized_md],
        all_envs,
        t0,
        {
            "topic": clean_topic,
            "requested_domain": domain,
            "resolved_domain": resolved_domain,
            "mode": normalized_mode,
            "allow_paid": allow_paid,
            "hn_query": hn_query,
            "selected_domains": selected_domains,
            "urls_read": urls_to_read,
            "read_warnings": read_warnings,
            "visual_handoff": visual_handoff,
            "security_refusals": security_refusals,
            "excluded_dead_urls": excluded_dead,
            "excluded_invalid_urls": excluded_invalid,
            "recommended_feeds": list(pack["feeds"]),
            "recommended_youtube_channels": yt_channels,
            "steps": step_meta,
        },
    )
    return env.model_copy(update={"sanitizer_stats": san_stats})
