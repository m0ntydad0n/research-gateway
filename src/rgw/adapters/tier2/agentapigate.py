"""Optional Tier 2 pluggable fallback for long-tail anti-bot endpoints via AgentAPIGate.

Cleanly disabled unless AGENTAPIGATE_API_KEY is configured and --allow-paid is passed.
Uses ?format=md and X-AAG-Max-Cost ceiling; trips circuit on HTTP 402.
"""
from __future__ import annotations

import math
import time
from typing import Any

import httpx

from rgw.adapters.search_providers import PaymentRequiredError, load_env_key
from rgw.core.models import Envelope, estimate_tokens, sha256_text, utc_now_iso
from rgw.core.sanitizer import redact_secrets, sanitize_text

BASE = "https://api.agentapigate.ai"


def agentapigate_call(
    endpoint_path: str,
    params: dict[str, Any] | None = None,
    max_cost_usd: float = 0.01,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> Envelope:
    t0 = time.monotonic()
    key = api_key or load_env_key("AGENTAPIGATE_API_KEY")
    if not key:
        return Envelope(ok=False, source="agentapigate.call", tier="tier2_paid", error="AGENTAPIGATE_API_KEY not configured").finalize()
    path = "/" + endpoint_path.strip().lstrip("/")
    if not path.startswith("/v1/"):
        path = "/v1" + path
    q = dict(params or {})
    q.setdefault("format", "md")
    try:
        c = client or httpx.Client(timeout=30.0)
        try:
            r = c.get(
                f"{BASE}{path}",
                params=q,
                headers={"Authorization": f"Bearer {key}", "X-AAG-Max-Cost": f"{max_cost_usd:.4f}"},
            )
        finally:
            if client is None:
                c.close()
        if r.status_code == 402:
            raise PaymentRequiredError("AgentAPIGate HTTP 402: insufficient balance")
        r.raise_for_status()
        raw = r.json()
        meta = raw.get("meta") or {}
        reported_cost = meta.get("cost_usd")
        if reported_cost is None or isinstance(reported_cost, bool):
            raise ValueError("Missing or invalid billing metadata; reservation retained")
        cost = float(reported_cost)
        if not math.isfinite(cost) or cost < 0:
            raise ValueError("Invalid billing metadata; reservation retained")
        data = raw.get("data") or {}
        md_raw = data.get("markdown") if isinstance(data, dict) else None
        md, inv = sanitize_text(str(md_raw or data)[:24000])
        now = utc_now_iso()
        return Envelope(
            ok=bool(raw.get("ok", True)),
            source="agentapigate.call",
            tier="tier2_paid",
            fetched_at=now,
            content_hash=sha256_text(md),
            cost_usd=cost,
            tokens_est=estimate_tokens(md),
            latency_ms=int((time.monotonic() - t0) * 1000),
            stage=f"aag:{path}",
            sanitizer_stats={"invisible_chars_removed": inv},
            data={"endpoint_path": path, "meta": meta, "data": data},
            markdown=md,
        ).finalize()
    except PaymentRequiredError:
        raise
    except Exception as exc:
        return Envelope(ok=False, source="agentapigate.call", tier="tier2_paid", latency_ms=int((time.monotonic() - t0) * 1000), error=redact_secrets(str(exc), [key])).finalize()
