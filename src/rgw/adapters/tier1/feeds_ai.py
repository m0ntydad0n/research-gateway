"""Tier 1 ($0) Generic Feed Reader (RSS/Atom/Podcast/Substack/YouTube) & Hugging Face Hub adapters.

Adapters (2):
  - web.feed_read   (SSRF-hardened stdlib XML RSS/Atom/Podcast/YouTube feed reader with link discovery)
  - ai.huggingface  (Hugging Face Hub public API: models, datasets, spaces, daily papers)
"""
from __future__ import annotations

import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx
from bs4 import BeautifulSoup

from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text
from rgw.core.ssrf import ResponseTooLargeError, SSRFBlockedError, safe_fetch

_FEED_MAX_BYTES = 4 * 1024 * 1024
_FEED_ACCEPT = "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, text/html;q=0.5"
_HF_UA = {"User-Agent": "rgw-research/0.1", "Accept": "application/json"}


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    want = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in want and child.text:
            return child.text.strip()
    return ""


def _discover_feed_url(html_text: str, base_url: str) -> str | None:
    soup = BeautifulSoup(html_text, "html.parser")
    for link in soup.find_all("link"):
        rels = [str(r).lower() for r in (link.get("rel") or [])]
        ltype = str(link.get("type") or "").lower()
        href = str(link.get("href") or "").strip()
        if "alternate" in rels and href and any(k in ltype for k in ("rss+xml", "atom+xml", "application/xml", "text/xml")):
            return urllib.parse.urljoin(base_url, href)
    return None


def _parse_feed_xml(xml_bytes: bytes, feed_url: str, limit: int) -> tuple[str, str, list[dict[str, Any]]]:
    if len(xml_bytes) > _FEED_MAX_BYTES or b"<!ENTITY" in xml_bytes.upper() or b"<!DOCTYPE" in xml_bytes.upper():
        raise ValueError("Feed XML rejected by size or XXE guard")
    root = ET.fromstring(xml_bytes)
    root_tag = _local_tag(root.tag)
    items: list[dict[str, Any]] = []

    if root_tag == "feed":
        feed_type = "atom"
        feed_title = sanitize_text(_child_text(root, "title") or feed_url)[0]
        for entry in root:
            if _local_tag(entry.tag) != "entry":
                continue
            title = sanitize_text(" ".join(_child_text(entry, "title").split()))[0]
            link = ""
            for child in entry:
                if _local_tag(child.tag) == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href and (not link or rel == "alternate"):
                        link = urllib.parse.urljoin(feed_url, href)
            pub = _child_text(entry, "published", "updated")[:19]
            summary_raw = _child_text(entry, "summary", "content", "description")
            if "<" in summary_raw and ">" in summary_raw:
                summary_raw = BeautifulSoup(summary_raw, "html.parser").get_text(" ", strip=True)
            summary = sanitize_text(" ".join(summary_raw.split()))[0][:280]
            author = ""
            for child in entry:
                if _local_tag(child.tag) == "author":
                    author = sanitize_text(_child_text(child, "name"))[0]
                    break
            rec: dict[str, Any] = {"title": title, "url": link, "published": pub, "author": author, "summary": summary}
            vid = _child_text(entry, "videoid")
            if vid:
                rec["video_id"] = vid
            items.append(rec)
            if len(items) >= limit:
                break
        return feed_type, feed_title, items

    # RSS 2.0 / Podcast XML / RDF 1.0 (RSS 1.0 puts <channel> and <item> as siblings under <rdf:RDF>)
    feed_type = "rdf" if root_tag == "rdf" else "rss"
    channel = None
    for child in root:
        if _local_tag(child.tag) == "channel":
            channel = child
            break
    header_elem = channel if channel is not None else root
    feed_title = sanitize_text(_child_text(header_elem, "title") or feed_url)[0]
    item_elems = [c for c in (channel if channel is not None else root) if _local_tag(c.tag) == "item"]
    if not item_elems and root is not channel:
        item_elems = [c for c in root if _local_tag(c.tag) == "item"]
    for item in item_elems:
        title = sanitize_text(" ".join(_child_text(item, "title").split()))[0]
        raw_link = _child_text(item, "link", "guid")
        if not raw_link:
            for attr_k, attr_v in item.attrib.items():
                if _local_tag(attr_k) == "about" and attr_v:
                    raw_link = attr_v.strip()
                    break
        link = urllib.parse.urljoin(feed_url, raw_link) if raw_link else ""
        pub = _child_text(item, "pubdate", "date")[:25]
        desc_raw = _child_text(item, "description", "summary", "encoded")
        if "<" in desc_raw and ">" in desc_raw:
            desc_raw = BeautifulSoup(desc_raw, "html.parser").get_text(" ", strip=True)
        summary = sanitize_text(" ".join(desc_raw.split()))[0][:280]
        author = sanitize_text(_child_text(item, "author", "creator"))[0]
        rec = {"title": title, "url": link, "published": pub, "author": author, "summary": summary}
        for child in item:
            if _local_tag(child.tag) == "enclosure" and child.attrib.get("url"):
                rec["enclosure_url"] = child.attrib["url"]
                if child.attrib.get("type"):
                    rec["enclosure_type"] = child.attrib["type"]
                break
        dur = _child_text(item, "duration")
        if dur:
            rec["duration"] = dur
        items.append(rec)
        if len(items) >= limit:
            break
    return feed_type, feed_title, items


