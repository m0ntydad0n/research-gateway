"""Multi-stage SSRF-hardened URL-to-Markdown extraction ladder.

Stages:
  1a. http_markitdown  — DNS-pinned fetch -> MarkItDown (PDF/Office docs)
  1b. http_trafilatura — DNS-pinned fetch -> Sanitizer -> Trafilatura Markdown (HTML)
  2.  curl_cffi_chrome — Per-hop SSRF-validated Chrome TLS impersonation (on 403/429/WAF)
  3.  firecrawl_cloud  — Opt-in Tier 2 fallback (requires allow_paid + FIRECRAWL_API_KEY)
"""
from __future__ import annotations

import hashlib
import pathlib
import tempfile
import time
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt, requests as cffi_requests

from rgw.adapters.search_providers import PaymentRequiredError, failure_stage, load_env_key
from rgw.core.cache import CacheStore
from rgw.core.models import Citation, Envelope, sha256_text, utc_now_iso
from rgw.core.sanitizer import redact_secrets, sanitize_html, sanitize_markdown, sanitize_text
from rgw.core.ssrf import (DEFAULT_MAX_BYTES, MAX_REDIRECTS, SSRFBlockedError, ResponseTooLargeError,
                           resolve_and_validate, safe_fetch, validate_url_syntax)

STAGE1_ACCEPT_HEADER = "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.8, */*;q=0.5"

DOC_EXTENSIONS = (".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".doc")
DOC_CONTENT_TYPES = (
    "application/pdf",
    "application/vnd.openxmlformats-officedocument",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
)

WAF_MARKERS = (
    "just a moment...",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "access denied",
    "cf-browser-verification",
    "verify you are human",
    "please turn javascript on and reload",
    "are you a robot",
    "bot protection",
    "ddos-guard",
)

JS_SHELL_MARKERS = (
    "enable javascript to run this app",
    "javascript is disabled in this browser",
    "you need to enable javascript",
    "before you continue to youtube",
    "sign in to confirm you’re not a bot",
    "sign in to confirm you're not a bot",
)


def _is_document(url: str, content_type: str) -> bool:
    ct = (content_type or "").lower()
    if any(t in ct for t in DOC_CONTENT_TYPES):
        return True
    path = urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in DOC_EXTENSIONS)


def _looks_like_waf_or_empty(text: str, status_code: int) -> bool:
    if status_code in (403, 429, 503):
        return True
    low = (text or "").lower()
    if len(low.strip()) < 120 and any(m in low for m in WAF_MARKERS):
        return True
    return False


def _assess_readability(title: str, markdown: str, *, is_document: bool = False) -> dict[str, object]:
    """Separate extraction success from readability/shell quarantine (flags 200 challenge/title shells)."""
    body = (markdown or "").strip()
    low = body.lower()
    title_low = (title or "").strip().lower()
    if len(body) < 2500 and any(m in low for m in WAF_MARKERS):
        return {
            "readability_status": "challenge_shell",
            "challenge_detected": True,
            "quarantined": True,
            "quarantine_reason": "http_200_waf_or_bot_challenge_shell",
        }
    if len(body) < 1500 and any(m in low for m in JS_SHELL_MARKERS):
        return {
            "readability_status": "challenge_shell",
            "challenge_detected": True,
            "quarantined": True,
            "quarantine_reason": "http_200_js_or_consent_shell",
        }
    if not is_document and title_low and len(body) < 300:
        body_norm = " ".join(low.split())
        title_norm = " ".join(title_low.split())
        if not body_norm or body_norm == title_norm or (title_norm in body_norm and len(body_norm) - len(title_norm) < 40):
            return {
                "readability_status": "title_only_shell",
                "challenge_detected": False,
                "quarantined": True,
                "quarantine_reason": "http_200_title_only_shell",
            }
    if len(body) < 200:
        return {
            "readability_status": "thin_shell",
            "challenge_detected": False,
            "quarantined": False,
            "quarantine_reason": "thin_body_under_200_chars",
        }
    return {
        "readability_status": "binary_document" if is_document else "readable",
        "challenge_detected": False,
        "quarantined": False,
        "quarantine_reason": None,
    }


