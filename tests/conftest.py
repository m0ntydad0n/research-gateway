"""Never let automated tests contact external provider networks."""
import importlib.util
import os
import socket
import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "live: opt-in $0 live endpoint contract smoke tests (run with: pytest -m live)")


def pytest_collection_modifyitems(config, items):
    markexpr = (getattr(config.option, "markexpr", "") or "").strip()
    if "live" in markexpr and "not live" not in markexpr:
        return
    skip_live = pytest.mark.skip(reason="live $0 smoke test skipped by default; run with: pytest -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture
def require_fusion():
    """Only skip when the extra is absent. A broken DuckDB install must still fail."""
    if importlib.util.find_spec("duckdb") is None:
        pytest.skip("needs optional [fusion] extra")


@pytest.fixture(autouse=True)
def isolated_network_and_configuration(request, monkeypatch, tmp_path):
    # Keep the suite away from the real state DB (spend ledger, cache, recall)
    # and from host secrets. DEFAULT_STATE_DIR is bound at import time, so patch
    # every module that imported it, and reset process-wide singletons.
    import rgw.core.cache, rgw.core.ledger, rgw.core.recall
    import rgw.server.daemon, rgw.server.mcp_server
    import rgw.adapters.tier1.tech_security

    state = tmp_path / "rgw-state"
    for mod in (rgw.core.cache, rgw.core.ledger, rgw.core.recall):
        monkeypatch.setattr(mod, "DEFAULT_STATE_DIR", state)
    monkeypatch.setattr(rgw.server.daemon, "_gw", None)
    monkeypatch.setattr(rgw.server.mcp_server, "_gw", None)
    monkeypatch.setattr(rgw.adapters.tier1.tech_security, "_GH_TOKEN_CACHE", "")
    if request.node.get_closest_marker("live") is None:
        def refused(*args, **kwargs):
            raise RuntimeError("External network disabled during tests")
        monkeypatch.setattr(socket.socket, "connect", refused)
        monkeypatch.setattr(socket.socket, "connect_ex", refused)
        monkeypatch.setattr(socket.socket, "sendto", refused)
    for key in list(os.environ):
        if key.startswith("RGW_") or key in {
            "EXA_API_KEY",
            "SERPER_API_KEY",
            "BRAVE_API_KEY",
            "TWITTERAPI_IO_KEY",
            "FIRECRAWL_API_KEY",
            "AGENTAPIGATE_API_KEY",
            "SEARXNG_URL",
            "BLS_API_KEY",
            "REDDIT_CLIENT_ID",
            "REDDIT_CLIENT_SECRET",
        }:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RGW_ENV_FILE", str(tmp_path / "no-such.env"))  # never fall back to ~/.hermes/.env
