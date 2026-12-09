"""Regressions for the 2026-12-09 full review, core lane (router, ledger, cache, ssrf, cli).

Ported from lanes/C/repro (C-01..C-13) and lanes/A/repro A-01. Offline: handlers are in-process
fakes and the state dir is pytest's tmp_path (conftest also redirects DEFAULT_STATE_DIR).
"""
from __future__ import annotations

import datetime
import gc
import socket
import sqlite3
import warnings

import httpx
import pytest

import rgw.adapters.tier2.twitterapi_io as tw
import rgw.core.router as router
from rgw.adapters.search_providers import PaymentRequiredError, search_exa
from rgw.core.cache import CacheStore, make_cache_key
from rgw.core.ledger import SpendLedger
from rgw.core.models import Envelope
from rgw.core.router import Gateway, ParamError, _coerce_kwargs
from rgw.core.ssrf import SSRFBlockedError, is_ip_public, resolve_and_validate
from rgw.adapters.tier1.tech_security import intel_domain_rdap_dns_ct


@pytest.fixture()
def gw(tmp_path):
    return Gateway(state_dir=tmp_path, daemon_url="", daily_cap_usd=2.0, run_cap_usd=0.5)


def _fake_hn(calls):
    def hn(query: str, limit: int = 10, tags: str = "story") -> Envelope:
        calls.append({"query": query, "limit": limit, "tags": tags})
        return Envelope(ok=True, source="hn.search", markdown=f"# HN {query} tags={tags}", data={"count": 0}).finalize()
    return hn


def _rows(gw):
    with sqlite3.connect(gw.ledger.db_path) as conn:
        rows = conn.execute("SELECT source, status, reserved_micros, settled_micros FROM spend_ledger ORDER BY id").fetchall()
    conn.close()
    return rows


# --- C-09: spend reporting and unbilled connect failures (money path; written before S-2) ---

def test_c09_summary_separates_settled_from_unsettled_reservations(tmp_path):
    ledger = SpendLedger(tmp_path, daily_cap_usd=1.0, run_cap_usd=1.0)
    a = ledger.reserve(run_id="r", source="x", provider="p", tier="tier2_paid", estimated_usd=0.01, allow_paid=True)
    ledger.reserve(run_id="r", source="x", provider="p", tier="tier2_paid", estimated_usd=0.02, allow_paid=True)
    ledger.settle(a, actual_usd=0.004, http_status=200)
    s = ledger.summary(run_id="r")
    assert s["daily_settled_usd"] == 0.004
    assert s["daily_reserved_unsettled_usd"] == 0.02
    assert s["daily_spent_usd"] == 0.024  # committed against the cap: unchanged meaning
    assert s["daily_remaining_usd"] == 0.976
    assert s["run_settled_usd"] == 0.004 and s["run_reserved_unsettled_usd"] == 0.02 and s["run_spent_usd"] == 0.024


def test_c09_connect_error_releases_paid_reservation(gw, monkeypatch):
    """Lane C repro C10: a ConnectError never reached the provider, so it must not count as spend."""
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "synthetic-key")

    def refused(*a, **k):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(tw, "_tw_get", refused)
    env = gw.call("x.user.info", {"username": "jack"}, allow_paid=True, no_cache=True)
    assert env.ok is False and env.stage == "connect_error"
    s = gw.ledger.summary()
    assert s["daily_spent_usd"] == 0.0 and s["daily_reserved_unsettled_usd"] == 0.0
    assert _rows(gw) == [("x.user.info", "RELEASED", 180, 0)]


def test_c09_connect_timeout_on_search_releases(gw, monkeypatch):
    def timeout_exa(query, **kw):
        def handler(request):
            raise httpx.ConnectTimeout("connect timed out", request=request)
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            return search_exa(query, api_key="synthetic", client=c, **kw)

    monkeypatch.setattr(router, "search_exa", timeout_exa)
    env = gw.search("q", provider="exa", allow_paid=True, no_cache=True)
    assert env.stage == "connect_error"
    assert _rows(gw)[0][1] == "RELEASED"


def test_c09_other_failures_stay_reserved_fail_closed(gw, monkeypatch):
    """Read timeouts / 5xx may have been billed upstream: keep the reservation (fail-closed)."""
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "synthetic-key")

    def read_timeout(*a, **k):
        raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(tw, "_tw_get", read_timeout)
    env = gw.call("x.user.info", {"username": "jack"}, allow_paid=True, no_cache=True)
    assert env.ok is False and env.stage != "connect_error"
    s = gw.ledger.summary()
    assert s["daily_reserved_unsettled_usd"] == 0.00018 and s["daily_settled_usd"] == 0.0
    assert _rows(gw)[0][1] == "RESERVED"


