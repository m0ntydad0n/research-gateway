"""Tier 1 ($0) Tech, Domain, Package Registry & Security adapters.

Adapters (6):
  - intel.domain_rdap_dns_ct  (RDAP + DNS A/AAAA/MX/TXT/NS + crt.sh CT subdomains)
  - github.repo_intel         (GitHub repo metadata + latest releases)
  - github.search             (GitHub repositories search)
  - hn.search                 (Hacker News Algolia API)
  - registry.package          (npm, PyPI, Crates.io metadata)
  - security.cve_osv_kev      (OSV.dev package vulns or NVD CVE + CISA KEV lookup)
"""
from __future__ import annotations

import concurrent.futures
import gzip
import io
import os
import re
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urljoin, urlparse

import dns.resolver
import httpx
from bs4 import BeautifulSoup

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_markdown, sanitize_text
from rgw.core.ssrf import SSRFBlockedError, safe_fetch, validate_url_syntax
from rgw.extract.pipeline import extract_url

_GH_TOKEN_CACHE: str | None = None


def _gh_headers() -> dict[str, str]:
    global _GH_TOKEN_CACHE
    hdrs = {"Accept": "application/vnd.github+json", "User-Agent": "rgw-research/0.1"}
    if _GH_TOKEN_CACHE is None:
        tok = os.environ.get("GITHUB_TOKEN", "").strip()
        if not tok:
            try:
                p = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=3)
                if p.returncode == 0:
                    tok = p.stdout.strip()
            except Exception:
                tok = ""
        _GH_TOKEN_CACHE = tok
    if _GH_TOKEN_CACHE:
        hdrs["Authorization"] = f"Bearer {_GH_TOKEN_CACHE}"
    return hdrs


def intel_domain_rdap_dns_ct(domain: str, include_ct: bool = True, include_tranco: bool = True) -> Envelope:
    t0 = time.monotonic()
    dom = domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
    now = utc_now_iso()
    dns_records: dict[str, list[str]] = {}
    for rtype in ("A", "AAAA", "NS", "MX", "TXT"):
        try:
            ans = dns.resolver.resolve(dom, rtype, lifetime=4.0)
            dns_records[rtype] = [r.to_text()[:180] for r in ans][:10]
        except Exception:
            dns_records[rtype] = []

    rdap_info: dict[str, Any] = {}
    try:
        r = httpx.get(f"https://rdap.org/domain/{dom}", timeout=10.0, follow_redirects=True)
        if r.status_code == 200:
            raw = r.json()
            events = {e.get("eventAction"): e.get("eventDate") for e in (raw.get("events") or [])}
            rdap_info = {
                "handle": raw.get("handle"),
                "status": raw.get("status") or [],
                "registration": events.get("registration"),
                "expiration": events.get("expiration"),
                "last_changed": events.get("last changed"),
            }
    except Exception as exc:
        rdap_info = {"error": str(exc)[:120]}

    subdomains: list[str] = []
    if include_ct:
        try:
            r = httpx.get(f"https://crt.sh/?q=%.{dom}&output=json", timeout=10.0)
            if r.status_code == 200:
                seen: set[str] = set()
                for row in r.json()[:200]:
                    for name in str(row.get("name_value", "")).splitlines():
                        n = name.strip().lower().lstrip("*.")
                        if n.endswith(dom) and n not in seen:
                            seen.add(n)
                subdomains = sorted(seen)[:30]
        except Exception:
            pass

    tranco_rank: int | None = None
    tranco_date: str | None = None
    if include_tranco:
        try:
            rt = httpx.get(f"https://tranco-list.eu/api/ranks/domain/{dom}", timeout=4.0)
            if rt.status_code == 200:
                ranks = rt.json().get("ranks") or []
                if ranks:
                    latest_tr = sorted(ranks, key=lambda x: str(x.get("date") or ""))[-1]
                    tranco_rank = latest_tr.get("rank")
                    tranco_date = latest_tr.get("date")
        except Exception:
            pass

    md_lines = [
        f"# Domain Intel: {dom}",
        f"RDAP registered: {rdap_info.get('registration')} | expires: {rdap_info.get('expiration')}",
        f"A: {', '.join(dns_records.get('A') or [])}",
        f"NS: {', '.join(dns_records.get('NS') or [])}",
        f"MX: {', '.join(dns_records.get('MX') or [])}",
    ]
    if tranco_rank is not None:
        md_lines.append(f"Tranco Top-1M rank: #{tranco_rank} ({tranco_date})")
    if subdomains:
        md_lines.append(f"CT subdomains ({len(subdomains)} shown): {', '.join(subdomains[:15])}")
    md = "\n".join(md_lines)
    return Envelope(
        ok=True,
        source="intel.domain_rdap_dns_ct",
        fetched_at=now,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="rdap_dns_ct",
        citations=[Citation(url=f"https://rdap.org/domain/{dom}", title=f"RDAP/DNS: {dom}", fetched_at=now)],
        data={"domain": dom, "rdap": rdap_info, "dns": dns_records, "tranco_rank": tranco_rank, "tranco_date": tranco_date, "ct_subdomains": subdomains},
        markdown=md,
    ).finalize()


