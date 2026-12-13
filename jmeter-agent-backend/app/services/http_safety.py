"""Shared HTTP/SSRF safety helpers: IP blocking, URL sanitization, and DNS-pinned transports.

Extracted from ``notifications.py`` and ``async_stream_engine.py`` so both webhook delivery
and native streaming load engines share one audited SSRF & DNS-pinning implementation.
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import os
import socket
import ssl
import time
from typing import Any, Optional
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
CLOUD_METADATA_IPS = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
}

_DEFAULT_PER_IP_CONNECT_CAP_SECONDS = 3.0
_DEFAULT_DRAIN_MAX_BYTES = 4096
_DEFAULT_DRAIN_TIMEOUT_SECONDS = 0.1


def _normalize_host(host: str) -> str:
    """Normalize a hostname to lowercase IDNA2008 ASCII matching httpx (preserving trailing dots and IP literals)."""
    cleaned = (host or "").strip().lower()
    if not cleaned:
        return ""
    unbracketed = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    try:
        ipaddress.ip_address(unbracketed)
        return unbracketed
    except ValueError:
        pass
    try:
        raw_host = httpx.URL(f"http://{cleaned}").raw_host
        if raw_host:
            return raw_host.decode("ascii").lower()
    except Exception:
        pass
    try:
        return cleaned.encode("idna").decode("ascii")
    except UnicodeError:
        return cleaned


_LOCAL_NAT64_PREFIX = ipaddress.ip_network("64:ff9b:1::/48")  # RFC 8215 local-use NAT64 prefix
_EMBEDDED_IPV4_96_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),      # RFC 6052 well-known NAT64 prefix
    ipaddress.ip_network("::ffff:0:0:0/96"),   # RFC 2765 SIIT translated IPv4 prefix
)


def _ip_is_blocked(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> bool:
    """Return True if ``ip_obj`` is a cloud metadata IP or (when disallowed) a non-global IP."""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        unscoped = ipaddress.IPv6Address(ip_obj.packed) if ip_obj.scope_id else ip_obj
        if unscoped.ipv4_mapped is not None:
            candidates.append(unscoped.ipv4_mapped)
        if unscoped.sixtofour is not None:
            candidates.append(unscoped.sixtofour)
        if unscoped.teredo is not None:
            candidates.extend(unscoped.teredo)
        if any(unscoped in net for net in _EMBEDDED_IPV4_96_PREFIXES):
            candidates.append(ipaddress.IPv4Address(unscoped.packed[-4:]))
        elif unscoped in _LOCAL_NAT64_PREFIX:
            packed = unscoped.packed
            candidates.append(ipaddress.IPv4Address(packed[-4:]))                  # /96
            if packed[8] == 0:
                candidates.append(ipaddress.IPv4Address(packed[6:8] + packed[9:11]))  # /48
                candidates.append(ipaddress.IPv4Address(packed[7:8] + packed[9:12]))  # /56
                candidates.append(ipaddress.IPv4Address(packed[9:13]))                # /64
    for candidate in candidates:
        if isinstance(candidate, ipaddress.IPv6Address) and candidate.scope_id:
            candidate = ipaddress.IPv6Address(candidate.packed)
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
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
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


def _order_ips_ipv4_first(pinned_ips: tuple[str, ...]) -> tuple[str, ...]:
    """Order pinned IPs with IPv4 first to avoid dual-stack IPv6 blackholes stalling TTFT."""
    v4: list[str] = []
    v6: list[str] = []
    for ip_str in pinned_ips:
        try:
            if ipaddress.ip_address(ip_str).version == 4:
                v4.append(ip_str)
            else:
                v6.append(ip_str)
        except ValueError:
            v6.append(ip_str)
    return tuple(v4 + v6)


def env_proxy_enabled() -> bool:
    """Return True when explicit benchmark proxy opt-in (BENCH_USE_ENV_PROXY) is enabled."""
    return os.environ.get("BENCH_USE_ENV_PROXY", "").strip().lower() in ("1", "true", "yes", "on")


def build_benchmark_ssl_verify() -> ssl.SSLContext | bool:
    """Return an SSLContext honoring SSL_CERT_FILE (or REQUESTS_CA_BUNDLE fallback), otherwise True."""
    env_var = "SSL_CERT_FILE"
    cert_file = os.environ.get("SSL_CERT_FILE", "").strip()
    if not cert_file:
        env_var = "REQUESTS_CA_BUNDLE"
        cert_file = os.environ.get("REQUESTS_CA_BUNDLE", "").strip()
    if not cert_file:
        return True
    if not os.path.isfile(cert_file):
        raise ValueError(f"Configured {env_var} does not exist: {cert_file}")
    try:
        return ssl.create_default_context(cafile=cert_file)
    except Exception as exc:
        raise ValueError(f"Failed to load {env_var} '{cert_file}': {exc}") from exc


def resolve_validated_env_proxy(target_url: str) -> Optional[str]:
    """Return a validated HTTP(S) proxy URL for ``target_url`` when BENCH_USE_ENV_PROXY is enabled.

    Returns ``None`` when env proxy opt-in is disabled, no proxy applies, or ``NO_PROXY`` matches.
    Raises ``ValueError`` if a configured proxy URL is malformed, uses an unsupported scheme,
    cannot be resolved, or resolves to a cloud metadata IP.
    """
    if not env_proxy_enabled():
        return None
    parts = urlsplit((target_url or "").strip())
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not scheme or not host:
        return None
    host_for_bypass = f"[{host}]" if ":" in host else host
    bypass_authority = f"{host_for_bypass}:{parts.port}" if parts.port is not None else host_for_bypass
    if proxy_bypass(bypass_authority) or (":" in host and proxy_bypass(host)):
        return None
    proxies = getproxies()
    raw_proxy = proxies.get(scheme) or proxies.get("all") or ""
    raw_proxy = str(raw_proxy).strip()
    if not raw_proxy:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_proxy):
        raise ValueError("Configured proxy URL contains invalid control characters")
    try:
        p_url = httpx.URL(raw_proxy)
    except Exception as exc:
        raise ValueError("Configured proxy URL is malformed") from exc
    p_scheme = (p_url.scheme or "").lower()
    if p_scheme not in ("http", "https"):
        raise ValueError(f"Unsupported proxy URL scheme '{p_scheme}'; only http and https are allowed")
    if (p_url.username or p_url.password) and p_scheme != "https":
        raise ValueError("Proxy URLs with credentials must use https to avoid cleartext Proxy-Authorization")
    p_host = (p_url.raw_host or b"").decode("ascii", errors="ignore").strip().lower().rstrip(".")
    if not p_host:
        raise ValueError("Configured proxy URL must include a valid hostname")
    p_port = p_url.port or (443 if p_scheme == "https" else 80)
    try:
        addrinfos = socket.getaddrinfo(p_host, p_port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Configured proxy host '{p_host}' could not be resolved") from exc
    if not addrinfos:
        raise ValueError(f"Configured proxy host '{p_host}' resolved to no addresses")
    for _fam, _st, _proto, _canon, sockaddr in addrinfos:
        try:
            ip_obj = ipaddress.ip_address(sockaddr[0])
        except ValueError as exc:
            raise ValueError(f"Configured proxy host '{p_host}' resolved to invalid IP address") from exc
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError(f"Configured proxy host '{p_host}' resolved to a blocked cloud metadata IP address")
    return raw_proxy


async def drain_response_bounded(
    resp: Optional[httpx.Response],
    *,
    raw_iter: Any = None,
    max_bytes: int = _DEFAULT_DRAIN_MAX_BYTES,
    timeout: float = _DEFAULT_DRAIN_TIMEOUT_SECONDS,
) -> None:
    """Quickly drain a small response tail so HTTP/1.1 keep-alive connections return to IDLE.

    Pass ``raw_iter`` when the caller already started ``resp.aiter_raw()`` (e.g. SSE parsing
    that stopped at ``[DONE]``), because httpx sets ``is_stream_consumed=True`` before EOF.
    """
    if resp is None or getattr(resp, "is_closed", False):
        return
    if raw_iter is None:
        if getattr(resp, "is_stream_consumed", False):
            return
        raw_iter = resp.aiter_raw()

    async def _consume() -> None:
        consumed = 0
        async for chunk in raw_iter:
            if not chunk:
                continue
            consumed += len(chunk)
            if consumed >= max_bytes:
                break

    try:
        await asyncio.wait_for(_consume(), timeout=timeout)
    except Exception:
        pass


class _PinnedNetworkBackend:
    """Wrap an httpcore AsyncNetworkBackend so connect_tcp dials only a pre-validated IP.

    The original hostname stays on the HTTP request and TLS ``server_hostname`` so Host
    headers, TLS SNI, and certificate verification continue to validate the real hostname
    while eliminating any second DNS lookup (defending against DNS rebinding).
    """

    def __init__(
        self,
        inner,
        expected_host: str,
        pinned_ips: tuple[str, ...],
        *,
        per_ip_connect_cap: float = _DEFAULT_PER_IP_CONNECT_CAP_SECONDS,
    ):
        self._inner = inner
        self._expected_host = _normalize_host(expected_host)
        self._pinned_ips = _order_ips_ipv4_first(pinned_ips)
        self._per_ip_connect_cap = max(0.2, float(per_ip_connect_cap))

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, **kwargs):
        normalized = _normalize_host(host)
        if normalized != self._expected_host:
            raise httpx.ConnectError(f"Unexpected callback host during connect: {host}")
        last_error: Exception | None = None
        total_ips = len(self._pinned_ips)
        start_mono = time.monotonic()
        total_budget = (
            float(timeout)
            if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and math.isfinite(timeout) and timeout > 0
            else None
        )

        for idx, ip_str in enumerate(self._pinned_ips):
            attempt_timeout = timeout
            if total_ips > 1:
                if total_budget is not None:
                    elapsed = time.monotonic() - start_mono
                    remaining = total_budget - elapsed
                    if remaining <= 0:
                        break
                    # Cap each IP attempt when more candidates remain so one dead/blackholed IP
                    # (e.g. dual-stack IPv6 blackhole) cannot exhaust the entire connect/TTFT budget.
                    if idx < total_ips - 1:
                        attempt_timeout = min(remaining, self._per_ip_connect_cap, max(0.5, total_budget / total_ips))
                    else:
                        attempt_timeout = remaining
                elif idx < total_ips - 1:
                    attempt_timeout = self._per_ip_connect_cap
            try:
                return await self._inner.connect_tcp(
                    ip_str, port, timeout=attempt_timeout, local_address=local_address, **kwargs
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
    verify: ssl.SSLContext | bool = True,
    proxy: Optional[str] = None,
    trust_env: Optional[bool] = None,
) -> httpx.AsyncHTTPTransport:
    """Build an ``httpx.AsyncHTTPTransport`` pinned to pre-validated IPs (or validated explicit proxy).

    When ``fail_closed`` is True (default), raises ``RuntimeError`` if httpx internals
    do not expose ``_pool._network_backend`` rather than silently falling back to unpinned DNS.
    """
    transport_kwargs: dict = {"verify": verify}
    if trust_env is not None:
        transport_kwargs["trust_env"] = trust_env
    if limits is not None:
        transport_kwargs["limits"] = limits
    if proxy:
        try:
            proxy_scheme = httpx.URL(proxy).scheme.lower()
        except Exception as exc:
            raise ValueError("Invalid proxy URL") from exc
        if isinstance(verify, ssl.SSLContext) and proxy_scheme == "https":
            try:
                transport_kwargs["proxy"] = httpx.Proxy(url=proxy, ssl_context=verify)
            except TypeError:
                transport_kwargs["proxy"] = proxy
        else:
            transport_kwargs["proxy"] = proxy
        return httpx.AsyncHTTPTransport(**transport_kwargs)

    transport = httpx.AsyncHTTPTransport(**transport_kwargs)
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