def _extract_document_markdown(content: bytes, url: str, content_type: str) -> tuple[str, str]:
    from markitdown import MarkItDown

    suffix = pathlib.Path(urlparse(url).path).suffix.lower()
    if not suffix:
        suffix = ".pdf" if "pdf" in (content_type or "").lower() else ".bin"
    md = MarkItDown()
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(content)
        tmp.flush()
        result = md.convert(tmp.name)
    title = getattr(result, "title", None) or pathlib.Path(urlparse(url).path).name or url
    body = getattr(result, "text_content", None) or str(result)
    return title, body


def _extract_html_markdown(html: str, url: str) -> tuple[str, str, dict[str, int]]:
    cleaned_html, stats = sanitize_html(html)
    soup = BeautifulSoup(cleaned_html, "html.parser")
    title = (soup.title.get_text(strip=True) if soup.title else "") or url

    extracted = trafilatura.extract(
        cleaned_html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_comments=False,
        deduplicate=True,
    )
    if not extracted or len(extracted.strip()) < 40:
        # Lightweight fallback for minimal/non-article pages (e.g. example.com, short docs)
        lines = [ln.strip() for ln in soup.get_text(separator="\n").splitlines() if ln.strip()]
        extracted = "\n\n".join(lines)

    cleaned_md, extra_inv = sanitize_text(extracted or "")
    stats["invisible_chars_removed"] = stats.get("invisible_chars_removed", 0) + extra_inv
    title_clean, _ = sanitize_text(title)
    return title_clean, cleaned_md.strip(), stats


def _curl_cffi_safe_fetch(url: str, timeout: float = 20.0, max_bytes: int = DEFAULT_MAX_BYTES) -> tuple[str, int, dict[str, str], bytes]:
    """Chrome TLS impersonation with manual per-hop SSRF validation + IP pinning via curl resolve."""
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        scheme, host, port = validate_url_syntax(current)
        ips = resolve_and_validate(host, port)
        pinned_ip = ips[0]
        # Pin IP at libcurl layer using curl_options CURLOPT_RESOLVE
        resolve_entry = f"{host}:{port}:{pinned_ip}"
        body_buffer = bytearray()
        too_large = False
        def receive(chunk):
            nonlocal too_large
            if len(body_buffer) + len(chunk) > max_bytes:
                too_large = True
                raise ResponseTooLargeError(f"Response exceeded max_bytes ({max_bytes})")
            body_buffer.extend(chunk)
            return len(chunk)
        try:
            with cffi_requests.Session(
                trust_env=False,
                curl_options={CurlOpt.RESOLVE: [resolve_entry], CurlOpt.PROXY: b""},
            ) as session:
                resp = session.get(
                    current,
                    impersonate="chrome",
                    allow_redirects=False,
                    timeout=timeout,
                    content_callback=receive,
                )
        except Exception:
            if too_large:
                raise ResponseTooLargeError(f"Response exceeded max_bytes ({max_bytes})")
            raise
        if too_large:
            raise ResponseTooLargeError(f"Response exceeded max_bytes ({max_bytes})")
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        if resp.status_code in (301, 302, 303, 307, 308) and "location" in hdrs:
            if hop >= MAX_REDIRECTS:
                raise SSRFBlockedError(f"Exceeded max redirects ({MAX_REDIRECTS})")
            current = urljoin(current, hdrs["location"])
            continue
        return current, resp.status_code, hdrs, bytes(body_buffer)
    raise SSRFBlockedError(f"Exceeded max redirects ({MAX_REDIRECTS})")


def _firecrawl_cloud_extract(url: str, api_key: str, timeout: float = 30.0) -> tuple[str, str]:
    # Still enforce SSRF check on target URL before handing to external cloud scraper
    _, host, port = validate_url_syntax(url)
    resolve_and_validate(host, port)
    resp = httpx.post(
        "https://api.firecrawl.dev/v1/scrape",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"url": url, "formats": ["markdown"], "onlyMainContent": True},
        timeout=timeout,
    )
    if resp.status_code == 402:
        raise PaymentRequiredError("Firecrawl HTTP 402: insufficient credits")
    resp.raise_for_status()
    payload = resp.json().get("data", {})
    title = (payload.get("metadata") or {}).get("title") or url
    md = payload.get("markdown") or ""
    md_clean, _ = sanitize_text(md)
    return title, md_clean


