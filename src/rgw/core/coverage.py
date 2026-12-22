"""Standardized coverage, availability, disposition, and route-audit metadata (Gateway Fix 5).

Every Envelope leaving Gateway carries a deterministic ``coverage`` dict that keeps:
  - actual backend vs requested adapter
  - disposition (run, empty, fallback, stale, missing_key, paid_rejected, rate_limited,
    locale_error, challenge_shell, blocked, not_found, identity_mismatch, param_error, error)
  - availability (complete, partial, empty, unavailable)
  - truncation / completeness flags
  - pagination (returned, total, total_relation, has_more)
  - scope (e.g. Polymarket top-100, eCFR partial, Bluesky actors vs posts)
  - applied dates (as_of vs latest, timespan_applied, issue_date, period_ending)

Also exposes ``compute_route_dispositions()`` so all 62 registered adapters receive an explicit
pre-execution disposition and paid/unknown-cost routes fail closed unless explicitly allowed.
"""
from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING, Any

from rgw.adapters.search_providers import load_env_key
from rgw.core.models import Envelope, SourceSpec

if TYPE_CHECKING:
    from rgw.core.ledger import SpendLedger

# Sources that require a key (at least one key in any tuple) vs optional keys.
_REQUIRED_KEY_GROUPS: dict[str, list[tuple[str, ...]]] = {
    "search.exa": [("EXA_API_KEY",)],
    "search.brave": [("BRAVE_API_KEY",)],
    "search.serper": [("SERPER_API_KEY",)],
    "x.tweet.search": [("TWITTERAPI_IO_KEY",)],
    "x.user.info": [("TWITTERAPI_IO_KEY",)],
    "x.tweet.thread": [("TWITTERAPI_IO_KEY",)],
    "x.article": [("TWITTERAPI_IO_KEY",)],
    "agentapigate.call": [("AGENTAPIGATE_API_KEY",)],
    "market.quotes": [("SCHWAB_TOKEN_FILE",), ("FINNHUB_API_KEY",), ("FMP_API_KEY",)],
}

_OPTIONAL_KEY_GROUPS: dict[str, list[tuple[str, ...]]] = {
    "research.openalex": [("OPENALEX_API_KEY",)],
    "macro.bls": [("BLS_API_KEY",)],
    "qa.stackexchange": [("STACKEXCHANGE_KEY",), ("STACKEXCHANGE_API_KEY",)],
    "social.reddit_search": [("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET")],
    "social.reddit_thread": [("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET")],
    "web.google_intel": [("GOOGLE_API_KEY",)],
    "gov.census_legal": [("CENSUS_API_KEY",), ("COURTLISTENER_API_KEY",), ("UK_COMPANIES_HOUSE_API_KEY",)],
    "health.fda_trials": [("OPENFDA_API_KEY",)],
    "crypto.coingecko": [("COINGECKO_API_KEY",)],
    "finance.regulators": [("OPENFIGI_API_KEY",)],
}

_LOCALE_MARKERS = (
    "not available in your country",
    "video unavailable",
    "no transcripts were found",
    "transcriptsdisabled",
    "subtitles are disabled",
    "locale",
    "geo-blocked",
    "region restricted",
)

_RATE_LIMIT_MARKERS = (
    "429",
    "rate limit",
    "rate-limit",
    "quota exhausted",
    "quota exceeded",
    "too many requests",
    "daily budget",
)

_CHALLENGE_MARKERS = (
    "anti-bot",
    "waf challenge",
    "cloudflare",
    "captcha",
    "consent/bot gate",
    "verify you are human",
)

_FALLBACK_STAGES = frozenset({
    "google_news_rss",
    "bsky_actors_and_feed",
    "arctic_shift_fallback",
    "pullpush_fallback",
    "arctic_shift_reddit",
    "curl_cffi_chrome",
    "curl_cffi_markitdown",
    "curl_cffi_native_markdown",
    "firecrawl_cloud",
})


def _has_key_group(group: tuple[str, ...]) -> bool:
    for var in group:
        val = load_env_key(var)
        if not val:
            return False
        if var == "SCHWAB_TOKEN_FILE" and not pathlib.Path(val).expanduser().is_file():
            return False
    return True


def _any_key_group_present(groups: list[tuple[str, ...]]) -> bool:
    return any(_has_key_group(g) for g in groups)


