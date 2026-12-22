"""Hermes Agent WebSearchProvider backed by rgw (pure stdlib; zero venv coupling).

Invokes the installed ``rgw`` CLI as a subprocess so Hermes' own Python runtime
never needs rgw's extraction dependencies (trafilatura, markitdown, curl_cffi,
edgartools) installed into Hermes' venv.

Contracts match Hermes' ``agent.web_search_provider.WebSearchProvider`` ABC:
  - search  -> {"success": True, "data": {"web": [{"title", "url", "description", "position"}, ...]}}
  - extract -> [{"url", "title", "content", "raw_content", "metadata", ("error")}, ...]
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Iterable

try:  # Import succeeds when loaded inside Hermes Agent.
    from agent.web_search_provider import WebSearchProvider as _WebSearchProvider  # ty: ignore[import-not-found]  # Optional host API.
except Exception:  # pragma: no cover - keeps module testable outside Hermes.
    class _WebSearchProvider:  # type: ignore[no-redef]
        pass


def resolve_rgw_binary() -> str | None:
    """Locate the rgw executable with zero network calls."""
    env_bin = (os.environ.get("RGW_BIN") or "").strip()
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    candidates = [
        Path.home() / ".local" / "bin" / "rgw",
        Path.home() / "projects" / "research-gateway" / ".venv" / "bin" / "rgw",
    ]
    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("rgw")


def _parse_json_envelope(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        # Tolerate any leading diagnostic line before the JSON object.
        start = text.find("{")
        if start != -1:
            try:
                data = json.loads(text[start:])
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                return None
        return None


def _run_rgw(args: list[str], *, rgw_bin: str, timeout: float, env_overrides: dict[str, str] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    run_env = None
    if env_overrides:
        run_env = dict(os.environ)
        run_env.update(env_overrides)
    try:
        proc = subprocess.run(
            [rgw_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except subprocess.TimeoutExpired:
        return None, f"rgw timed out after {int(timeout)}s"
    except Exception as exc:
        return None, f"rgw execution error: {exc}"

    env = _parse_json_envelope(proc.stdout)
    if env is not None:
        return env, None
    stderr = (proc.stderr or proc.stdout or "").strip()[:400]
    return None, f"rgw exited {proc.returncode}: {stderr or 'no JSON output'}"


class RgwWebSearchProvider(_WebSearchProvider):
    """Hermes native web search + extract backend powered by rgw.

    - web_search: SQLite-cached, budget-capped auto routing (Exa Lite -> Serper -> SearXNG)
      with a per-process run_id so a single runaway session cannot overshoot $0.50/run.
    - web_extract: strictly $0 SSRF-hardened MarkItDown/Trafilatura/curl_cffi pipeline
      with hidden-DOM prompt-injection sanitization and SQLite WAL caching.
    """

    def __init__(
        self,
        *,
        rgw_bin: str | None = None,
        runner: Callable[..., tuple[dict[str, Any] | None, str | None]] = _run_rgw,
        search_timeout: float = 30.0,
        extract_timeout: float = 45.0,
        run_id: str | None = None,
    ) -> None:
        self._rgw_bin = rgw_bin
        self._runner = runner
        self._search_timeout = search_timeout
        self._extract_timeout = extract_timeout
        env_run_id = (os.environ.get("RGW_RUN_ID") or "").strip()
        self._run_id = run_id or env_run_id or f"hermes-{os.getpid()}"

    def _bin(self) -> str | None:
        return self._rgw_bin or resolve_rgw_binary()

    @property
    def name(self) -> str:
        return "rgw"

    @property
    def display_name(self) -> str:
        return "Research Gateway (rgw)"

    def is_available(self) -> bool:
        return self._bin() is not None

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        binary = self._bin()
        if not binary:
            return {"success": False, "error": "rgw binary not found (~/.local/bin/rgw)"}

        capped = min(max(int(limit or 5), 1), 20)
        args = [
            "search",
            query,
            "--limit",
            str(capped),
            "--run-id",
            self._run_id,
            "--format",
            "json",
        ]
        if os.environ.get("RGW_HERMES_ALLOW_PAID", "").lower() in {"1", "true", "yes"}:
            args.append("--allow-paid")
        env_overrides: dict[str, str] | None = None
        if not os.environ.get("RGW_RUN_CAP_USD"):
            hermes_cap = (os.environ.get("RGW_HERMES_RUN_CAP_USD") or "0.40").strip()
            if hermes_cap:
                env_overrides = {"RGW_RUN_CAP_USD": hermes_cap}
        if env_overrides and self._runner is _run_rgw:
            env, err = self._runner(args, rgw_bin=binary, timeout=self._search_timeout, env_overrides=env_overrides)
        else:
            env, err = self._runner(args, rgw_bin=binary, timeout=self._search_timeout)
        if err or env is None:
            return {"success": False, "error": err or "rgw search returned empty response"}
        if not env.get("ok"):
            return {"success": False, "error": str(env.get("error") or "rgw search failed")}

        data = env.get("data") or {}
        items = data.get("items") or []
        web = []
        for idx, item in enumerate(items[:capped], 1):
            url = str(item.get("url") or "")
            if not url:
                continue
            web.append(
                {
                    "title": str(item.get("title") or ""),
                    "url": url,
                    "description": str(item.get("snippet") or item.get("description") or ""),
                    "position": idx,
                }
            )
        return {
            "success": True,
            "data": {"web": web},
            "meta": {
                "engine": "rgw",
                "source": env.get("source"),
                "stage": env.get("stage"),
                "cached": bool(env.get("cached")),
                "cost_usd": float(env.get("cost_usd") or 0.0),
                "latency_ms": int(env.get("latency_ms") or 0),
                "degraded": bool(data.get("degraded")),
                "unresponsive_engines": data.get("unresponsive_engines") or [],
            },
        }

    def _extract_one(self, binary: str, url: str, max_chars: int) -> dict[str, Any]:
        args = ["read", url, "--max-chars", str(max_chars), "--format", "json"]
        env, err = self._runner(args, rgw_bin=binary, timeout=self._extract_timeout)
        if err or env is None:
            return {"url": url, "title": "", "content": "", "error": err or "rgw read failed"}
        if not env.get("ok"):
            return {"url": url, "title": "", "content": "", "error": str(env.get("error") or "rgw read failed")}

        data = env.get("data") or {}
        final_url = str(data.get("final_url") or url)
        title = str(data.get("title") or "")
        content = str(env.get("markdown") or "")
        thin = bool(data.get("thin_or_empty_warning"))
        if thin:
            content = f"[rgw: thin/empty extraction ({data.get('body_chars')} body chars) — likely login wall, bot wall or app shell; not the page's content]\n\n{content}"
        return {
            "url": final_url,
            "title": title,
            "content": content,
            "raw_content": content,
            "metadata": {
                "sourceURL": url,
                "final_url": final_url,
                "title": title,
                "stage": env.get("stage"),
                "cached": bool(env.get("cached")),
                "content_trust": env.get("content_trust", "external_untrusted"),
                "raw_artifact_path": env.get("raw_artifact_path"),
                "fetched_at": env.get("fetched_at"),
                "body_chars": data.get("body_chars"),
                "thin_or_empty_warning": thin,
                "truncated": bool(data.get("truncated")),
            },
        }

    def extract(self, urls: Iterable[str], **kwargs: Any) -> list[dict[str, Any]]:
        url_list = [str(u) for u in urls if u]
        if not url_list:
            return []
        binary = self._bin()
        if not binary:
            return [{"url": u, "title": "", "content": "", "error": "rgw binary not found"} for u in url_list]

        raw_max = kwargs.get("max_chars")
        max_chars = int(raw_max) if isinstance(raw_max, int) and raw_max >= 2000 else 24000

        if len(url_list) == 1:
            return [self._extract_one(binary, url_list[0], max_chars)]

        workers = min(4, len(url_list))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._extract_one, binary, u, max_chars) for u in url_list]
            return [f.result() for f in futures]

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": "Research Gateway (rgw)",
            "badge": "local-first · SSRF-hardened · budget-capped",
            "tag": "SQLite-cached, budget-capped Exa Lite/Serper/SearXNG search + $0 MarkItDown/Trafilatura/curl_cffi extract.",
            "env_vars": [
                {"key": "EXA_API_KEY", "prompt": "Optional Exa API key (primary search)", "url": "https://dashboard.exa.ai/api-keys"},
                {"key": "SERPER_API_KEY", "prompt": "Optional Serper API key (Google SERP fallback)", "url": "https://serper.dev/api-key"},
                {"key": "RGW_DAILY_CAP_USD", "prompt": "Daily spend cap in USD (default 2.00)", "url": ""},
            ],
        }