def web_feed_read(url: str, limit: int = 15, discover: bool = True) -> Envelope:
    """Fetch and parse any public RSS, Atom, Podcast, Substack, or YouTube channel feed ($0, SSRF-hardened)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    capped = min(max(int(limit or 15), 1), 50)
    try:
        resp = safe_fetch(url, headers={"Accept": _FEED_ACCEPT}, timeout=15.0, max_bytes=_FEED_MAX_BYTES)
        if resp.status_code != 200:
            raise RuntimeError(f"Upstream returned HTTP {resp.status_code}")
        final_url = resp.url
        raw_bytes = resp.content
        ct = (resp.headers.get("content-type") or "").lower()
        discovered_from = None

        looks_html = "text/html" in ct or raw_bytes.lstrip()[:32].lower().startswith((b"<!doctype html", b"<html"))
        if looks_html and discover:
            alt = _discover_feed_url(resp.text, final_url)
            if not alt:
                raise RuntimeError(f"HTML page at {final_url} has no <link rel='alternate'> RSS/Atom feed")
            discovered_from = final_url
            resp2 = safe_fetch(alt, headers={"Accept": _FEED_ACCEPT}, timeout=15.0, max_bytes=_FEED_MAX_BYTES)
            if resp2.status_code != 200:
                raise RuntimeError(f"Discovered feed {alt} returned HTTP {resp2.status_code}")
            final_url = resp2.url
            raw_bytes = resp2.content

        feed_type, feed_title, items = _parse_feed_xml(raw_bytes, final_url, capped)
        citations: list[Citation] = []
        md_lines = [f"# Feed ({feed_type}): {feed_title}", f"Source: {final_url}", ""]
        for it in items:
            u = it.get("url") or final_url
            pub_tag = f"[{it['published']}] " if it.get("published") else ""
            extra = f" (video_id={it['video_id']})" if it.get("video_id") else (f" ({it['duration']})" if it.get("duration") else "")
            md_lines.append(f"- {pub_tag}{it['title']}{extra} — {u}")
            if it.get("summary"):
                md_lines.append(f"  {it['summary'][:200]}")
            citations.append(Citation(url=u, title=it["title"] or feed_title, fetched_at=now, snippet=(it.get("summary") or "")[:200]))
        if not citations:
            citations.append(Citation(url=final_url, title=feed_title, fetched_at=now))
        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="web.feed_read",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"feed_{feed_type}",
            citations=citations,
            data={
                "url": final_url,
                "discovered_from": discovered_from,
                "feed_type": feed_type,
                "title": feed_title,
                "count": len(items),
                "items": items,
            },
            markdown=md,
        ).finalize()
    except SSRFBlockedError as exc:
        return Envelope(ok=False, source="web.feed_read", latency_ms=int((time.monotonic() - t0) * 1000), stage="ssrf_guard", error=str(exc)).finalize()
    except ResponseTooLargeError as exc:
        return Envelope(ok=False, source="web.feed_read", latency_ms=int((time.monotonic() - t0) * 1000), stage="size_guard", error=str(exc)).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="web.feed_read", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()


def ai_huggingface(
    query: str = "",
    kind: str = "models",
    limit: int = 10,
    sort: str = "downloads",
    repo_id: str | None = None,
    revision: str | None = None,
    *,
    client: httpx.Client | None = None,
) -> Envelope:
    """Search Hugging Face Hub or inspect a revision-pinned dataset/model card ($0, no key)."""
    t0 = time.monotonic()
    now = utc_now_iso()
    k = (kind or "models").strip().lower()
    capped = min(max(int(limit or 10), 1), 30)
    q = (query or "").strip()
    if repo_id and repo_id.strip():
        from rgw.fusion.prototypes import fetch_hf_revision_card
        try:
            card = fetch_hf_revision_card(repo_id.strip(), kind=k if k in ("datasets", "models") else "datasets", revision=revision)
            if not card.get("ok"):
                return Envelope(ok=False, source="ai.huggingface", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), stage="huggingface_card", error=card.get("error") or "HF card lookup failed").finalize()
            cits = [Citation(url=card["api_url"], title=f"HF {card['kind']}: {card['repo_id']}", fetched_at=now)]
            if card.get("card_url"):
                cits.append(Citation(url=card["card_url"], title=f"README @ {card['revision_sha'][:10]}", fetched_at=now))
            md = "\n".join([
                f"# Hugging Face Card: {card['repo_id']} ({card['kind']})",
                f"- Revision SHA: `{card['revision_sha']}` | Gated: {card['gated']}",
                f"- Licenses: effective=`{card['effective_license']}` (source={card['license_source']}, quarantined={card['license_quarantined']}) | api=`{card['api_license']}` | card_frontmatter=`{card['card_frontmatter_license']}`",
            ])
            return Envelope(
                ok=True,
                source="ai.huggingface",
                fetched_at=now,
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage="huggingface_revision_card",
                citations=cits,
                data=card,
                markdown=md,
            ).finalize()
        except Exception as exc:
            return Envelope(ok=False, source="ai.huggingface", fetched_at=now, latency_ms=int((time.monotonic() - t0) * 1000), stage="huggingface_revision_card", error=str(exc)).finalize()
    try:
        c = client or httpx.Client(timeout=15.0)
        try:
            if k in ("models", "datasets", "spaces"):
                params: dict[str, Any] = {"search": q, "limit": capped, "sort": sort or "downloads", "direction": -1}
                r = c.get(f"https://huggingface.co/api/{k}", params=params, headers=_HF_UA)
                r.raise_for_status()
                raw = r.json() or []
                prefix = "" if k == "models" else f"{k}/"
                items, citations, md_lines = [], [], [f"# Hugging Face {k.title()}: {q}", ""]
                for row in raw[:capped]:
                    rid = row.get("id") or row.get("modelId") or ""
                    url = f"https://huggingface.co/{prefix}{rid}"
                    dl = row.get("downloads") or 0
                    likes = row.get("likes") or 0
                    tag = row.get("pipeline_tag") or row.get("sdk") or ""
                    gated = bool(row.get("gated"))
                    tags = [t for t in (row.get("tags") or []) if isinstance(t, str)][:8]
                    lic = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
                    rec = {
                        "id": rid,
                        "kind": k,
                        "downloads": dl,
                        "likes": likes,
                        "tag": tag,
                        "license": lic,
                        "gated": gated,
                        "last_modified": (row.get("lastModified") or "")[:10],
                        "url": url,
                    }
                    items.append(rec)
                    citations.append(Citation(url=url, title=f"{rid} ({dl} dl, {likes} likes)", fetched_at=now))
                    meta = ", ".join(x for x in (tag, lic, "gated" if gated else "") if x)
                    md_lines.append(f"- {rid} ({dl} dl, {likes} likes" + (f", {meta}" if meta else "") + f") — {url}")
            elif k == "papers":
                r = c.get("https://huggingface.co/api/daily_papers", params={"limit": 50}, headers=_HF_UA)
                r.raise_for_status()
                ql = q.lower()
                raw = r.json() or []
                matched = [
                    row for row in raw
                    if not ql or ql in ((row.get("paper") or {}).get("title") or row.get("title") or "").lower()
                    or ql in ((row.get("paper") or {}).get("summary") or "").lower()
                ][:capped]
                items, citations, md_lines = [], [], [f"# Hugging Face Papers: {q or 'Daily'}", ""]
                for row in matched:
                    p = row.get("paper") or {}
                    pid = p.get("id") or ""
                    title = sanitize_text(p.get("title") or row.get("title") or pid)[0]
                    summ = sanitize_text(" ".join((p.get("summary") or "").split()))[0][:240]
                    up = p.get("upvotes") or 0
                    url = f"https://huggingface.co/papers/{pid}" if pid else "https://huggingface.co/papers"
                    items.append({"id": pid, "title": title, "upvotes": up, "summary": summ, "url": url})
                    citations.append(Citation(url=url, title=f"{title} ({up} upvotes)", fetched_at=now, snippet=summ))
                    md_lines.append(f"- [{up} up] {title} — {url}\n  {summ[:180]}")
            else:
                raise ValueError(f"Unsupported kind: {kind!r} (use models | datasets | spaces | papers)")
        finally:
            if client is None:
                c.close()

        md = "\n".join(md_lines)
        return Envelope(
            ok=True,
            source="ai.huggingface",
            fetched_at=now,
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"huggingface_{k}",
            citations=citations,
            data={"query": q, "kind": k, "count": len(items), "items": items},
            markdown=md,
        ).finalize()
    except Exception as exc:
        return Envelope(ok=False, source="ai.huggingface", latency_ms=int((time.monotonic() - t0) * 1000), error=str(exc)).finalize()