def _is_native_markdown(content_type: str, text: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("text/markdown", "text/x-markdown", "application/markdown"):
        return True
    if ct == "text/plain":
        prefix = (text or "").lstrip()[:64].lower()
        if prefix and not prefix.startswith(("<!doctype", "<html", "<?xml", "<head", "<body")):
            return True
    return False


def _extract_native_markdown(raw_md: str, url: str) -> tuple[str, str, dict[str, int]]:
    cleaned_md, stats = sanitize_markdown(raw_md)
    title = url
    # Extract title from YAML frontmatter (title: ...) or first H1 heading
    lines = cleaned_md.splitlines()
    if lines and lines[0].strip() == "---":
        for ln in lines[1:30]:
            s = ln.strip()
            if s == "---":
                break
            if s.lower().startswith("title:"):
                cand = s.split(":", 1)[1].strip().strip('"\' ')
                if cand:
                    title = cand
                    break
    if title == url:
        for ln in lines[:40]:
            s = ln.strip()
            if s.startswith("# "):
                cand = s[2:].strip()
                if cand:
                    title = cand
                    break
    title_clean, _ = sanitize_text(title)
    return title_clean, cleaned_md.strip(), stats


def extract_url(
    url: str,
    *,
    cache: CacheStore | None = None,
    max_chars: int = 24_000,
    allow_paid_fallback: bool = False,
    firecrawl_api_key: str | None = None,
    timeout: float = 20.0,
    force_artifact: bool = False,
) -> Envelope:
    t0 = time.monotonic()
    stage = "http_trafilatura"
    sanitizer_stats: dict[str, int] = {}
    final_url = url
    title = url
    markdown = ""
    tier = "tier1_free"
    cost_usd = 0.0
    extra_meta: dict[str, str] = {}
    raw_sha256: str | None = None
    raw_bytes_len: int | None = None
    is_doc_extracted = False

    try:
        resp = None
        try:
            resp = safe_fetch(url, headers={"Accept": STAGE1_ACCEPT_HEADER}, timeout=timeout)
        except (SSRFBlockedError, ResponseTooLargeError):
            raise
        except Exception:
            pass  # Stage 1 transport/TLS failure: escalate to Stage 2 below

        if resp is not None:
            final_url = resp.url
            ct = resp.headers.get("content-type", "")
            if resp.headers.get("content-signal"):
                extra_meta["content_signal"] = resp.headers["content-signal"]
            if resp.headers.get("x-markdown-tokens"):
                extra_meta["x_markdown_tokens"] = resp.headers["x-markdown-tokens"]
        else:
            ct = ""

        if resp is not None and resp.status_code == 200 and _is_document(final_url, ct):
            stage = "http_markitdown"
            is_doc_extracted = True
            raw_sha256 = hashlib.sha256(resp.content).hexdigest()
            raw_bytes_len = len(resp.content)
            title, raw_md = _extract_document_markdown(resp.content, final_url, ct)
            markdown, inv = sanitize_text(raw_md)
            sanitizer_stats = {"invisible_chars_removed": inv}
        elif resp is not None and resp.status_code == 200 and _is_native_markdown(ct, resp.text) and not _looks_like_waf_or_empty(resp.text, resp.status_code):
            stage = "http_native_markdown"
            raw_sha256 = hashlib.sha256(resp.content).hexdigest()
            raw_bytes_len = len(resp.content)
            title, markdown, sanitizer_stats = _extract_native_markdown(resp.text, final_url)
        elif resp is not None and resp.status_code == 200 and not _looks_like_waf_or_empty(resp.text, resp.status_code):
            stage = "http_trafilatura"
            raw_sha256 = hashlib.sha256(resp.content).hexdigest()
            raw_bytes_len = len(resp.content)
            title, markdown, sanitizer_stats = _extract_html_markdown(resp.text, final_url)
        else:
            # Escalate to Stage 2: Chrome TLS impersonation (handles 403/429/WAF AND Stage 1 SSL/TLS quirks)
            stage = "curl_cffi_chrome"
            final_url, st2, hdrs2, body2 = _curl_cffi_safe_fetch(url, timeout=timeout)
            ct2 = hdrs2.get("content-type", "")
            raw_sha256 = hashlib.sha256(body2).hexdigest()
            raw_bytes_len = len(body2)
            if st2 == 200 and _is_document(final_url, ct2):
                stage = "curl_cffi_markitdown"
                is_doc_extracted = True
                title, raw_md = _extract_document_markdown(body2, final_url, ct2)
                markdown, inv = sanitize_text(raw_md)
                sanitizer_stats = {"invisible_chars_removed": inv}
            elif st2 == 200:
                text2 = body2.decode("utf-8", errors="replace")
                if _looks_like_waf_or_empty(text2, st2):
                    raise RuntimeError(f"Blocked by anti-bot/WAF challenge (status={st2})")
                if _is_native_markdown(ct2, text2):
                    stage = "curl_cffi_native_markdown"
                    title, markdown, sanitizer_stats = _extract_native_markdown(text2, final_url)
                else:
                    title, markdown, sanitizer_stats = _extract_html_markdown(text2, final_url)
            else:
                raise RuntimeError(f"Upstream returned HTTP {st2}")

    except ResponseTooLargeError as exc:
        return Envelope(ok=False, source="web.read", stage="size_guard", error=str(exc)).finalize()
    except SSRFBlockedError as exc:
        return Envelope(
            ok=False,
            source="web.read",
            tier="tier1_free",
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage="ssrf_guard",
            error=str(exc),
        ).finalize()
    except Exception as exc:
        # Optional Stage 3: Firecrawl Cloud fallback (only if explicitly authorized)
        fc_key = firecrawl_api_key or load_env_key("FIRECRAWL_API_KEY")
        if allow_paid_fallback and fc_key:
            try:
                stage = "firecrawl_cloud"
                tier = "tier2_paid"
                cost_usd = 0.005
                title, markdown = _firecrawl_cloud_extract(url, fc_key)
            except PaymentRequiredError:
                raise
            except Exception as fc_exc:
                return Envelope(
                    ok=False,
                    source="web.read",
                    tier=tier,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stage=failure_stage(fc_exc, stage),
                    error=redact_secrets(f"Extraction failed: {exc}; Firecrawl fallback failed: {fc_exc}", [fc_key]),
                ).finalize()
        else:
            return Envelope(
                ok=False,
                source="web.read",
                tier="tier1_free",
                latency_ms=int((time.monotonic() - t0) * 1000),
                stage=stage,
                error=redact_secrets(str(exc)),
            ).finalize()

    full_md = f"# {title}\n\nSource: {final_url}\n\n{markdown}".strip()
    artifact_path = None
    returned_md = full_md
    if cache is not None and (len(full_md) > max_chars or force_artifact):
        artifact_path = cache.write_artifact(full_md, suffix=".md", prefix="read")
    if len(full_md) > max_chars:
        if artifact_path:
            returned_md = full_md[:max_chars] + f"\n\n[... truncated at {max_chars} chars; full text at {artifact_path}]"
        else:
            returned_md = full_md[:max_chars] + f"\n\n[... truncated at {max_chars} chars]"

    snippet = " ".join(markdown.split())[:240]
    body_chars = len(markdown.strip())
    readability = _assess_readability(title, markdown, is_document=is_doc_extracted)
    thin_warning = body_chars < 200 or bool(readability["quarantined"])
    preview_truncated = len(full_md) > max_chars
    data_payload: dict[str, object] = {
        "url": final_url,
        "requested_url": url,
        "final_url": final_url,
        "title": title,
        "chars": len(full_md),
        "body_chars": body_chars,
        "raw_bytes": raw_bytes_len,
        "raw_sha256": raw_sha256,
        "extraction_method": stage,
        "readability_status": readability["readability_status"],
        "challenge_detected": readability["challenge_detected"],
        "quarantined": readability["quarantined"],
        "quarantine_reason": readability["quarantine_reason"],
        "reuse_rights": {
            "content_signal": extra_meta.get("content_signal"),
            "license_url": None,
            "license_restriction": "unknown_web_page",
        },
        "thin_or_empty_warning": thin_warning,
        "truncated": preview_truncated,
        "preview_truncated": preview_truncated,
    }
    data_payload.update(extra_meta)
    return Envelope(
        ok=True,
        source="web.read",
        tier=tier,
        fetched_at=utc_now_iso(),
        cached=False,
        content_hash=sha256_text(full_md),  # hash of the full text (= artifact), not the returned view
        cost_usd=cost_usd,
        latency_ms=int((time.monotonic() - t0) * 1000),
        stage=stage,
        raw_artifact_path=artifact_path,
        sanitizer_stats=sanitizer_stats,
        citations=[Citation(url=final_url, title=title, snippet=snippet)],
        data=data_payload,
        markdown=returned_md,
    ).finalize()
