"""Opt-in Hermes integration; provider source path is explicitly configured."""
import importlib.util
import os
from pathlib import Path


def register(ctx):
    configured = os.environ.get("RGW_HERMES_PROVIDER", "").strip()
    if not configured:
        raise RuntimeError("Set RGW_HERMES_PROVIDER to the installed rgw/server/hermes_provider.py")
    path = Path(configured).expanduser().resolve()
    spec = importlib.util.spec_from_file_location("rgw_hermes_provider", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load provider at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx.register_web_search_provider(module.RgwWebSearchProvider())