def _gh_get_same_host(url: str, *, headers: dict[str, str], params: dict[str, Any] | None = None, timeout: float = 15.0) -> httpx.Response:
    """Follow up to 3 same-host HTTPS redirects on api.github.com (handles moved/renamed repos safely)."""
    current = url
    cur_params = params
    for _ in range(4):
        r = httpx.get(current, params=cur_params, headers=headers, timeout=timeout, follow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            nxt = urljoin(current, r.headers["location"])
            parsed = urlparse(nxt)
            if parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.github.com":
                raise RuntimeError(f"Refused off-host GitHub API redirect to {parsed.hostname!r}")
            current = nxt
            cur_params = None
            continue
        return r
    raise RuntimeError("Exceeded max GitHub API redirects")


def github_repo_intel(repo: str) -> Envelope:
    t0 = time.monotonic()
    slug = repo.strip().removeprefix("https://github.com/").strip("/")
    now = utc_now_iso()
    try:
        hdrs = _gh_headers()
        r = _gh_get_same_host(f"https://api.github.com/repos/{slug}", headers=hdrs, timeout=15.0)
        r.raise_for_status()
        d = r.json()
        canonical_slug = d.get("full_name") or slug
        rels = []
        rr = _gh_get_same_host(f"https://api.github.com/repos/{canonical_slug}/releases", params={"per_page": 5}, headers=hdrs, timeout=10.0)
        if rr.status_code == 200:
            rels = [{"tag": x.get("tag_name"), "published": (x.get("published_at") or "")[:10], "name": sanitize_text(x.get("name") or "")[0]} for x in rr.json()]
        desc = sanitize_text(d.get("description") or "")[0]
        lic = (d.get("license") or {}).get("spdx_id")
        info = {
            "full_name": d.get("full_name"),
            "stars": d.get("stargazers_count"),
            "forks": d.get("forks_count"),
            "open_issues": d.get("open_issues_count"),
            "language": d.get("language"),
            "license": lic,
            "pushed_at": d.get("pushed_at"),
            "topics": d.get("topics") or [],
            "description": desc,
            "url": d.get("html_url"),
            "recent_releases": rels,
        }
        md_lines = [
            f"# GitHub: {info['full_name']}",
            f"Stars: {info['stars']} | Forks: {info['forks']} | Lang: {info['language']} | License: {lic} | Last push: {(info['pushed_at'] or '')[:10]}",
            desc,
        ]
        if rels:
            md_lines.append("Recent releases: " + ", ".join(f"{x['tag']} ({x['published']})" for x in rels))
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="github.repo_intel",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="github_api",
            citations=[Citation(url=info["url"], title=info["full_name"], fetched_at=now, snippet=desc)],
            data=info,
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="github.repo_intel", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def github_search(query: str, sort: str = "stars", limit: int = 10, scope: str = "repositories") -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    if not isinstance(query, str) or not query.strip():
        return Envelope(ok=False, source="github.search", stage="param_error", error="query must be a non-empty string").finalize()
    if not isinstance(scope, str):
        return Envelope(ok=False, source="github.search", stage="param_error", error="scope must be repositories, code, or users").finalize()
    if not isinstance(sort, str):
        return Envelope(ok=False, source="github.search", stage="param_error", error="sort must be a string").finalize()
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return Envelope(ok=False, source="github.search", stage="param_error", error=f"limit={limit!r} must be a positive integer").finalize()

    q_clean = query.strip()
    sc = (scope or "repositories").strip().lower()
    if sc not in ("repositories", "code", "users"):
        return Envelope(
            ok=False,
            source="github.search",
            stage="param_error",
            error=f"Unsupported scope {scope!r}; expected repositories, code, or users",
        ).finalize()
    sort_clean = (sort or "").strip().lower()
    clamped_limit = min(30, limit)
    try:
        if sc == "users":
            user_params: dict[str, Any] = {"q": q_clean, "per_page": clamped_limit}
            if sort_clean in ("followers", "repositories", "joined"):
                user_params["sort"] = sort_clean
            elif sort_clean not in ("", "stars", "updated"):
                return Envelope(
                    ok=False,
                    source="github.search",
                    stage="param_error",
                    error=f"Unsupported sort {sort!r} for scope='users'; expected followers, repositories, joined, or default",
                ).finalize()
            r = httpx.get(
                "https://api.github.com/search/users",
                params=user_params,
                headers=_gh_headers(),
                timeout=15.0,
            )
            r.raise_for_status()
            raw = r.json()
            items, citations, md_lines = [], [], [f"# GitHub Users Search: {q_clean}", ""]
            for x in (raw.get("items") or [])[:clamped_limit]:
                login = sanitize_text(str(x.get("login") or ""))[0]
                utype = sanitize_text(str(x.get("type") or "User"))[0]
                url = str(x.get("html_url") or "").strip()
                rec = {
                    "login": login,
                    "id": x.get("id"),
                    "type": utype,
                    "score": x.get("score"),
                    "avatar_url": x.get("avatar_url"),
                    "url": url,
                }
                items.append(rec)
                if url:
                    citations.append(Citation(url=url, title=f"@{login} ({utype})", fetched_at=now))
                md_lines.append(f"- @{login} ({utype}) — {url}")
            if not items:
                md_lines.append("- No matching GitHub users found.")
            md = "\n".join(md_lines)
            return Envelope(
                ok=True,
                source="github.search",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="github_users_search",
                citations=citations,
                data={"query": q_clean, "scope": "users", "total_count": raw.get("total_count", len(items)), "items": items},
                markdown=md,
            ).finalize()
        if sc == "code":
            hdrs = {**_gh_headers(), "Accept": "application/vnd.github.text-match+json"}
            r = httpx.get(
                "https://api.github.com/search/code",
                params={"q": q_clean, "per_page": clamped_limit},
                headers=hdrs,
                timeout=15.0,
            )
            r.raise_for_status()
            raw = r.json()
            items, citations, md_lines = [], [], [f"# GitHub Code Search: {q_clean}", ""]
            for x in (raw.get("items") or [])[:clamped_limit]:
                repo_name = (x.get("repository") or {}).get("full_name") or ""
                fpath = x.get("path") or ""
                url = x.get("html_url") or ""
                frags = [m.get("fragment") or "" for m in (x.get("text_matches") or [])[:2]]
                snippet = sanitize_text(" ... ".join(" ".join(f.split()) for f in frags if f))[0][:220]
                rec = {"repo": repo_name, "path": fpath, "name": x.get("name"), "snippet": snippet, "url": url}
                items.append(rec)
                citations.append(Citation(url=url, title=f"{repo_name}:{fpath}", fetched_at=now, snippet=snippet))
                md_lines.append(f"- {repo_name}:{fpath} — {url}" + (f"\n  {snippet}" if snippet else ""))
            md = "\n".join(md_lines)
            return Envelope(
                ok=True,
                source="github.search",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="github_code_search",
                citations=citations,
                data={"query": q_clean, "scope": "code", "total_count": raw.get("total_count", len(items)), "items": items},
                markdown=md,
            ).finalize()
        r = httpx.get(
            "https://api.github.com/search/repositories",
            params={"q": q_clean, "sort": sort_clean or "stars", "per_page": clamped_limit},
            headers=_gh_headers(),
            timeout=15.0,
        )
        r.raise_for_status()
        raw = r.json()
        items, citations, md_lines = [], [], [f"# GitHub Search: {q_clean}", ""]
        for x in (raw.get("items") or [])[:clamped_limit]:
            desc = sanitize_text(x.get("description") or "")[0][:180]
            rec = {
                "full_name": x.get("full_name"),
                "stars": x.get("stargazers_count"),
                "language": x.get("language"),
                "license": (x.get("license") or {}).get("spdx_id"),
                "pushed_at": (x.get("pushed_at") or "")[:10],
                "description": desc,
                "url": x.get("html_url"),
            }
            items.append(rec)
            citations.append(Citation(url=rec["url"], title=f"{rec['full_name']} ({rec['stars']}*)", fetched_at=now, snippet=desc))
            md_lines.append(f"- {rec['full_name']} ({rec['stars']}*, {rec['language']}, {rec['pushed_at']}): {desc} — {rec['url']}")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="github.search",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="github_api",
            citations=citations,
            data={"query": q_clean, "scope": "repositories", "total_count": raw.get("total_count", len(items)), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="github.search", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def _split_hn_query(query: str) -> list[str]:
    """Split standalone boolean OR into union sub-queries and strip literal AND."""
    parts = [p.strip() for p in re.split(r"\s+OR\s+", query.strip()) if p.strip()]
    cleaned: list[str] = []
    for p in parts[:4]:
        q = re.sub(r"\bAND\b", " ", p)
        q = " ".join(q.split())
        if q and q not in cleaned:
            cleaned.append(q)
    return cleaned or [query.strip()]


def hn_search(query: str, limit: int = 10, tags: str = "story") -> Envelope:
    t0 = time.monotonic()
    now = utc_now_iso()
    try:
        sub_queries = _split_hn_query(query)
        seen_ids: set[str] = set()
        merged_hits: list[dict[str, Any]] = []
        for sq in sub_queries:
            r = httpx.get(
                "https://hn.algolia.com/api/v1/search",
                params={"query": sq, "tags": tags, "hitsPerPage": limit},
                timeout=15.0,
            )
            r.raise_for_status()
            for h in r.json().get("hits") or []:
                oid = str(h.get("objectID") or "")
                if oid and oid in seen_ids:
                    continue
                if oid:
                    seen_ids.add(oid)
                merged_hits.append(h)
        if len(sub_queries) > 1:
            merged_hits.sort(key=lambda h: int(h.get("points") or 0), reverse=True)

        items, citations, md_lines = [], [], [f"# Hacker News Search: {query}", ""]
        for h in merged_hits[:limit]:
            title = sanitize_text(h.get("title") or h.get("story_title") or "")[0]
            hn_url = f"https://news.ycombinator.com/item?id={h.get('objectID')}"
            url = h.get("url") or hn_url
            pts = h.get("points") or 0
            cmts = h.get("num_comments") or 0
            dt = (h.get("created_at") or "")[:10]
            items.append({"title": title, "points": pts, "comments": cmts, "date": dt, "url": url, "hn_url": hn_url})
            citations.append(Citation(url=hn_url, title=f"HN ({pts}p/{cmts}c): {title}", fetched_at=now))
            md_lines.append(f"- [{pts}p/{cmts}c {dt}] {title} — {url} (HN: {hn_url})")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="hn.search",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="hn_algolia",
            citations=citations,
            data={"query": query, "sub_queries": sub_queries, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="hn.search", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


TRUSTED_GH_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def github_issues_prs(
    repo: str,
    query: str = "",
    state: str = "all",
    kind: str = "all",
    trusted_only: bool = False,
    limit: int = 15,
) -> Envelope:
    """Fetch GitHub issues/PRs with author_association tagging and prompt-injection defense."""
    t0 = time.monotonic()
    slug = repo.strip().removeprefix("https://github.com/").strip("/")
    now = utc_now_iso()
    capped = min(max(int(limit or 15), 1), 30)
    st = state.strip().lower() if state else "all"
    kd = kind.strip().lower() if kind else "all"
    try:
        hdrs = _gh_headers()
        if query.strip():
            q_parts = [f"repo:{slug}", query.strip()]
            if st in ("open", "closed"):
                q_parts.append(f"state:{st}")
            if kd in ("issue", "issues"):
                q_parts.append("is:issue")
            elif kd in ("pr", "prs", "pull", "pulls"):
                q_parts.append("is:pr")
            r = httpx.get(
                "https://api.github.com/search/issues",
                params={"q": " ".join(q_parts), "sort": "updated", "order": "desc", "per_page": min(50, capped * 2 if trusted_only else capped)},
                headers=hdrs,
                timeout=15.0,
            )
            r.raise_for_status()
            raw_items = r.json().get("items") or []
        else:
            r = httpx.get(
                f"https://api.github.com/repos/{slug}/issues",
                params={"state": st if st in ("open", "closed", "all") else "all", "sort": "updated", "direction": "desc", "per_page": min(50, capped * 2 if trusted_only else capped)},
                headers=hdrs,
                timeout=15.0,
            )
            r.raise_for_status()
            raw_items = r.json() or []

        items: list[dict[str, Any]] = []
        citations: list[Citation] = []
        total_comments_removed = 0
        total_inv_removed = 0
        filtered_untrusted = 0
        md_lines = [f"# GitHub Issues/PRs: {slug}" + (f" ({query})" if query else ""), ""]

        for row in raw_items:
            is_pr = "pull_request" in row
            if kd in ("issue", "issues") and is_pr:
                continue
            if kd in ("pr", "prs", "pull", "pulls") and not is_pr:
                continue
            assoc = str(row.get("author_association") or "NONE").upper()
            trusted = assoc in TRUSTED_GH_ASSOCIATIONS
            if trusted_only and not trusted:
                filtered_untrusted += 1
                continue

            raw_title = str(row.get("title") or "")
            clean_title, t_stats = sanitize_markdown(raw_title)
            raw_body = str(row.get("body") or "")
            clean_body, b_stats = sanitize_markdown(raw_body)
            total_comments_removed += t_stats["comments_removed"] + b_stats["comments_removed"]
            total_inv_removed += t_stats["invisible_chars_removed"] + b_stats["invisible_chars_removed"]
            body_excerpt = " ".join(clean_body.split())[:800]

            url = str(row.get("html_url") or "")
            num = row.get("number")
            author = (row.get("user") or {}).get("login") or "unknown"
            labels = [lb.get("name") for lb in (row.get("labels") or []) if isinstance(lb, dict) and lb.get("name")]
            rec = {
                "number": num,
                "kind": "pr" if is_pr else "issue",
                "state": row.get("state"),
                "title": clean_title.strip(),
                "author": author,
                "author_association": assoc,
                "trusted_maintainer": trusted,
                "comments": row.get("comments") or 0,
                "updated_at": (row.get("updated_at") or "")[:10],
                "labels": labels[:6],
                "url": url,
                "body_excerpt": body_excerpt,
            }
            items.append(rec)
            citations.append(Citation(url=url, title=f"{slug}#{num}: {rec['title']}", fetched_at=now, snippet=body_excerpt[:240]))
            trust_badge = "trusted" if trusted else f"external:{assoc}"
            md_lines.append(f"- #{num} [{rec['kind']}/{rec['state']} | {trust_badge} | {rec['updated_at']}] {rec['title']} — {url}")
            if body_excerpt:
                md_lines.append(f"  {body_excerpt[:240]}")
            if len(items) >= capped:
                break

        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="github.issues_prs",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="github_api",
            sanitizer_stats={"comments_removed": total_comments_removed, "invisible_chars_removed": total_inv_removed},
            citations=citations,
            data={
                "repo": slug,
                "query": query,
                "state": st,
                "kind": kd,
                "trusted_only": trusted_only,
                "filtered_untrusted": filtered_untrusted,
                "count": len(items),
                "items": items,
            },
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="github.issues_prs", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,180})\]\(([^)\s]{1,500})")
_DOCS_INDEX_MAX_BYTES = 2 * 1024 * 1024  # Hard 2 MB cap for llms.txt; never auto-fetch llms-full.txt
_SITEMAP_MAX_BYTES = 8 * 1024 * 1024     # Allow larger XML sitemaps (e.g. Google Developers shards)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}")
_STOPWORDS = {"the", "and", "for", "with", "from", "how", "what", "that", "this", "into", "using", "use", "docs", "api"}


