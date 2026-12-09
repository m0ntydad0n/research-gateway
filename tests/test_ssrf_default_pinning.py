"""Guard for the production SSRF pinning path (review finding C-12).

Every other SSRF test injects ``transport_factory``, so the default path in ``safe_fetch``
(which assigns the private ``httpx.HTTPTransport._pool`` to a pool using ``_PinnedSyncBackend``)
would otherwise run zero times. If an httpx upgrade renames ``_pool``, pinning silently disappears;
this test then fails because the socket connects to the hostname instead of the validated IP.
"""
import socket

import pytest

from rgw.core import ssrf


def test_default_transport_connects_to_pinned_ip(monkeypatch):
    seen = []

    def fake_create_connection(address, *a, **k):
        seen.append(address)
        raise OSError("stop after recording")

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    resolver = lambda host, port, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
    with pytest.raises(Exception):
        ssrf.safe_fetch("http://rebind.example/x", resolver=resolver)
    assert seen and seen[0][0] == "93.184.216.34", seen
