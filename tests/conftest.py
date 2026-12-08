"""Never let automated tests contact external provider networks."""
import os
import socket
import pytest


@pytest.fixture(autouse=True)
def isolated_network_and_configuration(request, monkeypatch):
    if request.node.get_closest_marker("live") is None:
        def refused(*args, **kwargs):
            raise RuntimeError("External network disabled during tests")
        monkeypatch.setattr(socket.socket, "connect", refused)
        monkeypatch.setattr(socket.socket, "connect_ex", refused)
        monkeypatch.setattr(socket.socket, "sendto", refused)
    for key in list(os.environ):
        if key.startswith("RGW_") or key in {"EXA_API_KEY", "SERPER_API_KEY", "BRAVE_API_KEY", "TWITTERAPI_IO_KEY", "FIRECRAWL_API_KEY", "AGENTAPIGATE_API_KEY", "SEARXNG_URL"}:
            monkeypatch.delenv(key, raising=False)