def _classify_error_disposition(env: Envelope) -> tuple[str, str]:
    stage = (env.stage or "").strip().lower()
    err = (env.error or "").strip()
    err_low = err.lower()
    data = env.data if isinstance(env.data, dict) else {}

    if stage == "budget_guard" or "allow_paid" in err_low or "budget" in stage:
        return "paid_rejected", err or "paid call rejected by budget/allow_paid guard"
    if stage in ("not_configured", "config_error") or "not configured" in err_low or "is required for" in err_low:
        return "missing_key", err or "required API key not configured"
    if stage in ("rate_limited", "quota_exceeded", "circuit_tripped_402") or data.get("status_code") == 429 or any(m in err_low for m in _RATE_LIMIT_MARKERS):
        return "rate_limited", err or "upstream rate limit or quota reached"
    if stage == "param_error":
        return "param_error", err or "invalid parameters"
    if stage == "not_found" or "http 404" in err_low or "not found" in err_low:
        return "not_found", err or "requested entity not found"
    if stage == "identity_mismatch":
        return "identity_mismatch", err or "returned identifier did not match requested identifier"
    if any(m in err_low for m in _LOCALE_MARKERS):
        return "locale_error", err or "content unavailable for requested locale/language"
    if any(m in err_low for m in _CHALLENGE_MARKERS):
        return "challenge_shell", err or "blocked by anti-bot/WAF challenge"
    if stage in ("ssrf_guard", "size_guard", "policy_blocked") or "403" in err_low or "forbidden" in err_low or "blocked" in err_low:
        return "blocked", err or f"blocked ({stage or 'upstream'})"
    return "error", err or "adapter execution failed"


def _extract_pagination(data: dict[str, Any]) -> dict[str, Any] | None:
    items = data.get("items")
    returned: int | None = None
    if isinstance(data.get("count"), int):
        returned = data["count"]
    elif isinstance(items, list):
        returned = len(items)
    total = data.get("total")
    if total is None:
        total = data.get("total_count")
    if total is None:
        total = data.get("total_results")
    total_rel = data.get("total_relation")
    has_more = data.get("has_more")
    if returned is None and total is None and has_more is None:
        return None
    if has_more is None and isinstance(returned, int) and isinstance(total, int):
        has_more = total > returned or total_rel == "gte"
    return {
        "returned": returned,
        "total": total,
        "total_relation": total_rel,
        "has_more": has_more,
    }