def _registered_domain(host: str) -> str:
    parts = [p for p in host.lower().strip(".").split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    # Handle common two-part public suffixes (.co.uk, .com.au, etc.)
    if parts[-2] in ("co", "com", "org", "net", "gov", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _is_allowed_doc_url(candidate_url: str, base_host: str, allow_subdomains: bool) -> bool:
    try:
        scheme, host, _ = validate_url_syntax(candidate_url)
    except SSRFBlockedError:
        return False
    if scheme not in ("http", "https"):
        return False
    parsed = urlparse(candidate_url)
    # Never follow links to multi-megabyte llms-full.txt bundles
    if parsed.path.lower().endswith("llms-full.txt"):
        return False
    h = host.lower()
    bh = base_host.lower()
    if h == bh:
        return True
    if allow_subdomains and _registered_domain(h) == _registered_domain(bh):
        return True
    return False


def _parse_llms_txt_links(raw_text: str, base_url: str, base_host: str, allow_subdomains: bool) -> tuple[list[dict[str, str]], int]:
    """Discovery-file-poisoning defense: extract ONLY [title](href) links, drop prose & off-origin URLs."""
    cleaned, _ = sanitize_markdown(raw_text)
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    dropped_off_origin = 0
    for m in _MD_LINK_RE.finditer(cleaned):
        title = " ".join(m.group(1).split())[:140]
        href = m.group(2).strip().strip("<>\"'")
        if not href or href.startswith(("#", "mailto:", "javascript:", "data:")):
            dropped_off_origin += 1
            continue
        abs_url = urljoin(base_url, href).split("#", 1)[0]
        if not _is_allowed_doc_url(abs_url, base_host, allow_subdomains):
            dropped_off_origin += 1
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        links.append({"url": abs_url, "title": title})
    return links, dropped_off_origin


def _parse_sitemap_xml(xml_bytes: bytes, base_host: str, allow_subdomains: bool) -> tuple[list[dict[str, str]], list[str], int]:
    """Parse <url><loc> and <sitemap><loc> from sitemap XML (including .xml.gz); drop off-origin entries."""
    if xml_bytes[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(xml_bytes)) as stream:
                xml_bytes = stream.read(_SITEMAP_MAX_BYTES + 1)
        except Exception:
            return [], [], 0
    if len(xml_bytes) > _SITEMAP_MAX_BYTES or b"<!ENTITY" in xml_bytes.upper() or b"<!DOCTYPE" in xml_bytes.upper():
        return [], [], 0
    urls: list[dict[str, str]] = []
    child_sitemaps: list[str] = []
    dropped = 0
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return [], [], 0
    tag_low = root.tag.lower()
    is_index = tag_low.endswith("sitemapindex")
    seen: set[str] = set()
    for elem in root.iter():
        if elem.tag.lower().endswith("loc") and elem.text:
            loc = elem.text.strip().split("#", 1)[0]
            if not _is_allowed_doc_url(loc, base_host, allow_subdomains):
                dropped += 1
                continue
            if loc in seen:
                continue
            seen.add(loc)
            if is_index:
                child_sitemaps.append(loc)
            else:
                path_title = urlparse(loc).path.strip("/").replace("-", " ").replace("/", " / ") or loc
                urls.append({"url": loc, "title": path_title[:140]})
    return urls, child_sitemaps, dropped


def _rank_doc_candidates(candidates: list[dict[str, str]], query: str) -> list[dict[str, Any]]:
    q_tokens = [t for t in _TOKEN_RE.findall(query.lower()) if t not in _STOPWORDS]
    if not q_tokens:
        q_tokens = _TOKEN_RE.findall(query.lower())
    scored: list[dict[str, Any]] = []
    for idx, c in enumerate(candidates):
        url_low = c["url"].lower()
        path_low = urlparse(url_low).path
        title_low = c["title"].lower()
        score = 0.0
        for tok in q_tokens:
            if tok in title_low:
                score += 3.0
            if f"/{tok}" in path_low or f"-{tok}" in path_low or f"{tok}-" in path_low:
                score += 2.5
            elif tok in path_low:
                score += 1.5
        if query.strip().lower() in title_low:
            score += 4.0
        if path_low.endswith(".md"):
            score += 0.3
        scored.append({**c, "score": round(score, 2), "_orig_idx": idx})
    scored.sort(key=lambda x: (-x["score"], x["_orig_idx"]))
    return scored


def web_docs_scan(
    url: str,
    query: str,
    max_pages: int = 5,
    allow_subdomains: bool = True,
    max_chars_per_page: int = 3200,
) -> Envelope:
    """Discover & extract top matching pages from a docs site via /llms.txt or /sitemap.xml ($0)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    capped = min(max(int(max_pages or 5), 1), 8)
    try:
        scheme, host, port = validate_url_syntax(url)
        origin = f"{scheme}://{host}" + (f":{port}" if (scheme == "http" and port != 80) or (scheme == "https" and port != 443) else "")
        candidates: list[dict[str, str]] = []
        index_source = "none"
        dropped_off_origin = 0

        # Step 1: Probe scoped <path>/llms.txt (if subpath given) then /llms.txt (hard 2 MB cap; NEVER auto-fetch /llms-full.txt)
        parsed_in = urlparse(url)
        in_path = (parsed_in.path or "").rstrip("/")
        llms_probes: list[str] = []
        if in_path and not in_path.endswith(".txt"):
            llms_probes.append(f"{origin}{in_path}/llms.txt")
        llms_probes.append(f"{origin}/llms.txt")
        for llms_url in llms_probes:
            try:
                r_llms = safe_fetch(llms_url, headers={"Accept": "text/markdown, text/plain;q=0.9"}, timeout=12.0, max_bytes=_DOCS_INDEX_MAX_BYTES)
                ct_llms = (r_llms.headers.get("content-type") or "").lower()
                looks_html = "text/html" in ct_llms or r_llms.text.lstrip()[:32].lower().startswith(("<!doctype", "<html"))
                if r_llms.status_code == 200 and not looks_html:
                    candidates, dropped_off_origin = _parse_llms_txt_links(r_llms.text, r_llms.url, host, allow_subdomains)
                    if candidates:
                        index_source = "llms_txt"
                        break
            except SSRFBlockedError:
                raise
            except Exception:
                pass

        # Step 2: Fallback to /sitemap.xml (up to 3 child sitemaps if sitemapindex)
        if not candidates:
            sm_url = f"{origin}/sitemap.xml"
            try:
                r_sm = safe_fetch(sm_url, headers={"Accept": "application/xml, text/xml;q=0.9, */*;q=0.5"}, timeout=12.0, max_bytes=_SITEMAP_MAX_BYTES)
                if r_sm.status_code == 200:
                    sm_urls, child_sitemaps, drp = _parse_sitemap_xml(r_sm.content, host, allow_subdomains)
                    dropped_off_origin += drp
                    candidates.extend(sm_urls)
                    if child_sitemaps:
                        # Rank child sitemap URLs against query before fetching up to 3 shards in parallel
                        ranked_sm = _rank_doc_candidates([{"url": u, "title": u} for u in child_sitemaps], query)[:3]
                        def _fetch_child_sm(csm: dict[str, Any]) -> tuple[list[dict[str, str]], int]:
                            try:
                                rc = safe_fetch(csm["url"], timeout=12.0, max_bytes=_SITEMAP_MAX_BYTES)
                                if rc.status_code == 200:
                                    cu, _, cdrp = _parse_sitemap_xml(rc.content, host, allow_subdomains)
                                    return cu, cdrp
                            except Exception:
                                pass
                            return [], 0
                        with concurrent.futures.ThreadPoolExecutor(max_workers=len(ranked_sm)) as sm_pool:
                            for cu, cdrp in sm_pool.map(_fetch_child_sm, ranked_sm):
                                dropped_off_origin += cdrp
                                candidates.extend(cu)
                    if candidates:
                        index_source = "sitemap_xml"
            except SSRFBlockedError:
                raise
            except Exception:
                pass

        # Step 3: Bounded same-origin HTML link crawl fallback when /llms.txt and /sitemap.xml are absent
        if not candidates:
            _STATIC_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2", ".ttf", ".zip", ".tar", ".gz")
            try:
                r_home = safe_fetch(url, headers={"Accept": "text/html, application/xhtml+xml;q=0.9"}, timeout=12.0, max_bytes=_DOCS_INDEX_MAX_BYTES)
                if r_home.status_code == 200:
                    soup = BeautifulSoup(r_home.text, "html.parser")
                    seen_h: set[str] = set()
                    for a in soup.find_all("a", href=True):
                        href = str(a.get("href") or "").strip()
                        if not href or href.startswith(("#", "mailto:", "javascript:", "data:")):
                            continue
                        abs_u = urljoin(r_home.url, href).split("#", 1)[0]
                        if urlparse(abs_u).path.lower().endswith(_STATIC_EXT):
                            continue
                        if not _is_allowed_doc_url(abs_u, host, allow_subdomains):
                            dropped_off_origin += 1
                            continue
                        if abs_u in seen_h:
                            continue
                        seen_h.add(abs_u)
                        title_txt = sanitize_text(" ".join(a.get_text(" ", strip=True).split()))[0][:140] or urlparse(abs_u).path
                        candidates.append({"url": abs_u, "title": title_txt})
                        if len(candidates) >= 400:
                            break
                    if candidates:
                        index_source = "html_links"
            except SSRFBlockedError:
                raise
            except Exception:
                pass

        if not candidates:
            return Envelope(
                ok=False,
                source="web.docs_scan",
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="index_not_found",
                error=f"No valid /llms.txt, /sitemap.xml, or same-origin HTML links found for {origin}",
            ).finalize()

        ranked = _rank_doc_candidates(candidates, query)
        # Prefer positive matches; fall back to top index entries if query was broad
        positive = [c for c in ranked if c["score"] > 0]
        selected = (positive if positive else ranked)[:capped]

        def _fetch_one(cand: dict[str, Any]) -> tuple[dict[str, Any], Envelope]:
            env = extract_url(cand["url"], max_chars=max_chars_per_page, allow_paid_fallback=False, timeout=18.0)
            return cand, env

        pages: list[dict[str, Any]] = []
        citations: list[Citation] = []
        md_parts = [
            f"# Docs Scan: {host} — {query}",
            f"Index: {index_source} ({len(candidates)} links, {dropped_off_origin} off-origin dropped, {len(selected)} extracted)",
            "",
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
            for cand, env in pool.map(_fetch_one, selected):
                if env.ok:
                    d = env.data or {}
                    title = str(d.get("title") or cand["title"] or cand["url"])
                    final_u = str(d.get("final_url") or cand["url"])
                    pages.append({
                        "url": final_u,
                        "title": title,
                        "score": cand["score"],
                        "stage": env.stage,
                        "chars": d.get("chars", len(env.markdown or "")),
                    })
                    citations.append(Citation(url=final_u, title=title, fetched_at=now, snippet=(env.markdown or "")[:240]))
                    md_parts.append(f"## {title} ({env.stage})\nURL: {final_u}\n\n{(env.markdown or '')[:max_chars_per_page]}\n")
                else:
                    pages.append({"url": cand["url"], "title": cand["title"], "score": cand["score"], "error": env.error})

        md = "\n".join(md_parts).strip()
        return Envelope(
            ok=len(citations) > 0,
            source="web.docs_scan",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"docs_{index_source}",
            citations=citations,
            data={
                "origin": origin,
                "query": query,
                "index_source": index_source,
                "total_candidates": len(candidates),
                "dropped_off_origin": dropped_off_origin,
                "extracted_count": len(citations),
                "pages": pages,
            },
            markdown=md,
            error=None if citations else "All selected doc pages failed extraction",
        ).finalize()
    except SSRFBlockedError as exc:
        return Envelope(ok=False, source="web.docs_scan", latency_ms=int((time.monotonic() - t0) * 1000), stage="ssrf_guard", error=str(exc)).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="web.docs_scan", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


_DEPS_DEV_SYSTEMS: dict[str, str] = {
    "go": "go",
    "golang": "go",
    "maven": "maven",
    "java": "maven",
    "rubygems": "rubygems",
    "ruby": "rubygems",
    "nuget": "nuget",
    "dotnet": "nuget",
    "pypi": "pypi",
    "npm": "npm",
    "crates": "cargo",
    "cargo": "cargo",
    "rust": "cargo",
}


def _fetch_deps_dev(system: str, pkg: str) -> dict[str, Any]:
    enc_pkg = urllib.parse.quote(pkg, safe="")
    r = httpx.get(f"https://api.deps.dev/v3/systems/{system}/packages/{enc_pkg}", timeout=15.0)
    r.raise_for_status()
    raw = r.json()
    versions = raw.get("versions") or []
    default_v = next((v for v in versions if v.get("isDefault")), versions[-1] if versions else {})
    ver_str = (default_v.get("versionKey") or {}).get("version") or ""
    licenses: list[str] = []
    advisories: list[str] = []
    links: dict[str, str] = {}
    if ver_str:
        enc_v = urllib.parse.quote(ver_str, safe="")
        rv = httpx.get(f"https://api.deps.dev/v3/systems/{system}/packages/{enc_pkg}/versions/{enc_v}", timeout=15.0)
        if rv.status_code == 200:
            vd = rv.json()
            licenses = [x for x in (vd.get("licenses") or []) if isinstance(x, str)]
            advisories = [str(a.get("id")) for a in (vd.get("advisoryKeys") or []) if isinstance(a, dict) and a.get("id")]
            for lk in vd.get("links") or []:
                if lk.get("label") and lk.get("url"):
                    links[str(lk["label"]).lower()] = str(lk["url"])
    home = links.get("homepage") or links.get("source_repo") or f"https://deps.dev/{system}/{enc_pkg}"
    return {
        "ecosystem": system,
        "name": pkg,
        "version": ver_str,
        "summary": f"deps.dev metadata ({len(versions)} versions, {len(advisories)} advisories)",
        "license": ", ".join(licenses) if licenses else None,
        "advisories": advisories,
        "published_at": default_v.get("publishedAt"),
        "home_page": home,
        "deps_dev_url": f"https://deps.dev/{system}/{enc_pkg}",
    }


def _clean_pkg_url(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    u = sanitize_text(val.strip())[0].strip()
    if u.startswith("git+"):
        u = u[4:]
    return u if u.startswith(("http://", "https://")) else None


def _pick_repo_url(project_urls: dict[str, str], fallback: str | None = None) -> str | None:
    preferred = ("source", "repository", "source code", "code", "github", "homepage", "home")
    lowered = {k.strip().lower(): v for k, v in project_urls.items() if v}
    for key in preferred:
        if key in lowered:
            return lowered[key]
    for v in project_urls.values():
        if "github.com/" in v.lower() or "gitlab.com/" in v.lower():
            return v
    return fallback


def registry_package(ecosystem: str, name: str) -> Envelope:
    t0 = time.monotonic()
    eco = ecosystem.strip().lower()
    pkg = name.strip()
    now = utc_now_iso()
    try:
        if eco == "pypi":
            url = f"https://pypi.org/pypi/{pkg}/json"
            r = httpx.get(url, timeout=15.0)
            r.raise_for_status()
            info = r.json().get("info") or {}
            raw_purls_obj = info.get("project_urls")
            raw_purls: dict[str, Any] = raw_purls_obj if isinstance(raw_purls_obj, dict) else {}
            project_urls = {
                sanitize_text(str(k))[0]: cleaned
                for k, v in raw_purls.items()
                if (cleaned := _clean_pkg_url(v))
            }
            raw_home = _clean_pkg_url(info.get("home_page"))
            repo_url = _pick_repo_url(project_urls, fallback=raw_home)
            data = {
                "ecosystem": "pypi",
                "name": info.get("name"),
                "version": info.get("version"),
                "summary": sanitize_text(info.get("summary") or "")[0],
                "license": info.get("license") or info.get("license_expression"),
                "requires_python": info.get("requires_python"),
                "home_page": info.get("project_url") or f"https://pypi.org/project/{pkg}/",
                "project_urls": project_urls,
                "repository_url": repo_url,
            }
        elif eco == "npm":
            url = f"https://registry.npmjs.org/{pkg}"
            r = httpx.get(url, timeout=15.0)
            r.raise_for_status()
            d = r.json()
            latest = (d.get("dist-tags") or {}).get("latest")
            raw_repo = d.get("repository")
            repo_str = raw_repo.get("url") if isinstance(raw_repo, dict) else raw_repo
            repo_url = _clean_pkg_url(repo_str)
            bugs_raw = d.get("bugs")
            bugs_url = _clean_pkg_url(bugs_raw.get("url") if isinstance(bugs_raw, dict) else bugs_raw)
            project_urls: dict[str, str] = {}
            if (hp := _clean_pkg_url(d.get("homepage"))):
                project_urls["Homepage"] = hp
            if repo_url:
                project_urls["Repository"] = repo_url
            if bugs_url:
                project_urls["Issues"] = bugs_url
            data = {
                "ecosystem": "npm",
                "name": d.get("name"),
                "version": latest,
                "summary": sanitize_text(d.get("description") or "")[0],
                "license": d.get("license"),
                "home_page": f"https://www.npmjs.com/package/{pkg}",
                "project_urls": project_urls,
                "repository_url": repo_url,
            }
        elif eco in ("crates", "cargo", "rust"):
            url = f"https://crates.io/api/v1/crates/{pkg}"
            r = httpx.get(url, headers={"User-Agent": "rgw-research/0.1 (research-gateway)"}, timeout=15.0)
            r.raise_for_status()
            c = r.json().get("crate") or {}
            project_urls = {}
            for lbl, key in (("Repository", "repository"), ("Homepage", "homepage"), ("Documentation", "documentation")):
                if (u := _clean_pkg_url(c.get(key))):
                    project_urls[lbl] = u
            data = {
                "ecosystem": "crates",
                "name": c.get("name"),
                "version": c.get("max_stable_version") or c.get("newest_version"),
                "summary": sanitize_text(c.get("description") or "")[0],
                "downloads": c.get("downloads"),
                "home_page": f"https://crates.io/crates/{pkg}",
                "project_urls": project_urls,
                "repository_url": project_urls.get("Repository"),
            }
        elif eco in ("homebrew", "brew", "homebrew_cask", "cask"):
            is_cask = eco in ("homebrew_cask", "cask")
            kind = "cask" if is_cask else "formula"
            url = f"https://formulae.brew.sh/api/{kind}/{pkg}.json"
            r = httpx.get(url, timeout=15.0)
            r.raise_for_status()
            b = r.json()
            analytics = b.get("analytics") or {}
            inst = analytics.get("install") or {}
            ver = b.get("version") if is_cask else ((b.get("versions") or {}).get("stable") or "")
            project_urls = {}
            if (hp := _clean_pkg_url(b.get("homepage"))):
                project_urls["Homepage"] = hp
            head_url = _clean_pkg_url(((b.get("urls") or {}).get("head") or {}).get("url"))
            if head_url:
                project_urls["Repository"] = head_url
            data = {
                "ecosystem": f"homebrew_{kind}",
                "name": b.get("token") if is_cask else b.get("name"),
                "version": ver,
                "summary": sanitize_text(b.get("desc") or "")[0],
                "license": b.get("license"),
                "installs_30d": (inst.get("30d") or {}).get(pkg),
                "installs_90d": (inst.get("90d") or {}).get(pkg),
                "installs_365d": (inst.get("365d") or {}).get(pkg),
                "home_page": b.get("homepage") or f"https://formulae.brew.sh/{kind}/{pkg}",
                "project_urls": project_urls,
                "repository_url": head_url,
            }
        elif eco in ("go", "golang", "maven", "java", "rubygems", "ruby", "nuget", "dotnet"):
            data = _fetch_deps_dev(_DEPS_DEV_SYSTEMS[eco], pkg)
        else:
            raise ValueError(f"Unsupported ecosystem: {ecosystem!r} (use pypi | npm | crates | go | maven | rubygems | nuget | homebrew | cask)")
        md = f"# Package: {data['name']} ({data['ecosystem']} {data['version']})\n{data.get('summary','')}\nLicense: {data.get('license') or 'unknown'}\nURL: {data['home_page']}"
        return Envelope(
            ok=True,
            source="registry.package",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"registry_{eco}",
            citations=[Citation(url=str(data["home_page"] or ""), title=f"{data['name']} {data['version']}", fetched_at=now)],
            data=data,
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="registry.package", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


_CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
_CISA_KEV_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None
_CISA_KEV_TTL_S = 3600.0


def _load_cisa_kev() -> dict[str, dict[str, Any]] | None:
    """Load CISA KEV catalog keyed by uppercase CVE ID (1-hour in-process cache).

    Returns None when the feed is unreachable and nothing is cached: KEV status is then
    unknown, which callers must not report as "not in KEV".
    """
    global _CISA_KEV_CACHE
    now_m = time.monotonic()
    if _CISA_KEV_CACHE is not None and (now_m - _CISA_KEV_CACHE[0]) < _CISA_KEV_TTL_S:
        return _CISA_KEV_CACHE[1]
    try:
        r = httpx.get(_CISA_KEV_URL, headers={"User-Agent": "rgw-research/0.1"}, timeout=12.0)
        r.raise_for_status()
        by_cve: dict[str, dict[str, Any]] = {}
        for row in r.json().get("vulnerabilities") or []:
            cid = str(row.get("cveID") or "").upper()
            if cid:
                by_cve[cid] = row
        _CISA_KEV_CACHE = (now_m, by_cve)
        return by_cve
    except Exception:
        return _CISA_KEV_CACHE[1] if _CISA_KEV_CACHE is not None else None


def security_cve_osv_kev(query: str, ecosystem: str | None = None, limit: int = 10, kev_only: bool = False) -> Envelope:
    """Query OSV.dev (when ecosystem given), CISA KEV catalog (kev_only=True), or NVD CVE 2.0 API enriched with CISA KEV."""
    t0 = time.monotonic()
    now = utc_now_iso()
    q = query.strip()
    try:
        items, citations = [], []
        extra: dict[str, Any] = {}
        kev_loaded = _load_cisa_kev()
        kev_known = kev_loaded is not None
        kev_map = kev_loaded or {}
        if kev_only and not kev_known:
            return Envelope(ok=False, source="security.cve_osv_kev", latency_ms=int((time.monotonic() - t0) * 1000),
                            error="CISA KEV catalog unavailable (feed fetch failed); cannot list known-exploited CVEs").finalize()

        def kev_flag(hit: dict[str, Any] | None) -> bool | None:
            return (hit is not None) if kev_known else None

        if kev_only:
            ql = q.lower()
            matched_kev = [
                row for cid, row in kev_map.items()
                if not ql
                or ql in cid.lower()
                or ql in str(row.get("vendorProject") or "").lower()
                or ql in str(row.get("product") or "").lower()
                or ql in str(row.get("vulnerabilityName") or "").lower()
                or ql in str(row.get("shortDescription") or "").lower()
            ]
            matched_kev.sort(key=lambda r: str(r.get("dateAdded") or ""), reverse=True)
            md_lines = [f"# CISA KEV Catalog: {q or 'Latest'} ({min(len(matched_kev), limit)} of {len(matched_kev)} shown)", ""]
            for row in matched_kev[:limit]:
                cid = str(row.get("cveID") or "")
                name = sanitize_text(str(row.get("vulnerabilityName") or ""))[0]
                desc = sanitize_text(str(row.get("shortDescription") or ""))[0][:240]
                url = f"https://nvd.nist.gov/vuln/detail/{cid}"
                rec = {
                    "id": cid,
                    "vendor": row.get("vendorProject"),
                    "product": row.get("product"),
                    "name": name,
                    "in_cisa_kev": True,
                    "kev_date_added": row.get("dateAdded"),
                    "kev_due_date": row.get("dueDate"),
                    "kev_ransomware": row.get("knownRansomwareCampaignUse"),
                    "summary": desc,
                    "url": url,
                }
                items.append(rec)
                citations.append(Citation(url=url, title=f"{cid} (CISA KEV): {name}", fetched_at=now, snippet=desc))
                md_lines.append(f"- {cid} [KEV added {rec['kev_date_added']} | due {rec['kev_due_date']}]: {rec['vendor']} {rec['product']} — {name} — {url}")
            stage = "cisa_kev"
        elif ecosystem:
            r = httpx.post("https://api.osv.dev/v1/query", json={"package": {"name": q, "ecosystem": ecosystem}}, timeout=15.0)
            r.raise_for_status()
            raw = r.json()
            all_vulns = raw.get("vulns") or []
            vulns = all_vulns[:limit]
            has_more = bool(raw.get("next_page_token"))
            extra = {"total_returned": len(all_vulns), "has_more": has_more}
            more = "; more pages upstream (next_page_token)" if has_more else ""
            md_lines = [f"# OSV Vulnerabilities: {ecosystem}/{q} ({len(vulns)} of {len(all_vulns)} shown{more})", ""]
            for v in vulns:
                vid = v.get("id", "")
                aliases = v.get("aliases") or []
                kev_hit = kev_map.get(vid.upper()) or next((kev_map[a.upper()] for a in aliases if a.upper() in kev_map), None)
                summ = sanitize_text(v.get("summary") or (v.get("details") or "")[:180])[0]
                url = f"https://osv.dev/vulnerability/{vid}"
                rec = {"id": vid, "aliases": aliases, "in_cisa_kev": kev_flag(kev_hit), "summary": summ, "modified": v.get("modified"), "url": url}
                if kev_hit:
                    rec["kev_date_added"] = kev_hit.get("dateAdded")
                    rec["kev_due_date"] = kev_hit.get("dueDate")
                    rec["kev_ransomware"] = kev_hit.get("knownRansomwareCampaignUse")
                items.append(rec)
                citations.append(Citation(url=url, title=vid, fetched_at=now, snippet=summ))
                kev_badge = " [CISA KEV]" if kev_hit else ""
                md_lines.append(f"- {vid}{kev_badge} ({', '.join(aliases)}): {summ} — {url}")
            stage = "osv_dev"
        else:
            nvd_url = "https://services.nvd.nist.gov/rest/json/cves/2.0"
            params: dict[str, Any] = {"cveId": q.upper()} if q.upper().startswith("CVE-") else {"keywordSearch": q, "resultsPerPage": limit}
            r = httpx.get(nvd_url, params=params, timeout=20.0)
            r.raise_for_status()
            raw = r.json()
            vulns = (raw.get("vulnerabilities") or [])[:limit]
            total = raw.get("totalResults")
            order = "NVD default order (oldest first)"
            if "keywordSearch" in params and isinstance(total, int) and total > len(vulns):
                # NVD keyword results are oldest-first; one extra request fetches the newest page.
                try:
                    r2 = httpx.get(nvd_url, params={**params, "startIndex": max(0, total - limit)}, timeout=20.0)
                    r2.raise_for_status()
                    vulns = list(reversed((r2.json().get("vulnerabilities") or [])[-limit:]))
                    order = "newest first (last NVD page, reversed)"
                except Exception as exc:
                    order = f"NVD default order (oldest first; newest page unavailable: {exc})"
            extra = {"total_results": total, "order": order}
            md_lines = [f"# NVD CVEs: {q} ({len(vulns)} of {total if total is not None else 'unknown'} shown, {order})", ""]
            for row in vulns:
                c = row.get("cve") or {}
                cid = c.get("id", "")
                kev_hit = kev_map.get(cid.upper())
                descs = c.get("descriptions") or []
                en = next((d.get("value") for d in descs if d.get("lang") == "en"), "")
                summ = sanitize_text(en[:260])[0]
                url = f"https://nvd.nist.gov/vuln/detail/{cid}"
                rec = {"id": cid, "published": (c.get("published") or "")[:10], "in_cisa_kev": kev_flag(kev_hit), "summary": summ, "url": url}
                if kev_hit:
                    rec["kev_date_added"] = kev_hit.get("dateAdded")
                    rec["kev_due_date"] = kev_hit.get("dueDate")
                    rec["kev_ransomware"] = kev_hit.get("knownRansomwareCampaignUse")
                items.append(rec)
                citations.append(Citation(url=url, title=cid, fetched_at=now, snippet=summ))
                kev_badge = " [CISA KEV]" if kev_hit else ""
                md_lines.append(f"- {cid}{kev_badge} ({(c.get('published') or '')[:10]}): {summ} — {url}")
            stage = "nvd_cve"
        if not kev_known:
            md_lines.insert(1, "CISA KEV status unknown (catalog unavailable); in_cisa_kev is null, not false.")
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="security.cve_osv_kev",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=stage,
            citations=citations,
            data={"query": q, "ecosystem": ecosystem, "kev_only": kev_only, "kev_status": "ok" if kev_known else "unavailable",
                  "kev_catalog_size": len(kev_map) if kev_known else None, "count": len(items), **extra, "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="security.cve_osv_kev", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
