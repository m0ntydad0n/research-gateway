"""Day 5 $0 Central-Bank, BIS, Regional Fed, and World Bank OKR feed & read recipe.

Uses verified $0 issuer feeds and public APIs (never guessing broken RSS endpoints):
  - Federal Reserve Board FEDS RSS (`https://www.federalreserve.gov/feeds/feds.xml`)
  - Federal Reserve Board IFDP RSS (`https://www.federalreserve.gov/feeds/ifdp.xml`)
  - BIS Working Papers RDF (`https://www.bis.org/doclist/wppubls.rss`)
  - Regional Fed verified indexes (NY Fed, St. Louis/FRASER via IDEAS, Atlanta Fed embedded list,
    SF Fed, Chicago Fed filtered archive)
  - World Bank Open Knowledge Repository DSpace API (`openknowledge.worldbank.org/server/api/...`)
    separating report PDFs from `.xlsx` supplement workbooks and inspecting exact sheet names!
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup

from rgw.core.coverage import annotate_envelope_coverage
from rgw.core.models import Citation, Envelope, utc_now_iso
from rgw.core.sanitizer import sanitize_text
from rgw.core.ssrf import safe_fetch

if TYPE_CHECKING:
    from rgw.core.router import Gateway


MACRO_ISSUERS: dict[str, dict[str, Any]] = {
    "feds": {
        "name": "Federal Reserve Board — FEDS",
        "kind": "rss",
        "url": "https://www.federalreserve.gov/feeds/feds.xml",
        "rights_note": "Board default public domain subject to exceptions; verify per-paper notice.",
    },
    "ifdp": {
        "name": "Federal Reserve Board — IFDP",
        "kind": "rss",
        "url": "https://www.federalreserve.gov/feeds/ifdp.xml",
        "rights_note": "Board default public domain subject to exceptions; verify per-paper notice.",
    },
    "bis": {
        "name": "Bank for International Settlements — Working Papers",
        "kind": "rdf",
        "url": "https://www.bis.org/doclist/wppubls.rss",
        "rights_note": "BIS copyright; verify terms before redistribution.",
    },
    "nyfed": {
        "name": "Federal Reserve Bank of New York — Staff Reports",
        "kind": "html_index",
        "url": "https://www.newyorkfed.org/research/staff_reports",
        "link_pattern": r"/research/staff_reports/sr\d+\.html",
        "rights_note": "Regional Reserve Bank copyright; not Board public domain.",
    },
    "stlouisfed": {
        "name": "Federal Reserve Bank of St. Louis — Working Papers (IDEAS -> FRASER)",
        "kind": "html_index",
        "url": "https://ideas.repec.org/s/fip/fedlwp.html",
        "link_pattern": r"/p/fip/fedlwp/\d+\.html",
        "rights_note": "Regional Reserve Bank / FRASER; verify per-item terms.",
    },
    "atlantafed": {
        "name": "Federal Reserve Bank of Atlanta — Working Papers",
        "kind": "html_index",
        "url": "https://www.atlantafed.org/research-and-data/publications/working-papers",
        "link_pattern": r"/research-and-data/publications/working-papers/20\d\d/",
        "rights_note": "Regional Reserve Bank; separate paper PDF from online appendix PDF.",
    },
    "sffed": {
        "name": "Federal Reserve Bank of San Francisco — Working Papers",
        "kind": "html_index",
        "url": "https://www.frbsf.org/research-and-insights/publications/working-papers/",
        "link_pattern": r"/research-and-insights/publications/working-papers/",
        "rights_note": "Regional Reserve Bank copyright; not Board public domain.",
    },
    "chicagofed": {
        "name": "Federal Reserve Bank of Chicago — Working Papers",
        "kind": "html_index",
        "url": "https://www.chicagofed.org/publications/publication-listing?filter_series=012AE8CBBFAF461981729EE5A82D1C30",
        "link_pattern": r"/publications/working-papers/",
        "rights_note": "Regional Reserve Bank copyright; not Board public domain.",
    },
    "worldbank_okr": {
        "name": "World Bank Open Knowledge Repository (DSpace API)",
        "kind": "dspace_api",
        "url": "https://openknowledge.worldbank.org/server/api/discover/search/objects",
        "rights_note": "Check per-item dc.rights / CC license metadata; separate report PDF from supplement workbooks.",
    },
}


def classify_artifact_role(url: str = "", filename: str = "", title: str = "") -> str:
    """Strictly separate paper, appendix, workbook, supplement, and data dictionary roles."""
    hay = f"{url} {filename} {title}".lower()
    ext = ""
    for candidate in (filename.lower(), urllib.parse.urlparse(url).path.lower()):
        if "." in candidate.rsplit("/", 1)[-1]:
            ext = "." + candidate.rsplit(".", 1)[-1].rsplit(".", 1)[-1]
            break
    if ext in (".xlsx", ".xls", ".xlsm", ".ods") or "workbook" in hay or "spreadsheet" in hay:
        return "workbook"
    if "dictionary" in hay or "codebook" in hay or (ext in (".tsv", ".csv") and "dict" in hay):
        return "data_dictionary"
    if "appendix" in hay or "online-appendix" in hay or "_app" in hay:
        return "appendix"
    if "supplement" in hay or "annex" in hay or "data-file" in hay or ext in (".zip", ".csv", ".tsv", ".dta", ".rds"):
        return "supplement"
    if "slides" in hay or "presentation" in hay or "plenary" in hay or ext in (".pptx", ".ppt"):
        return "slides"
    return "paper"


def inspect_xlsx_sheets(content: bytes) -> list[str]:
    """Parse exact sheet names from an .xlsx workbook using stdlib zipfile + XML (zero extra deps)."""
    if not content:
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            if "xl/workbook.xml" not in zf.namelist():
                return []
            xml_bytes = zf.read("xl/workbook.xml")
            if b"<!ENTITY" in xml_bytes.upper() or b"<!DOCTYPE" in xml_bytes.upper():
                return []
            root = ET.fromstring(xml_bytes)
            names: list[str] = []
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1].lower() if "}" in elem.tag else elem.tag.lower()
                if tag == "sheet" and elem.attrib.get("name"):
                    names.append(elem.attrib["name"])
            return names
    except Exception:
        return []


def inspect_zip_archive(content: bytes) -> dict[str, Any]:
    """Inspect a .zip supplement archive: list member names and sheet names for embedded .xlsx workbooks."""
    if not content:
        return {"member_count": 0, "members": [], "workbooks": []}
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            members = [n for n in zf.namelist() if not n.endswith("/") and not n.startswith("__MACOSX/")]
            workbooks: list[dict[str, Any]] = []
            for name in members:
                if name.lower().endswith((".xlsx", ".xlsm")):
                    sheets = inspect_xlsx_sheets(zf.read(name))
                    workbooks.append({"name": name, "sheet_count": len(sheets), "sheet_names": sheets})
            return {"member_count": len(members), "members": members, "workbook_count": len(workbooks), "workbooks": workbooks}
    except Exception:
        return {"member_count": 0, "members": [], "workbook_count": 0, "workbooks": []}


def _fetch_html_issuer_links(spec: dict[str, Any], limit: int) -> dict[str, Any]:
    url = spec["url"]
    pattern = re.compile(spec["link_pattern"], re.IGNORECASE)
    resp = safe_fetch(url, headers={"Accept": "text/html,application/xhtml+xml"}, timeout=20.0, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": url, "items": [], "error": f"HTTP {resp.status_code}"}
    html = resp.text
    seen: set[str] = set()
    items: list[dict[str, Any]] = []

    # Atlanta Fed embeds working paper links in JSON script payloads even when rendered shell looks sparse
    for m in re.finditer(r'"((?:https?://[^"\s]+)?' + spec["link_pattern"] + r'[^"\s]*)"', html, re.IGNORECASE):
        full_url = urllib.parse.urljoin(resp.url, m.group(1))
        if full_url not in seen and full_url.rstrip("/") != url.rstrip("/"):
            seen.add(full_url)
            items.append({
                "title": urllib.parse.unquote(full_url.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ").replace(".html", ""),
                "url": full_url,
                "artifact_role": classify_artifact_role(url=full_url),
                "source_extraction": "embedded_json",
            })
            if len(items) >= limit:
                break

    if len(items) < limit:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if not pattern.search(href):
                continue
            full_url = urllib.parse.urljoin(resp.url, href)
            if full_url in seen or full_url.rstrip("/") == url.rstrip("/"):
                continue
            seen.add(full_url)
            title = sanitize_text(" ".join(a.get_text(" ", strip=True).split()))[0]
            items.append({
                "title": title or full_url.rsplit("/", 1)[-1],
                "url": full_url,
                "artifact_role": classify_artifact_role(url=full_url, title=title),
                "source_extraction": "html_anchor",
            })
            if len(items) >= limit:
                break

    return {
        "ok": True,
        "status": resp.status_code,
        "url": resp.url,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "items": items,
        "rights_note": spec["rights_note"],
    }


def _fetch_worldbank_okr(
    query: str,
    *,
    limit: int = 3,
    inspect_workbooks: bool = True,
    max_workbook_bytes: int = 12 * 1024 * 1024,
) -> dict[str, Any]:
    """Query World Bank OKR DSpace API -> item bundles -> ORIGINAL bitstreams with separate paper/workbook roles."""
    q = (query or "inflation").strip()
    base = "https://openknowledge.worldbank.org/server/api"
    search_url = f"{base}/discover/search/objects?query={urllib.parse.quote(q)}&size={min(max(limit, 1), 10)}"
    resp = safe_fetch(search_url, headers={"Accept": "application/json"}, timeout=20.0, max_bytes=4 * 1024 * 1024)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "url": search_url, "items": [], "error": f"HTTP {resp.status_code}"}
    payload = json.loads(resp.text)
    objs = (((payload.get("_embedded") or {}).get("searchResult") or {}).get("_embedded") or {}).get("objects") or []

    items: list[dict[str, Any]] = []
    for obj in objs[:limit]:
        idx_obj = ((obj.get("_embedded") or {}).get("indexableObject")) or {}
        item_uuid = idx_obj.get("uuid") or idx_obj.get("id")
        meta = idx_obj.get("metadata") or {}
        title = ((meta.get("dc.title") or [{}])[0].get("value") if isinstance(meta.get("dc.title"), list) else None) or idx_obj.get("name") or ""
        issued = ((meta.get("dc.date.issued") or [{}])[0].get("value") if isinstance(meta.get("dc.date.issued"), list) else None) or ""
        license_uri = ((meta.get("dc.rights.uri") or [{}])[0].get("value") if isinstance(meta.get("dc.rights.uri"), list) else None)
        handle = idx_obj.get("handle")
        item_url = f"https://openknowledge.worldbank.org/handle/{handle}" if handle else (f"{base}/core/items/{item_uuid}" if item_uuid else search_url)

        files: list[dict[str, Any]] = []
        if item_uuid:
            bundles_url = f"{base}/core/items/{item_uuid}/bundles"
            b_resp = safe_fetch(bundles_url, headers={"Accept": "application/json"}, timeout=15.0, max_bytes=2 * 1024 * 1024)
            if b_resp.status_code == 200:
                b_json = json.loads(b_resp.text)
                bundles = ((b_json.get("_embedded") or {}).get("bundles")) or []
                for bundle in bundles:
                    if (bundle.get("name") or "").upper() != "ORIGINAL":
                        continue
                    b_uuid = bundle.get("uuid")
                    if not b_uuid:
                        continue
                    bs_url = f"{base}/core/bundles/{b_uuid}/bitstreams"
                    bs_resp = safe_fetch(bs_url, headers={"Accept": "application/json"}, timeout=15.0, max_bytes=2 * 1024 * 1024)
                    if bs_resp.status_code != 200:
                        continue
                    bitstreams = ((json.loads(bs_resp.text).get("_embedded") or {}).get("bitstreams")) or []
                    for bs in bitstreams:
                        bs_uuid = bs.get("uuid")
                        fname = bs.get("name") or ""
                        size_bytes = int(bs.get("sizeBytes") or 0)
                        content_url = f"{base}/core/bitstreams/{bs_uuid}/content" if bs_uuid else ""
                        role = classify_artifact_role(url=content_url, filename=fname, title=title)
                        f_rec: dict[str, Any] = {
                            "uuid": bs_uuid,
                            "name": fname,
                            "size_bytes": size_bytes,
                            "url": content_url,
                            "artifact_role": role,
                            "checksum": (bs.get("checkSum") or {}).get("value"),
                            "checksum_algorithm": (bs.get("checkSum") or {}).get("checkSumAlgorithm"),
                        }
                        if inspect_workbooks and content_url and size_bytes <= max_workbook_bytes:
                            if role == "workbook":
                                wb_resp = safe_fetch(content_url, timeout=25.0, max_bytes=max_workbook_bytes)
                                if wb_resp.status_code == 200:
                                    sheets = inspect_xlsx_sheets(wb_resp.content)
                                    f_rec["sheet_count"] = len(sheets)
                                    f_rec["sheet_names"] = sheets
                                    f_rec["content_sha256"] = hashlib.sha256(wb_resp.content).hexdigest()
                            elif fname.lower().endswith(".zip"):
                                zip_resp = safe_fetch(content_url, timeout=25.0, max_bytes=max_workbook_bytes)
                                if zip_resp.status_code == 200:
                                    zinfo = inspect_zip_archive(zip_resp.content)
                                    f_rec["archive_member_count"] = zinfo["member_count"]
                                    f_rec["archive_members"] = zinfo["members"]
                                    f_rec["archive_workbook_count"] = zinfo["workbook_count"]
                                    f_rec["archive_workbooks"] = zinfo["workbooks"]
                                    f_rec["content_sha256"] = hashlib.sha256(zip_resp.content).hexdigest()
                        files.append(f_rec)

        items.append({
            "uuid": item_uuid,
            "title": sanitize_text(str(title))[0],
            "issued": issued,
            "url": item_url,
            "license_uri": license_uri,
            "files": files,
            "paper_files": [f for f in files if f["artifact_role"] == "paper"],
            "appendix_files": [f for f in files if f["artifact_role"] == "appendix"],
            "workbook_files": [f for f in files if f["artifact_role"] == "workbook"],
            "supplement_files": [f for f in files if f["artifact_role"] in ("supplement", "data_dictionary")],
        })

    return {
        "ok": True,
        "status": resp.status_code,
        "url": search_url,
        "query": q,
        "content_sha256": hashlib.sha256(resp.content).hexdigest(),
        "items": items,
        "rights_note": MACRO_ISSUERS["worldbank_okr"]["rights_note"],
    }


def recipe_macro_issuers(
    gw: "Gateway",
    *,
    issuers: str = "feds,ifdp,bis,worldbank_okr",
    query: str = "inflation",
    limit: int = 5,
    inspect_workbooks: bool = True,
    no_cache: bool = False,
    run_id: str | None = None,
) -> Envelope:
    """Fetch $0 macro-issuer working papers via verified feeds, regional links, and World Bank OKR."""
    t0 = time.monotonic()
    now = utc_now_iso()
    requested = [s.strip().lower() for s in str(issuers or "").split(",") if s.strip()]
    if not requested or requested == ["all"]:
        requested = list(MACRO_ISSUERS.keys())
    unknown = [k for k in requested if k not in MACRO_ISSUERS]
    if unknown:
        env = Envelope(
            ok=False,
            source="recipe.macro_issuers",
            stage="param_error",
            fetched_at=now,
            error=f"Unknown issuer(s): {', '.join(unknown)}. Valid: {', '.join(MACRO_ISSUERS)}",
        ).finalize()
        return annotate_envelope_coverage(env)

    issuer_results: dict[str, Any] = {}
    citations: list[Citation] = []
    seen_urls: set[str] = set()
    sections = [f"# Macro Issuer Working Papers ($0 Direct Issuers)", f"Issuers: {', '.join(requested)} | Query (OKR): {query}", ""]

    for key in requested:
        spec = MACRO_ISSUERS[key]
        kind = spec["kind"]
        try:
            if kind in ("rss", "rdf"):
                feed_env = gw.call("web.feed_read", {"url": spec["url"], "limit": limit, "discover": False}, no_cache=no_cache, run_id=run_id)
                raw_items = list((feed_env.data or {}).get("items") or []) if feed_env.ok else []
                enriched = [
                    {
                        **it,
                        "artifact_role": classify_artifact_role(url=str(it.get("url") or ""), title=str(it.get("title") or "")),
                    }
                    for it in raw_items
                ]
                issuer_results[key] = {
                    "ok": feed_env.ok,
                    "name": spec["name"],
                    "kind": kind,
                    "url": spec["url"],
                    "count": len(enriched),
                    "items": enriched,
                    "rights_note": spec["rights_note"],
                    "coverage": feed_env.coverage,
                    "error": feed_env.error,
                }
                if feed_env.ok and spec["url"] not in seen_urls:
                    seen_urls.add(spec["url"])
                    citations.append(Citation(url=spec["url"], title=spec["name"], source=f"macro_issuer.{key}", fetched_at=now))
                sections.append(f"## {spec['name']} ({len(enriched)} items)")
                for it in enriched:
                    sections.append(f"- [{it['artifact_role']}] {it.get('title')} — {it.get('url')}")
                sections.append("")
            elif kind == "html_index":
                res = _fetch_html_issuer_links(spec, limit=limit)
                issuer_results[key] = {"name": spec["name"], "kind": kind, **res, "count": len(res.get("items") or [])}
                if res.get("ok") and spec["url"] not in seen_urls:
                    seen_urls.add(spec["url"])
                    citations.append(Citation(url=spec["url"], title=spec["name"], source=f"macro_issuer.{key}", fetched_at=now))
                sections.append(f"## {spec['name']} ({len(res.get('items') or [])} links)")
                for it in res.get("items") or []:
                    sections.append(f"- [{it['artifact_role']}] {it.get('title')} — {it.get('url')}")
                sections.append("")
            elif kind == "dspace_api":
                res = _fetch_worldbank_okr(query, limit=min(limit, 5), inspect_workbooks=inspect_workbooks)
                issuer_results[key] = {"name": spec["name"], "kind": kind, **res, "count": len(res.get("items") or [])}
                if res.get("ok"):
                    for it in res.get("items") or []:
                        if it.get("url") and it["url"] not in seen_urls:
                            seen_urls.add(it["url"])
                            citations.append(Citation(url=it["url"], title=it.get("title") or spec["name"], source="macro_issuer.worldbank_okr", fetched_at=now))
                sections.append(f"## {spec['name']} (query={query!r}, {len(res.get('items') or [])} items)")
                for it in res.get("items") or []:
                    sections.append(f"- {it.get('title')} ({it.get('issued')}) — {it.get('url')}")
                    for f in it.get("files") or []:
                        sheet_info = f" | sheets({f['sheet_count']}): {', '.join(f['sheet_names'])}" if f.get("sheet_names") else ""
                        sections.append(f"  - [{f['artifact_role']}] {f['name']} ({f['size_bytes']} B){sheet_info}")
                sections.append("")
        except Exception as exc:
            issuer_results[key] = {"ok": False, "name": spec["name"], "kind": kind, "url": spec["url"], "count": 0, "items": [], "error": str(exc)}
            sections.append(f"## {spec['name']} (error: {exc})")
            sections.append("")

    any_ok = any(v.get("ok") for v in issuer_results.values())
    env = Envelope(
        ok=any_ok,
        source="recipe.macro_issuers",
        tier="tier1_free",
        fetched_at=now,
        cost_usd=0.0,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage="macro_issuers_direct",
        citations=citations,
        data={"issuers": issuer_results, "requested_issuers": requested, "query": query},
        markdown="\n".join(sections).strip(),
    ).finalize()
    return annotate_envelope_coverage(env)