# --- S-2 coverage for the previously untested read() paid path ---

def test_read_paid_402_trips_circuit_and_releases(gw, monkeypatch):
    def fake_extract(url, *, allow_paid_fallback=False, **kw):
        if allow_paid_fallback:
            raise PaymentRequiredError("Firecrawl HTTP 402")
        return Envelope(ok=True, source="web.read", markdown="free text " * 20).finalize()

    monkeypatch.setattr(router, "extract_url", fake_extract)
    env = gw.read("https://example.com/a", allow_paid=True, no_cache=True)
    assert env.stage == "circuit_tripped_402" and env.tier == "tier2_paid"
    assert gw.ledger.is_circuit_open("firecrawl_cloud")[0] is True
    assert _rows(gw)[0][1] == "RELEASED"
    # Open circuit: allow_paid read degrades to the free ladder instead of failing.
    seen = []

    def free_only(url, *, allow_paid_fallback=False, **kw):
        seen.append(allow_paid_fallback)
        return Envelope(ok=True, source="web.read", markdown="free text " * 20).finalize()

    monkeypatch.setattr(router, "extract_url", free_only)
    again = gw.read("https://example.com/b", allow_paid=True, no_cache=True)
    assert again.ok and seen == [False]


def test_read_paid_success_settles_and_free_success_releases(gw, monkeypatch):
    def fake_extract(url, *, allow_paid_fallback=False, **kw):
        if "paid" in url:
            return Envelope(ok=True, source="web.read", tier="tier2_paid", cost_usd=0.005, markdown="paid text " * 20).finalize()
        return Envelope(ok=True, source="web.read", markdown="free text " * 20).finalize()

    monkeypatch.setattr(router, "extract_url", fake_extract)
    assert gw.read("https://example.com/paid", allow_paid=True, no_cache=True).ok
    assert gw.read("https://example.com/free", allow_paid=True, no_cache=True).ok
    assert [r[1] for r in _rows(gw)] == ["SETTLED", "RELEASED"]
    assert gw.ledger.summary()["daily_settled_usd"] == 0.005


# --- A-01 / C-01..C-04: parameter handling ---

def test_c01_unknown_param_is_param_error_listing_accepted_names(gw, monkeypatch):
    calls: list = []
    monkeypatch.setitem(router.ADAPTER_HANDLERS, "hn.search", _fake_hn(calls))
    env = gw.call("hn.search", {"query": "rust", "tag": "comment"}, no_cache=True)
    assert env.ok is False and env.stage == "param_error" and not calls
    assert "tag" in env.error and "tags" in env.error and "query" in env.error


def test_a01_unknown_param_on_all_default_adapter_does_not_answer_another_question(gw, monkeypatch):
    """Lane A repro a01: `macro.bls -P series=PAYROLLS` returned CPI-U with ok=true."""
    seen = []

    def bls(series_ids: str = "CUUR0000SA0", start_year: int | None = None) -> Envelope:
        seen.append(series_ids)
        return Envelope(ok=True, source="macro.bls", markdown=series_ids).finalize()

    monkeypatch.setitem(router.ADAPTER_HANDLERS, "macro.bls", bls)
    env = gw.call("macro.bls", {"series": "PAYROLLS"}, no_cache=True)
    assert env.stage == "param_error" and not seen and "series_ids" in env.error


def test_c01_paid_source_unknown_param_never_reserves(gw, monkeypatch):
    monkeypatch.setitem(router.ADAPTER_HANDLERS, "x.user.info", lambda username: pytest.fail("dispatched"))
    env = gw.call("x.user.info", {"username": "a", "user": "b"}, allow_paid=True, no_cache=True)
    assert env.stage == "param_error" and _rows(gw) == []


def test_c01_handler_with_varkw_still_accepts_extra_keys(gw, monkeypatch):
    monkeypatch.setitem(router.ADAPTER_HANDLERS, "hn.search", lambda query, **kw: Envelope(ok=True, source="hn.search", markdown=str(sorted(kw))).finalize())
    assert gw.call("hn.search", {"query": "a", "anything": "1"}, no_cache=True).ok


def test_c01_recipe_unknown_param_is_param_error(gw, monkeypatch):
    def academic(gw, *, query: str, limit: int = 5, no_cache: bool = False, run_id: str | None = None):
        pytest.fail("dispatched")

    monkeypatch.setitem(router.RECIPE_HANDLERS, "academic_scan", academic)
    env = gw.recipe("academic_scan", {"query": "x", "limt": "3"})
    assert env.stage == "param_error" and env.error == "Unknown parameter(s): limt. Accepted: query, limit"


