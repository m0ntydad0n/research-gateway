from __future__ import annotations

import datetime
import hashlib
import json
import time
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


class Citation(BaseModel):
    url: str
    title: str = ""
    fetched_at: str = Field(default_factory=utc_now_iso)
    snippet: str = ""
    source_tier: str | None = None


class Envelope(BaseModel):
    ok: bool
    source: str
    tier: Literal["tier1_free", "tier2_paid"] = "tier1_free"
    source_tier: str | None = None
    fetched_at: str = Field(default_factory=utc_now_iso)
    cached: bool = False
    content_hash: str = ""
    content_trust: Literal["external_untrusted"] = "external_untrusted"
    cost_usd: float = 0.0
    tokens_est: int = 0
    latency_ms: int = 0
    stage: str | None = None
    raw_artifact_path: str | None = None
    sanitizer_stats: dict[str, int] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    citations: list[Citation] = Field(default_factory=list)
    data: Any = None
    markdown: str | None = None
    error: str | None = None

    @classmethod
    def success(cls, source: str, stage: str, *, started: float, fetched_at: str,
                citations: list[Citation], data: dict[str, Any], markdown: str) -> "Envelope":
        """Build an ordinary free result. The caller sanitizes before finalizing."""
        return cls(ok=True, source=source, stage=stage, fetched_at=fetched_at,
                   latency_ms=int((time.monotonic() - started) * 1000),
                   citations=citations, data=data, markdown=markdown)

    def finalize(self) -> "Envelope":
        payload = self.markdown if self.markdown is not None else json.dumps(self.data, sort_keys=True, default=str)
        if not self.content_hash and payload:
            self.content_hash = sha256_text(payload)
        if self.tokens_est == 0 and payload:
            self.tokens_est = estimate_tokens(payload)
        return self


class SourceSpec(BaseModel):
    id: str
    pack: str
    tier: Literal["tier1_free", "tier2_paid"]
    provider: str
    summary: str
    estimated_cost_usd: float = 0.0
    default_ttl_s: int = 3600
    params_schema: dict[str, Any] = Field(default_factory=dict)


class Quote(BaseModel):
    source: str
    tier: Literal["tier1_free", "tier2_paid"]
    provider: str
    calls: int = 1
    estimated_cost_usd: float
    cache_ttl_s: int
    circuit_open: bool = False
    notes: str = ""
