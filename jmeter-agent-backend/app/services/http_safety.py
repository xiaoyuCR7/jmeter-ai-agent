"""Shared HTTP/SSRF safety helpers: IP blocking, URL sanitization, and DNS-pinned transports.

Extracted from ``notifications.py`` and ``async_stream_engine.py`` so both webhook delivery
and native streaming load engines share one audited SSRF & DNS-pinning implementation.
"""

from __future__ import annotations

import ipaddress
from typing import Optional
from urllib.parse import urlsplit

import httpx

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
CLOUD_METADATA_IPS = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("fd00:ec2::254"),
}


def _ip_is_blocked(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> bool:
    """Return True if ``ip_obj`` is a cloud metadata IP or (when disallowed) a non-global IP."""
    candidates = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        candidates.append(ip_obj.ipv4_mapped)
    for candidate in candidates:
        if candidate in CLOUD_METADATA_IPS:
            return True
        if not allow_private and (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
            or not candidate.is_global
        ):
            return True
    return False


def sanitize_url(url: str) -> str:
    """Return ``scheme://host[:port]/path`` with query, fragment, and userinfo stripped."""
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.hostname:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    path = parts.path or "/"
    return f"{parts.scheme.lower()}://{netloc}{path}"


class _PinnedNetworkBackend:
    """Wrap an httpcore AsyncNetworkBackend so connect_tcp dials only a pre-validated IP.

    The original hostname stays on the HTTP request and TLS ``server_hostname`` so Host
    headers, TLS SNI, and certificate verification continue to validate the real hostname
    while eliminating any second DNS lookup (defending against DNS rebinding).
    """

    def __init__(self, inner, expected_host: str, pinned_ips: tuple[str, ...]):
        self._inner = inner
        self._expected_host = expected_host.strip().lower().rstrip(".")
        self._pinned_ips = pinned_ips

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, **kwargs):
        normalized = (host or "").strip().lower().rstrip(".")
        if normalized != self._expected_host:
            raise httpx.ConnectError(f"Unexpected callback host during connect: {host}")
        last_error: Exception | None = None
        for ip_str in self._pinned_ips:
            try:
                return await self._inner.connect_tcp(
                    ip_str, port, timeout=timeout, local_address=local_address, **kwargs
                )
            except Exception as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpx.ConnectError("No validated callback IP addresses available")

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _build_pinned_transport(
    expected_host: str,
    pinned_ips: tuple[str, ...],
    *,
    limits: Optional[httpx.Limits] = None,
    fail_closed: bool = True,
) -> httpx.AsyncHTTPTransport:
    """Build an ``httpx.AsyncHTTPTransport`` pinned to pre-validated IPs.

    When ``fail_closed`` is True (default), raises ``RuntimeError`` if httpx internals
    do not expose ``_pool._network_backend`` rather than silently falling back to unpinned DNS.
    """
    transport = httpx.AsyncHTTPTransport(limits=limits) if limits is not None else httpx.AsyncHTTPTransport()
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None) if pool is not None else None
    if backend is None:
        if fail_closed:
            raise RuntimeError(
                "SSRF DNS pinning unavailable: httpx AsyncHTTPTransport does not expose _pool._network_backend"
            )
        return transport
    pool._network_backend = _PinnedNetworkBackend(backend, expected_host, pinned_ips)
    return transport
