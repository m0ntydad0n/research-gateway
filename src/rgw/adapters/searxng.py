"""Tier 1 ($0) SearXNG metasearch adapter.

Connects to an explicitly configured SEARXNG_URL, or an opt-in SSH host.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from urllib.parse import urlencode

import httpx

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text


def _fetch_searxng_local(base_url: str, params: dict[str, str], timeout: float) -> dict:
    url = base_url.rstrip("/") + "/search"
    resp = httpx.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _fetch_searxng_via_ssh(ssh_host: str, params: dict[str, str], timeout: float) -> dict:
    qs = urlencode(params)
    remote_py = (
        "import os, urllib.request\n"
        "sx = 'http://localhost:8888'\n"
        "envp = os.path.expanduser(os.environ.get('RGW_ENV_FILE', '~/.config/rgw/.env'))\n"
        "if os.path.exists(envp):\n"
        "  for l in open(envp):\n"
        "    if l.startswith('SEARXNG_URL='): sx = l.split('=',1)[1].strip().strip('\"\\\'')\n"
        f"u = sx.rstrip('/') + '/search?{qs}'\n"
        "print(urllib.request.urlopen(u, timeout=15).read().decode('utf-8','replace'))\n"
    )
    proc = subprocess.run(
        # BatchMode: never block on a host-key/password prompt; "--": host can't be read as an option.
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", ssh_host, "python3 -"],
        input=remote_py,
        text=True,
        capture_output=True,
        timeout=max(15.0, timeout + 5.0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SSH SearXNG error ({ssh_host}): {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout)


def search_searxng(
    query: str,
    *,
    limit: int = 10,
    categories: str = "general",
    language: str = "en-US",
    time_range: str | None = None,
    searxng_url: str | None = None,
    ssh_host: str | None = None,
    timeout: float = 15.0,
) -> Envelope:
    t0 = time.monotonic()
    params: dict[str, str] = {"q": query, "format": "json", "categories": categories, "language": language}
    if time_range:
        params["time_range"] = time_range

    base_url = (searxng_url or load_env_key("SEARXNG_URL") or "").strip()
    host_ssh = ssh_host if ssh_host is not None else os.environ.get("RGW_SEARXNG_SSH_HOST", "").strip()
    stage = "searxng_local" if base_url else f"searxng_ssh_{host_ssh}"

    try:
        if base_url:
            raw = _fetch_searxng_local(base_url, params, timeout=timeout)
        elif host_ssh:
            raw = _fetch_searxng_via_ssh(host_ssh, params, timeout=timeout)
        else:
            raise RuntimeError("Neither SEARXNG_URL nor RGW_SEARXNG_SSH_HOST is configured")
    except Exception as exc:
        return Envelope(
            ok=False,
            source="search.searxng",
            tier="tier1_free",
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            error=str(exc),
        ).finalize()

    unresponsive = raw.get("unresponsive_engines") or []
    raw_results = (raw.get("results") or [])[:limit]
    engines_seen = sorted({e for r in raw_results for e in (r.get("engines") or [])})
    degraded = len(unresponsive) > 0 and len(engines_seen) <= 1
    items = []
    citations = []
    md_lines = [f"# Search: {query}", ""]
    inv_total = 0
    now = utc_now_iso()

    for idx, r in enumerate(raw_results, 1):
        url = r.get("url") or ""
        title, i1 = sanitize_text((r.get("title") or "").strip())
        snippet, i2 = sanitize_text((r.get("content") or "").strip())
        inv_total += i1 + i2
        engines = r.get("engines") or []
        published = r.get("publishedDate") or ""
        items.append(
            {
                "rank": idx,
                "title": title,
                "url": url,
                "snippet": snippet[:300],
                "engines": engines,
                "published": published,
            }
        )
        citations.append(Citation(url=url, title=title, fetched_at=now, snippet=snippet[:200]))
        md_lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet[:240]}")

    if degraded or not items:
        down = "; ".join(
            f"{u[0]}: {u[1]}" if isinstance(u, (list, tuple)) and len(u) > 1 else str(u) for u in unresponsive
        )
        label = f"degraded: only {', '.join(engines_seen) or 'no engine'} answered" if degraded else "no results"
        md_lines.insert(1, f"⚠ {label}" + (f"; unresponsive: {down}" if down else "")
                        + " — results may be off-topic or incomplete; retry later or use another provider.")

    md = "\n".join(md_lines)
    return Envelope(
        ok=True,
        source="search.searxng",
        tier="tier1_free",
        fetched_at=now,
        cached=False,
        cost_usd=0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage=stage,
        sanitizer_stats={"invisible_chars_removed": inv_total},
        citations=citations,
        data={
            "query": query,
            "count": len(items),
            "engines_used": engines_seen,
            "unresponsive_engines": unresponsive,
            "degraded": degraded,
            "items": items,
        },
        markdown=md,
    ).finalize()
