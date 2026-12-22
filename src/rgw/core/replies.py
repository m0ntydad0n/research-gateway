"""Validate upstream JSON before interpreting a missing result as an empty search."""
from typing import Any
from urllib.parse import urlsplit

import httpx


def is_html_response(resp: httpx.Response) -> bool:
    """HTTP-200 HTML trap: error/consent pages served where JSON/CSV/XML was expected (shared by tier-1 adapters)."""
    ctype = (resp.headers.get("content-type") or "").lower()
    head = (resp.text or "").lstrip()[:200].lower()
    return "html" in ctype or head.startswith("<!doctype html") or head.startswith("<html")


def _object(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("error") or raw.get("errors"):
        raise ValueError(f"{label} returned an invalid response object")
    return raw


def parse_json_safe(resp: httpx.Response, label: str) -> dict[str, Any]:
    if is_html_response(resp):
        raise ValueError(f"{label} returned HTML instead of JSON (HTTP {resp.status_code})")
    return _object(resp.json(), label)


def records(raw: object, key: str, required: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """An explicit [] is valid; missing or malformed records are not."""
    rows = _object(raw, key).get(key)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or any(row.get(k) in (None, "") for k in required)
        for row in rows
    ):
        raise ValueError(f"Invalid or missing {key} records")
    return rows


def web_link(*values: object) -> str:
    """Accept a usable locator, not the string representation of a missing field."""
    for value in values:
        if not isinstance(value, str) or any(c.isspace() for c in value.strip()):
            continue
        try:
            parsed = urlsplit(value.strip())
            if parsed.scheme in ("http", "https") and parsed.hostname:
                return value.strip()
        except ValueError:
            continue
    return ""


class SearchPage:
    """For independent search hits only. Atomic datasets still use strict records()."""

    def __init__(self, raw: object, key: str, limit: int, *, total: object = None, more: bool = False):
        obj = _object(raw, key)
        if obj.get("error") is not None:
            raise ValueError(f"Unexpected error field in {key} response")
        rows = obj.get(key)
        if not isinstance(rows, list) or limit < 1:
            raise ValueError(f"Missing {key} list or invalid limit")
        self.total = total if type(total) is int and total >= len(rows) else None
        self.invalid_total = total is not None and self.total is None
        if not rows and (self.invalid_total or self.total or more):
            raise ValueError(f"Inconsistent empty {key} page")
        self.received = len(rows)
        self.examined = min(limit, len(rows))
        self.more = more or self.examined < (self.total or self.received)
        self.rows = [row for row in rows[:limit] if isinstance(row, dict)]
        self.missing_labels = 0

    def label(self, name: object, locator: str) -> str:
        if isinstance(name, str) and name.strip():
            return name.strip()
        if locator:
            self.missing_labels += 1
            return "[untitled]"
        return ""

    def summary(self, items: list, lines: list[str]) -> dict[str, Any]:
        """Expose omissions in both the returned data and the human-readable preview."""
        if self.received and not items:
            raise ValueError("No usable records in the requested page; match count unknown")
        skipped = self.examined - len(items)
        output: dict[str, Any] = {"count": len(items), "items": items}
        if self.total is not None:
            output["total"] = self.total
        if skipped or self.missing_labels or self.more or self.invalid_total:
            output.update(coverage="partial", skipped_records=skipped, missing_labels=self.missing_labels,
                          has_more=self.more if self.total is not None or self.more else None)
            of = self.total if self.total is not None else f"{self.received} received"
            suffix = " Inconsistent total; total unknown." if self.invalid_total else ""
            if self.more:
                suffix += " More records available."
            lines.insert(1, f"Partial: showing {len(items)} of {of}; skipped {skipped} invalid, "
                            f"{self.missing_labels} missing labels.{suffix}")
        return output
