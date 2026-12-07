from __future__ import annotations

from fastapi.testclient import TestClient

from rgw.server.daemon import app


def test_daemon_readonly_endpoints_and_ssrf_block(monkeypatch):
    monkeypatch.setenv("RGW_DAEMON_TOKEN", "synthetic-test-token")
    client = TestClient(app, headers={"Authorization": "Bearer synthetic-test-token"})
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["mode"] == "read_only"

    r = client.get("/v1/sources")
    assert r.status_code == 200
    ids = {s["id"] for s in r.json()}
    assert {"search.searxng", "web.read"} <= ids

    r = client.get("/v1/quote", params={"source": "search.searxng", "calls": 100})
    assert r.status_code == 200
    assert r.json()["estimated_cost_usd"] == 0.0

    # Attempt SSRF through daemon /v1/read against a local service on port 8888
    r = client.get("/v1/read", params={"url": "http://127.0.0.1:8888/search?q=test", "no_cache": "true"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["stage"] == "ssrf_guard"
