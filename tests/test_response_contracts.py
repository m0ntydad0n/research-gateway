"""Provider errors are not empty searches; a page is not necessarily a census."""
import inspect

import httpx
import pytest

from rgw.adapters.tier1 import tech_security as tech
from rgw.adapters.tier1.community_media import media_podcasts
from rgw.adapters.tier1.gov_public import org_nonprofit_990
from rgw.core.coverage import build_envelope_coverage
from rgw.core import router
from rgw.core.router import ADAPTER_HANDLERS, SOURCES, Gateway


def reply(payload):
    return httpx.Response(200, json=payload, request=httpx.Request("GET", "https://example.invalid"))


@pytest.mark.parametrize("fn,key", [(tech.hn_search, "hits"), (media_podcasts, "results")])
@pytest.mark.parametrize("value", [None, {}, [{}], [1], "", "missing", "error", []])
def test_empty_requires_valid_response(monkeypatch, fn, key, value):
    payload = {key: value}
    if value == "missing":
        payload = {}
    elif value == "error":
        payload = {key: [], "error": "temporarily unavailable"}
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply(payload))
    env = fn("example")
    assert env.ok == (value == [])
    assert not env.citations


def test_missing_feed_preserves_both_podcasts(monkeypatch):
    rows = [{"collectionName": "One", "feedUrl": "https://example.invalid/rss"},
            {"collectionName": "Two", "collectionViewUrl": "https://example.invalid/show"}]
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply({"results": rows}))
    env = media_podcasts("example")
    assert env.ok and env.data["count"] == 2
    assert env.citations[1].snippet == "" and env.citations[1].url == rows[1]["collectionViewUrl"]


@pytest.mark.parametrize("total,status", [(2, "complete"), (720, "partial")])
def test_nonprofit_page(monkeypatch, total, status):
    rows = [{"ein": str(100000001+i), "name": f"Example {i}"} for i in range(2)]
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply({"organizations": rows, "total_results": total}))
    env = org_nonprofit_990(query="example")
    cov = build_envelope_coverage(env)
    assert cov["availability"] == status
    assert cov["pagination"]["total"] == total
    assert cov["pagination"]["has_more"] == (total > 2)
    assert f"Showing 2 of {total}" in (env.markdown or "")


@pytest.mark.parametrize("payload", [{}, {"error": "failed"}, {"vulnerabilities": []},
                                      {"vulnerabilities": [{}]}, {"vulnerabilities": [{"cveID": " "}]},
                                      {"count": 2, "vulnerabilities": [{"cveID": "CVE-2099-0001"}]}])
def test_invalid_catalog_never_cached_as_known(monkeypatch, payload):
    monkeypatch.setattr(tech, "_CISA_KEV_CACHE", None)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply(payload))
    assert tech._load_cisa_kev() is None
    assert tech._CISA_KEV_CACHE is None


def test_search_failure_is_not_cached_as_empty(monkeypatch, tmp_path):
    replies = iter([{"error": "unavailable"}, {"search": []}])
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply(next(replies)))
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    def search():
        return gw.call("research.wikidata", {"query": "example"})
    assert not search().ok
    valid = search()
    assert valid.ok and not valid.cached and valid.coverage["availability"] == "empty"
    assert search().cached


def test_discovery_matches_public_handler_parameters():
    internal = {"client", "api_key", "timeout"}
    handlers = {**ADAPTER_HANDLERS, "search.exa": router.search_exa,
                "search.brave": router.search_brave, "search.serper": router.search_serper}
    # These two gateway paths have explicit public arguments, not passthrough kwargs.
    assert set(SOURCES) - set(handlers) == {"web.read", "search.searxng"}
    assert set(SOURCES["web.read"].params_schema) == {"url", "max_chars"}
    assert set(SOURCES["search.searxng"].params_schema) == {"query", "limit", "categories", "time_range"}
    for name, handler in handlers.items():
        actual = set(inspect.signature(handler).parameters) - internal
        assert set(SOURCES[name].params_schema) == actual, name


def test_expired_catalog_not_used_as_current_after_refresh_error(monkeypatch):
    monkeypatch.setattr(tech, "_CISA_KEV_CACHE", (float("-inf"), {}))
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply({"error": "failed"}))
    assert tech._load_cisa_kev() is None


def test_only_changed_free_sources_retire_old_cached_results():
    import hashlib
    import json
    from rgw.core.cache import make_cache_key

    def old_key(name):
        wire = json.dumps({"s": name, "p": {}}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(wire.encode()).hexdigest()

    for name, spec in SOURCES.items():
        if spec.tier != "tier1_free" or name == "web.read":
            assert make_cache_key(name, {}) == old_key(name)
    assert make_cache_key("research.wikidata", {}) != old_key("research.wikidata")


def test_nonprofit_missing_total_cannot_hide_known_clipping(monkeypatch):
    orgs = [{"ein": str(100000001+i), "name": f"Example {i}"} for i in range(2)]
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: reply({"organizations": orgs}))
    env = org_nonprofit_990(query="example", limit=1)
    assert env.ok and build_envelope_coverage(env)["availability"] == "partial"
    assert "Showing 1 of at least 2" in (env.markdown or "")


def test_success_helper_preserves_timing_and_defers_finalization(monkeypatch):
    from rgw.core.models import Citation, Envelope
    monkeypatch.setattr("time.monotonic", lambda: 4.25)
    citation = Citation(url="https://example.invalid/", title="One")
    env = Envelope.success("example", "search", started=4.0, fetched_at="now",
                           citations=[citation], data={"count": 1}, markdown="text")
    expected = Envelope(ok=True, source="example", stage="search", fetched_at="now", latency_ms=250,
                        citations=[citation], data={"count": 1}, markdown="text")
    assert env == expected and not env.content_hash
    assert env.finalize() == expected.finalize()
