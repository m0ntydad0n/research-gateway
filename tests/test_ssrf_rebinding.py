from __future__ import annotations

import socket
import httpx
import pytest

from rgw.core.ssrf import (
    ResponseTooLargeError,
    SSRFBlockedError,
    _PinnedSyncBackend,
    is_ip_public,
    resolve_and_validate,
    safe_fetch,
)


@pytest.mark.parametrize(
    "ip,expected",
    [
        ("93.184.216.34", True),
        ("1.1.1.1", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("127.0.0.2", False),
        ("0.0.0.0", False),
        ("10.0.0.1", False),
        ("172.16.0.5", False),
        ("192.168.1.10", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),        # CGNAT / Tailscale
        ("100.127.255.254", False),
        ("::1", False),
        ("fc00::1", False),
        ("fd12:3456::1", False),
        ("fe80::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("::ffff:10.0.0.5", False),
        ("not-an-ip", False),
    ],
)
def test_is_ip_public(ip: str, expected: bool):
    assert is_ip_public(ip) is expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "ftp://example.com/a",
        "http://localhost:8888/search",
        "http://device.local:8888/search",
        "http://127.0.0.1:8888/search",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]:8888/",
        "http://100.64.0.5/",
    ],
)
def test_safe_fetch_blocks_bad_urls(bad_url: str):
    with pytest.raises(SSRFBlockedError):
        safe_fetch(bad_url)


def test_dns_fail_closed_on_error_and_empty():
    def failing_resolver(*_args):
        raise socket.gaierror("NXDOMAIN")

    with pytest.raises(SSRFBlockedError):
        resolve_and_validate("nonexistent.example", 443, resolver=failing_resolver)

    with pytest.raises(SSRFBlockedError):
        resolve_and_validate("empty.example", 443, resolver=lambda *_: [])


def test_dual_homed_dns_with_private_ip_rejected():
    def dual_resolver(host, port, *_):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    with pytest.raises(SSRFBlockedError):
        resolve_and_validate("dual.example", 443, resolver=dual_resolver)


def test_redirect_to_localhost_blocked():
    def pub_resolver(host, port, *_):
        if host == "public.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    def factory(_host, _pinned_ip):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8888/search?q=secret"})
        return httpx.MockTransport(handler)

    with pytest.raises(SSRFBlockedError):
        safe_fetch("https://public.example/redirect", resolver=pub_resolver, transport_factory=factory)


def test_dns_rebinding_single_resolution_and_pinned_connect():
    """Simulates a 0-TTL DNS rebinding domain: call #1 returns public IP, call #2 returns 127.0.0.1."""
    calls = {"count": 0}
    pinned_seen = []

    def rebinding_resolver(host, port, *_):
        calls["count"] += 1
        if calls["count"] == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    def factory(host, pinned_ip):
        pinned_seen.append((host, pinned_ip))
        return httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))

    resp = safe_fetch("https://rebind.example/doc", resolver=rebinding_resolver, transport_factory=factory)
    assert resp.status_code == 200
    # Resolver was called strictly ONCE for this hop and connected to the pinned public IP
    assert calls["count"] == 1
    assert pinned_seen == [("rebind.example", "93.184.216.34")]

    # If a second hop occurs (e.g. redirect back to same rebinding host), resolver #2 returns 127.0.0.1 -> BLOCKED
    def redirect_factory(host, pinned_ip):
        return httpx.MockTransport(lambda req: httpx.Response(302, headers={"Location": "https://rebind.example/hop2"}))

    calls["count"] = 0
    with pytest.raises(SSRFBlockedError):
        safe_fetch("https://rebind.example/hop1", resolver=rebinding_resolver, transport_factory=redirect_factory)


def test_pinned_backend_rejects_mismatched_host():
    backend = _PinnedSyncBackend("expected.example", "93.184.216.34")
    with pytest.raises(SSRFBlockedError):
        backend.connect_tcp("evil.example", 443)


def test_max_bytes_streaming_cap():
    def pub_resolver(host, port, *_):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def factory(_host, _pinned_ip):
        return httpx.MockTransport(lambda req: httpx.Response(200, content=b"A" * 5000))

    with pytest.raises(ResponseTooLargeError):
        safe_fetch("https://big.example/file", max_bytes=1024, resolver=pub_resolver, transport_factory=factory)
