"""DNS-pinned SSRF-safe HTTP client.

Validates public addresses and redirect targets, and pins the connection
to the validated address to reduce DNS-rebinding risk.

How it works:
1. Only http:// and https:// schemes are accepted.
2. On EVERY request and EVERY HTTP 30x redirect hop, the hostname is resolved
   once through `resolver`.
3. Fail-closed: empty/unresolvable DNS results are rejected.
4. EVERY resolved IP (IPv4 and IPv6; IPv4-mapped, NAT64 64:ff9b::/96 and IPv4-compatible
   ::/96 addresses are judged by their embedded IPv4) must be
   globally routable and outside loopback, RFC1918, link-local (169.254.0.0/16),
   CGNAT/Tailscale (100.64.0.0/10), IPv6 ULA (fc00::/7), multicast, reserved,
   and unspecified ranges.
5. A custom httpcore network backend pins the actual TCP socket connection to
   the validated IP address while preserving the original hostname for HTTP Host
   and TLS SNI verification. No second DNS lookup occurs at connect time.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlparse

import httpcore
import httpx

ResolverFn = Callable[[str, int, int, int], list]

BLOCKED_V4_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),      # CGNAT / Tailscale
    ipaddress.ip_network("127.0.0.0/8"),        # Loopback
    ipaddress.ip_network("169.254.0.0/16"),     # Link-local / Cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),        # Multicast
    ipaddress.ip_network("240.0.0.0/4"),        # Reserved
    ipaddress.ip_network("255.255.255.255/32"),
)

BLOCKED_V6_NETS = (
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),           # Unique local
    ipaddress.ip_network("fe80::/10"),          # Link-local
    ipaddress.ip_network("ff00::/8"),           # Multicast
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("64:ff9b:1::/48"),     # Local-use NAT64 (RFC 8215): embedding varies by site
)

# IPv6 ranges whose low 32 bits are an IPv4 address the packet ends up at (NAT64 well-known
# prefix, deprecated IPv4-compatible). Judge them by the embedded IPv4.
EMBEDDED_V4_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("::ffff:0:0:0/96"),  # SIIT IPv4-translated (RFC 6145)
)

MAX_REDIRECTS = 5
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


class SSRFBlockedError(ValueError):
    """Raised when a URL, IP, DNS response, or redirect target violates SSRF policy."""


class ResponseTooLargeError(ValueError):
    """Raised when a response body exceeds max_bytes."""


def is_ip_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in EMBEDDED_V4_NETS):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)

    if isinstance(ip, ipaddress.IPv4Address):
        if any(ip in net for net in BLOCKED_V4_NETS):
            return False
        return bool(ip.is_global)

    if any(ip in net for net in BLOCKED_V6_NETS):
        return False
    return bool(ip.is_global)


def validate_url_syntax(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Disallowed URL scheme: {scheme!r}")
    host = parsed.hostname
    if not host:
        raise SSRFBlockedError("URL is missing hostname")
    if host.lower() in ("localhost", "localhost.localdomain") or host.lower().endswith(".local"):
        raise SSRFBlockedError(f"Disallowed local hostname: {host!r}")
    port = parsed.port or (443 if scheme == "https" else 80)
    if port < 1 or port > 65535:
        raise SSRFBlockedError(f"Invalid port: {port}")
    return scheme, host, port


def resolve_and_validate(
    host: str,
    port: int,
    resolver: ResolverFn = socket.getaddrinfo,
) -> list[str]:
    # Handle literal IP addresses first (including octal/decimal/IPv6 spellings via getaddrinfo)
    try:
        literal_ip = ipaddress.ip_address(host.strip("[]"))
        if not is_ip_public(str(literal_ip)):
            raise SSRFBlockedError(f"Blocked non-public literal IP: {literal_ip}")
        return [str(literal_ip)]
    except ValueError:
        pass

    try:
        infos = resolver(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except Exception as exc:
        raise SSRFBlockedError(f"DNS resolution failed (fail-closed) for {host!r}: {exc}") from exc

    if not infos:
        raise SSRFBlockedError(f"DNS returned no addresses (fail-closed) for {host!r}")

    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0]
        if not is_ip_public(ip_str):
            raise SSRFBlockedError(f"Blocked non-public resolved IP {ip_str} for host {host!r}")
        if ip_str not in ips:
            ips.append(ip_str)
    return ips


class _PinnedSyncBackend(httpcore.SyncBackend):
    """Connects TCP directly to a pre-validated IP so httpcore never re-resolves DNS."""

    def __init__(self, expected_host: str, pinned_ip: str) -> None:
        super().__init__()
        self._expected_host = expected_host.lower()
        self._pinned_ip = pinned_ip

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        if host.lower() != self._expected_host:
            raise SSRFBlockedError(
                f"Pinned backend host mismatch: expected {self._expected_host!r}, got {host!r}"
            )
        return super().connect_tcp(
            host=self._pinned_ip,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


@dataclass
class SafeHTTPResponse:
    url: str
    status_code: int
    headers: dict[str, str]
    content: bytes
    pinned_ip: str
    redirects: list[str]

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def safe_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    resolver: ResolverFn = socket.getaddrinfo,
    transport_factory: Callable[[str, str], httpx.BaseTransport] | None = None,
) -> SafeHTTPResponse:
    """Fetch a public HTTP(S) URL with per-hop DNS validation and IP-pinned sockets."""
    current_url = url
    redirects: list[str] = []
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        req_headers.update(headers)

    # Never let HTTPX expand an untrusted compressed body before our byte cap.
    req_headers = httpx.Headers(req_headers)
    req_headers["Accept-Encoding"] = "identity"

    for hop in range(max_redirects + 1):
        _, host, port = validate_url_syntax(current_url)
        ips = resolve_and_validate(host, port, resolver=resolver)
        pinned_ip = ips[0]

        if transport_factory is not None:
            transport = transport_factory(host, pinned_ip)
        else:
            pool = httpcore.ConnectionPool(
                network_backend=_PinnedSyncBackend(host, pinned_ip),
                retries=0,
            )
            transport = httpx.HTTPTransport()
            transport._pool = pool  # noqa: SLF001

        with httpx.Client(
            transport=transport,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=min(8.0, timeout), read=timeout, write=timeout, pool=timeout),
        ) as client:
            with client.stream(method, current_url, headers=req_headers) as resp:
                status = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if status in (301, 302, 303, 307, 308) and "location" in resp_headers:
                    if hop >= max_redirects:
                        raise SSRFBlockedError(f"Exceeded max redirects ({max_redirects})")
                    next_url = urljoin(current_url, resp_headers["location"])
                    redirects.append(current_url)
                    current_url = next_url
                    continue

                encoding = resp_headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    raise ResponseTooLargeError(
                        "Content-Encoding rejected: server ignored identity request"
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ResponseTooLargeError(
                            f"Response exceeded max_bytes ({max_bytes}) for {current_url}"
                        )
                    chunks.append(chunk)
                return SafeHTTPResponse(
                    url=current_url,
                    status_code=status,
                    headers=resp_headers,
                    content=b"".join(chunks),
                    pinned_ip=pinned_ip,
                    redirects=redirects,
                )

    raise SSRFBlockedError(f"Exceeded max redirects ({max_redirects})")
