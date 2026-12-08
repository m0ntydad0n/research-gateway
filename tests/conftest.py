"""Never let automated tests contact external provider networks."""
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


@pytest.fixture(autouse=True)
def isolated_network_and_configuration(request, monkeypatch):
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
