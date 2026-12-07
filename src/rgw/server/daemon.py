"""Read-only local HTTP daemon bound strictly to 127.0.0.1:8787."""
from __future__ import annotations

import json
import os
import secrets
from urllib.parse import urlsplit
from fastapi.responses import JSONResponse
from fastapi import FastAPI, HTTPException, Query, Request
import uvicorn

from rgw.core.router import DEFAULT_COMPACT_MAX_CHARS, Gateway

app = FastAPI(title="rgw — Research Gateway (Read-Only)", version="0.2.0")
_gw: Gateway | None = None


@app.middleware("http")
async def local_only(request: Request, call_next):
    host = urlsplit("http://" + request.headers.get("host", "")).hostname
    # API clients only: browser-origin calls cannot authorize paid operations.
    if host not in {"127.0.0.1", "localhost", "::1", "testserver"} or request.headers.get("origin") or request.headers.get("sec-fetch-site"):
        return JSONResponse({"ok": False, "error": "Local API clients only; browser origins are refused"}, status_code=403)
    executes = request.url.path in {"/v1/read", "/v1/search"} or request.url.path.startswith(("/v1/call/", "/v1/recipe/"))
    if executes:
        token = os.environ.get("RGW_DAEMON_TOKEN", "")
        supplied = request.headers.get("authorization", "")
        if not token or not secrets.compare_digest(supplied, "Bearer " + token):
            return JSONResponse({"ok": False, "error": "Execution requires configured RGW_DAEMON_TOKEN and Bearer authorization"}, status_code=403)
    return await call_next(request)


def _get_gw() -> Gateway:
    global _gw
    if _gw is None:
        _gw = Gateway(daemon_url="")
    return _gw


@app.get("/health")
def health():
    return {"ok": True, "service": "rgw", "mode": "read_only", "sources": len(_get_gw().list_sources())}


@app.get("/v1/sources")
def sources():
    return [s.model_dump() for s in _get_gw().list_sources()]


@app.get("/v1/discover")
def discover(q: str = "", pack: str = ""):
    return [s.model_dump() for s in _get_gw().discover(query=q, pack=pack)]


@app.get("/v1/recipes")
def recipes():
    return _get_gw().list_recipes()


@app.get("/v1/quote")
def quote(source: str, calls: int = Query(1, ge=1, le=10000)):
    try:
        return _get_gw().quote(source, calls=calls).model_dump()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/v1/search")
def search(
    q: str,
    provider: str = "auto",
    run_id: str | None = None,
    limit: int = Query(10, ge=1, le=30),
    categories: str = "general",
    time_range: str = "",
    no_cache: bool = False,
    allow_paid: bool = False,
):
    return _get_gw().search(
        q,
        run_id=run_id,
        provider=provider,
        limit=limit,
        categories=categories,
        time_range=time_range or None,
        no_cache=no_cache,
        allow_paid=allow_paid,
    ).model_dump()


@app.get("/v1/read")
def read(
    url: str,
    run_id: str | None = None,
    max_chars: int = Query(24000, ge=500, le=200000),
    no_cache: bool = False,
    allow_paid: bool = False,
):
    return _get_gw().read(url, max_chars=max_chars, no_cache=no_cache, allow_paid=allow_paid, run_id=run_id).model_dump()


def _request_params(request: Request, *, call: bool = False) -> dict:
    reserved = {"allow_paid", "no_cache", "params_json", "run_id"}
    if call:
        reserved.add("max_chars")
    params = {k: v for k, v in request.query_params.items() if k not in reserved}
    if request.query_params.get("params_json"):
        try:
            decoded = json.loads(request.query_params["params_json"])
            if not isinstance(decoded, dict):
                raise ValueError("params_json must be an object")
            params.update(decoded)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return params


@app.get("/v1/call/{source_id}")
def call_source(
    source_id: str,
    request: Request,
    allow_paid: bool = False,
    no_cache: bool = False,
    max_chars: int = Query(DEFAULT_COMPACT_MAX_CHARS, ge=500, le=200000),
    params_json: str = "",
    run_id: str | None = None,
):
    params = _request_params(request, call=True)
    return _get_gw().call(source_id, params, allow_paid=allow_paid, no_cache=no_cache, max_chars=max_chars, run_id=run_id).model_dump()


@app.get("/v1/recipe/{recipe_name}")
def run_recipe(
    recipe_name: str,
    request: Request,
    allow_paid: bool = False,
    no_cache: bool = False,
):
    params = _request_params(request)
    return _get_gw().recipe(recipe_name, params, allow_paid=allow_paid, no_cache=no_cache,
                            run_id=request.query_params.get("run_id")).model_dump()


@app.get("/v1/budget")
def budget(run_id: str | None = None):
    return _get_gw().ledger.summary(run_id=run_id)


@app.get("/v1/cache/stats")
def cache_stats():
    return _get_gw().cache.stats()


def serve(port: int = 8787) -> None:
    # Security invariant: bind strictly to loopback 127.0.0.1 (never 0.0.0.0)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