def test_s6_recipe_table_passes_controls_only_where_accepted(gw, monkeypatch):
    seen = {}

    def academic(gw_, *, query: str, limit: int = 5, no_cache: bool = False, run_id: str | None = None):
        seen.update(query=query, limit=limit, no_cache=no_cache, run_id=run_id)
        return Envelope(ok=True, source="recipe.academic_scan", markdown="ok").finalize()

    monkeypatch.setitem(router.RECIPE_HANDLERS, "academic_scan", academic)
    assert gw.recipe("academic_scan", {"query": "x", "limit": "3"}, allow_paid=True, no_cache=True, run_id="r1").ok
    assert seen == {"query": "x", "limit": 3, "no_cache": True, "run_id": "r1"}


def test_c01_search_extra_params_are_validated(gw, monkeypatch):
    monkeypatch.setattr(router, "search_searxng", lambda *a, **k: pytest.fail("dispatched"))
    env = gw.call("search.searxng", {"query": "x", "vertical": "news"}, no_cache=True)
    assert env.stage == "param_error" and "vertical" in env.error
    def exa(query: str, *, limit: int = 10, search_type: str = "lite", api_key: str | None = None):
        pytest.fail("dispatched")

    monkeypatch.setattr(router, "search_exa", exa)
    env = gw.call("search.exa", {"query": "x", "serch_type": "auto"}, allow_paid=True, no_cache=True)
    assert env.stage == "param_error" and "search_type" in env.error and _rows(gw) == []


@pytest.mark.parametrize("raw,expected", [("off", False), ("on", True), ("No", False), ("YES", True), ("0", False), ("true", True)])
def test_c02_bool_coercion(raw, expected):
    out = _coerce_kwargs(intel_domain_rdap_dns_ct, {"domain": "example.org", "include_ct": raw})
    assert out["include_ct"] is expected


@pytest.mark.parametrize("params", [{"include_ct": "maybe"}, {"limit": "abc"}, {"timeout": "fast"}])
def test_c02_unparseable_scalars_raise_param_error(params):
    def fn(domain: str, include_ct: bool = True, limit: int = 10, timeout: float = 5.0, tag: str | int | None = None):
        return None
    with pytest.raises(ParamError):
        _coerce_kwargs(fn, {"domain": "x", **params})
    # str|int stays permissive: digits become int, other text stays str.
    assert _coerce_kwargs(fn, {"tag": "7"})["tag"] == 7 and _coerce_kwargs(fn, {"tag": "v7"})["tag"] == "v7"


def test_c02_invalid_int_is_param_error_before_dispatch(gw, monkeypatch):
    calls: list = []
    monkeypatch.setitem(router.ADAPTER_HANDLERS, "hn.search", _fake_hn(calls))
    env = gw.call("hn.search", {"query": "rust", "limit": "abc"}, no_cache=True)
    assert env.stage == "param_error" and not calls


@pytest.mark.parametrize("source,params", [("search.searxng", {"query": "x", "limit": "abc"}), ("web.read", {"url": "https://example.com/", "max_chars": "lots"})])
def test_c03_bad_ints_on_search_and_read_return_envelopes(gw, monkeypatch, source, params):
    monkeypatch.setattr(router, "search_searxng", lambda *a, **k: pytest.fail("dispatched"))
    monkeypatch.setattr(router, "extract_url", lambda *a, **k: pytest.fail("dispatched"))
    env = gw.call(source, params, no_cache=True)
    assert env.ok is False and env.stage == "param_error"


def test_c03_cli_quote_unknown_source_exits_2_without_traceback():
    from typer.testing import CliRunner
    from rgw import cli
    result = CliRunner().invoke(cli.app, ["quote", "no.such.source"])
    assert result.exit_code == 2
    assert '"ok": false' in result.output and "no.such.source" in result.output and "Traceback" not in result.output


def test_c04_call_web_read_honours_call_level_max_chars(gw, monkeypatch):
    body = "word " * 4000
    seen = []

    def fake_extract(url, **kw):
        seen.append(kw["max_chars"])
        return Envelope(ok=True, source="web.read", markdown=body[: kw["max_chars"]], data={"url": url}).finalize()

    monkeypatch.setattr(router, "extract_url", fake_extract)
    env = gw.call("web.read", {"url": "https://example.com/"}, max_chars=1000, no_cache=True)
    assert len(env.markdown) <= 1200
    gw.call("web.read", {"url": "https://example.com/", "max_chars": "3000"}, max_chars=1000, no_cache=True)
    assert seen == [1000, 3000]  # explicit -P max_chars still wins


