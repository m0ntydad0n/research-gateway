from __future__ import annotations

import concurrent.futures
import time
import pytest

from rgw.core.cache import CacheStore, make_cache_key
from rgw.core.ledger import BudgetExceededError, ProviderCircuitOpenError, SpendLedger


def test_atomic_concurrent_run_cap(tmp_path):
    ledger = SpendLedger(tmp_path, daily_cap_usd=5.00, run_cap_usd=0.50)

    def attempt(_i: int) -> bool:
        try:
            ledger.reserve(
                run_id="run_concurrent",
                source="x.tweet.search",
                provider="twitterapi_io",
                tier="tier2_paid",
                estimated_usd=0.10,
                allow_paid=True,
            )
            return True
        except BudgetExceededError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(attempt, range(12)))

    assert results.count(True) == 5
    assert results.count(False) == 7
    summary = ledger.summary(run_id="run_concurrent")
    assert summary["run_spent_usd"] == 0.50


def test_tier2_refused_without_allow_paid(tmp_path):
    ledger = SpendLedger(tmp_path, daily_cap_usd=2.00, run_cap_usd=0.50)
    with pytest.raises(BudgetExceededError):
        ledger.reserve(
            run_id="r1",
            source="x.tweet.search",
            provider="twitterapi_io",
            tier="tier2_paid",
            estimated_usd=0.003,
            allow_paid=False,
        )


def test_release_refunds_budget_and_402_circuit_trips(tmp_path):
    ledger = SpendLedger(tmp_path, daily_cap_usd=0.10, run_cap_usd=0.10)
    rid = ledger.reserve(
        run_id="r2",
        source="web.read",
        provider="firecrawl_cloud",
        tier="tier2_paid",
        estimated_usd=0.10,
        allow_paid=True,
    )
    # Full cap reserved -> next call fails
    with pytest.raises(BudgetExceededError):
        ledger.reserve(
            run_id="r2",
            source="web.read",
            provider="firecrawl_cloud",
            tier="tier2_paid",
            estimated_usd=0.01,
            allow_paid=True,
        )
    # Release on 5xx restores full cap
    ledger.settle(rid, actual_usd=0.0, http_status=503, release=True)
    assert ledger.summary(run_id="r2")["run_spent_usd"] == 0.0

    # Trip circuit on HTTP 402 -> blocks even $0.001 call
    ledger.trip_circuit("firecrawl_cloud", "HTTP 402 Payment Required")
    with pytest.raises(ProviderCircuitOpenError):
        ledger.reserve(
            run_id="r2",
            source="web.read",
            provider="firecrawl_cloud",
            tier="tier2_paid",
            estimated_usd=0.001,
            allow_paid=True,
        )

    ledger.reset_circuit("firecrawl_cloud")
    rid2 = ledger.reserve(
        run_id="r2",
        source="web.read",
        provider="firecrawl_cloud",
        tier="tier2_paid",
        estimated_usd=0.01,
        allow_paid=True,
    )
    ledger.settle(rid2, actual_usd=0.005, http_status=200)
    assert ledger.summary(run_id="r2")["run_spent_usd"] == 0.005


def test_cache_ttl_and_artifacts(tmp_path):
    cache = CacheStore(tmp_path)
    k = make_cache_key("web.read", {"url": "https://example.com"})
    art = cache.write_artifact("hello world full body", suffix=".md", prefix="test")
    cache.set(k, "web.read", {"ok": True, "fetched_at": "2026-12-07T00:00:00+00:00", "markdown": "hi"}, ttl_s=1, artifact_path=art, content_hash="abc")

    hit = cache.get(k)
    assert hit is not None
    assert hit["cached"] is True
    assert hit["fetched_at"] == "2026-12-07T00:00:00+00:00"
    assert hit["raw_artifact_path"] == art
    assert cache.stats()["active_entries"] == 1

    time.sleep(1.1)
    assert cache.get(k) is None
    assert cache.purge_expired() == 1