def _extract_applied_dates(data: dict[str, Any]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    for k in ("as_of", "issue_date", "period_ending", "start_date", "end_date", "timespan", "timespan_applied"):
        if k in data and data[k] is not None:
            out[k] = data[k]
    if "issue_date" in out or "as_of" in out:
        out["date_mode"] = "as_of"
    elif out:
        out["date_mode"] = "windowed"
    return out or None


def _extract_scope(env: Envelope, data: dict[str, Any]) -> dict[str, Any] | None:
    scope: dict[str, Any] = {}
    if isinstance(data.get("scope"), str) and data["scope"]:
        scope["description"] = data["scope"]
    if isinstance(data.get("filter_scope"), str) and data["filter_scope"]:
        scope["filter_scope"] = data["filter_scope"]
    if isinstance(data.get("relationship_scope"), str) and data["relationship_scope"]:
        scope["relationship_scope"] = data["relationship_scope"]
    if isinstance(data.get("coverage"), str) and data["coverage"]:
        scope["adapter_coverage"] = data["coverage"]
    if isinstance(data.get("completeness_note"), str) and data["completeness_note"]:
        scope["completeness_note"] = data["completeness_note"]
    if env.source == "social.bluesky" or ("actor_count" in data and "post_count" in data):
        scope["actor_count"] = data.get("actor_count")
        scope["post_count"] = data.get("post_count")
        if env.stage == "bsky_actors_and_feed":
            scope["actors_not_post_search"] = True
    if isinstance(data.get("readability_status"), str):
        scope["readability_status"] = data["readability_status"]
    return scope or None


def build_envelope_coverage(env: Envelope, *, spec: SourceSpec | None = None) -> dict[str, Any]:
    """Construct deterministic standardized coverage metadata for any Envelope."""
    data = env.data if isinstance(env.data, dict) else {}
    stage = (env.stage or "").strip()
    stage_low = stage.lower()

    fallback_reason = data.get("fallback_reason")
    xml_source = data.get("xml_source")
    fallback_used = bool(
        fallback_reason
        or stage_low in _FALLBACK_STAGES
        or "fallback" in stage_low
        or xml_source in ("pmc_cloud_s3", "europe_pmc")
    )

    actual_backend = (
        str(xml_source)
        if isinstance(xml_source, str) and xml_source
        else (stage or (spec.provider if spec else env.source))
    )
    if stage_low == "google_news_rss":
        actual_backend = "google_news_rss"
    elif stage_low == "gdelt_doc":
        actual_backend = "gdelt"
    elif isinstance(data.get("extraction_method"), str) and data["extraction_method"]:
        actual_backend = str(data["extraction_method"])

    truncated = bool(
        env.raw_artifact_path
        or data.get("truncated")
        or data.get("preview_truncated")
        or data.get("body_truncated")
        or data.get("markdown_preview_truncated")
        or data.get("coverage") == "truncated"
        or str(data.get("completeness_note") or "").startswith(("truncated", "index_only", "partial"))
    )

    pagination = _extract_pagination(data)
    applied_dates = _extract_applied_dates(data)
    scope = _extract_scope(env, data)

    if not env.ok:
        disp, reason = _classify_error_disposition(env)
        availability = "unavailable"
    else:
        quarantined = bool(data.get("quarantined"))
        challenge = bool(data.get("challenge_detected"))
        read_status = str(data.get("readability_status") or "")
        adapter_cov = str(data.get("coverage") or "")
        is_stale = bool(data.get("stale")) or stage_low == "stale"
        returned = pagination.get("returned") if isinstance(pagination, dict) else None
        is_empty = (returned == 0) or (adapter_cov == "covered_empty")

        if challenge or read_status in ("challenge_shell", "title_only_shell"):
            disp = "challenge_shell"
            availability = "unavailable"
            reason = str(data.get("quarantine_reason") or read_status or "http_200_shell_quarantined")
        elif is_stale:
            disp = "stale"
            availability = "partial"
            reason = str(data.get("stale_reason") or "stale_snapshot")
        elif fallback_used:
            disp = "fallback"
            availability = "empty" if is_empty else "partial"
            reason = str(fallback_reason or f"fallback_backend:{actual_backend}")
        elif is_empty:
            disp = "empty"
            availability = "empty"
            reason = "covered_empty" if adapter_cov == "covered_empty" else "zero_matching_records"
        else:
            disp = "run"
            is_partial = bool(
                truncated
                or quarantined
                or adapter_cov in ("partial", "first_page")
                or data.get("thin_or_empty_warning")
                or data.get("full_text_status") in ("unavailable_not_in_pmc", "restricted_publisher_xml")
                or (isinstance(pagination, dict) and pagination.get("has_more") is True)
                or data.get("timespan_applied") is False
            )
            availability = "partial" if is_partial else "complete"
            reason = "ok"

    cov: dict[str, Any] = {
        "disposition": disp,
        "availability": availability,
        "reason": reason,
        "actual_backend": actual_backend,
        "fallback_used": fallback_used,
        "truncated": truncated,
        "cached": env.cached,
        "tier": env.tier,
        "cost_usd": env.cost_usd,
    }
    if pagination is not None:
        cov["pagination"] = pagination
    if scope is not None:
        cov["scope"] = scope
    if applied_dates is not None:
        cov["applied_dates"] = applied_dates
    if env.source.startswith("recipe.") and isinstance(data.get("steps"), dict):
        step_cov: dict[str, Any] = {}
        for k, v in data["steps"].items():
            if isinstance(v, dict) and isinstance(v.get("coverage"), dict):
                step_cov[k] = v["coverage"]
        if step_cov:
            cov["steps"] = step_cov
            if any(sc.get("fallback_used") for sc in step_cov.values()):
                cov["fallback_used"] = True
    return cov


def annotate_envelope_coverage(env: Envelope, *, spec: SourceSpec | None = None) -> Envelope:
    """Attach standardized coverage metadata without mutating existing data payload."""
    cov = build_envelope_coverage(env, spec=spec)
    return env.model_copy(update={"coverage": cov})


def compute_route_dispositions(
    sources: dict[str, SourceSpec],
    *,
    ledger: "SpendLedger | None" = None,
    allow_paid: bool = False,
) -> list[dict[str, Any]]:
    """Account for every registered adapter with an explicit pre-run disposition ($0 fail-closed)."""
    rows: list[dict[str, Any]] = []
    for sid, spec in sources.items():
        circ_open = False
        circ_reason = ""
        if ledger is not None:
            circ_open, circ_reason = ledger.is_circuit_open(spec.provider)

        req_groups = _REQUIRED_KEY_GROUPS.get(sid)
        opt_groups = _OPTIONAL_KEY_GROUPS.get(sid)
        req_ok = True if not req_groups else _any_key_group_present(req_groups)
        opt_present = False if not opt_groups else _any_key_group_present(opt_groups)

        unknown_cost = spec.estimated_cost_usd is None or spec.estimated_cost_usd < 0
        is_paid = spec.tier != "tier1_free" or (spec.estimated_cost_usd or 0.0) > 0.0

        if unknown_cost:
            disposition = "paid_rejected"
            reason = "unknown_or_negative_cost_rejected"
        elif is_paid and not allow_paid:
            disposition = "paid_disabled"
            reason = f"tier={spec.tier}, est_usd={spec.estimated_cost_usd}; requires --allow-paid"
        elif circ_open:
            disposition = "blocked"
            reason = f"circuit_open: {circ_reason}"
        elif not req_ok:
            disposition = "missing_key"
            needed = " OR ".join("+".join(g) for g in (req_groups or []))
            reason = f"missing required key ({needed})"
        else:
            disposition = "eligible"
            if opt_groups and not opt_present:
                reason = "ok_anonymous_optional_key_unset"
            else:
                reason = "ok"

        rows.append({
            "id": sid,
            "pack": spec.pack,
            "provider": spec.provider,
            "tier": spec.tier,
            "estimated_cost_usd": spec.estimated_cost_usd,
            "disposition": disposition,
            "reason": reason,
            "optional_key_present": opt_present if opt_groups else None,
        })
    return rows