# --- C-07 / C-08 / B-13: cache ---

def test_c07_cache_hit_reports_zero_cost(gw, monkeypatch):
    def fake_x(query: str, query_type: str = "Top", limit: int = 20) -> Envelope:
        return Envelope(ok=True, source="x.tweet.search", tier="tier2_paid", cost_usd=0.003, markdown="# X", data={"count": 0}).finalize()

    monkeypatch.setitem(router.ADAPTER_HANDLERS, "x.tweet.search", fake_x)
    first = gw.call("x.tweet.search", {"query": "a"}, allow_paid=True)
    second = gw.call("x.tweet.search", {"query": "a"}, allow_paid=True)
    assert first.cost_usd == 0.003 and first.cached is False
    assert second.cached is True and second.cost_usd == 0.0


def test_c08_thin_read_is_not_cached_so_paid_retry_runs(gw, monkeypatch):
    seen = []

    def fake_extract(url, *, allow_paid_fallback=False, **kw):
        seen.append(allow_paid_fallback)
        md = "full article text " * 50 if allow_paid_fallback else "Loading..."
        return Envelope(ok=True, source="web.read", markdown=md, data={"thin_or_empty_warning": not allow_paid_fallback}).finalize()

    monkeypatch.setattr(router, "extract_url", fake_extract)
    first = gw.read("https://spa.example/")
    second = gw.read("https://spa.example/", allow_paid=True)
    assert first.markdown == "Loading..." and second.cached is False
    assert seen == [False, True]
    third = gw.read("https://spa.example/")  # the full read is cached normally
    assert third.cached is True


def _expiry_seconds(gw, source_id, params):
    with sqlite3.connect(gw.cache.db_path) as conn:
        (expires_at,) = conn.execute("SELECT expires_at FROM cache_entries WHERE cache_key = ?", (make_cache_key(source_id, params),)).fetchone()
    conn.close()
    return (datetime.datetime.fromisoformat(expires_at) - datetime.datetime.now(datetime.timezone.utc)).total_seconds()


@pytest.mark.parametrize("degraded,low,high", [(True, 0, 61), (False, 800, 901)])
def test_b13_degraded_searxng_cached_briefly(gw, monkeypatch, degraded, low, high):
    monkeypatch.setattr(router, "search_searxng", lambda *a, **k: Envelope(ok=True, source="search.searxng", markdown="r", data={"degraded": degraded}).finalize())
    assert gw.search("q", provider="searxng").ok
    params = {"query": "q", "limit": 10, "categories": "general", "time_range": None}
    assert low < _expiry_seconds(gw, "search.searxng", params) <= high


# --- C-10: SSRF embedded IPv4 ---

@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:1", "::7f00:1", "::a9fe:a9fe", "64:ff9b:1::8.8.8.8", "64:ff9b:1:abcd::1"])
def test_c10_nat64_and_ipv4_compatible_embeddings_are_not_public(ip):
    assert is_ip_public(ip) is False


def test_c10_nat64_of_public_ipv4_stays_public():
    assert is_ip_public("64:ff9b::808:808") is True  # NAT64 to 8.8.8.8 is ordinary internet egress
    assert is_ip_public("2606:4700:4700::1111") is True


def test_c10_dns_answer_with_nat64_metadata_is_blocked():
    def resolver(host, port, *_):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::a9fe:a9fe", port, 0, 0))]

    with pytest.raises(SSRFBlockedError):
        resolve_and_validate("rebind.example", 80, resolver=resolver)


# --- C-13: sqlite connections are closed ---

def test_c13_ledger_and_cache_close_sqlite_connections(tmp_path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        ledger = SpendLedger(tmp_path)
        rid = ledger.reserve(run_id="r", source="s", provider="p", tier="tier2_paid", estimated_usd=0.001, allow_paid=True)
        ledger.settle(rid, actual_usd=0.001, http_status=200)
        ledger.trip_circuit("p", "x")
        ledger.is_circuit_open("p")
        ledger.reset_circuit("p")
        ledger.summary(run_id="r")
        cache = CacheStore(tmp_path)
        cache.set("k", "s", {"ok": True}, ttl_s=60)
        cache.get("k")
        cache.stats()
        cache.purge_expired()
        del ledger, cache
        gc.collect()
    leaks = [w for w in caught if issubclass(w.category, ResourceWarning) and "database" in str(w.message)]
    assert leaks == []


# --- S-9: dead code removed ---

def test_s9_dead_helpers_removed():
    assert not hasattr(Gateway, "_pick_auto_search_provider")
    assert not hasattr(CacheStore, "clear")
