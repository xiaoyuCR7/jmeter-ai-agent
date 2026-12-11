"""Regression tests for cloud metadata IP blocking (including Alibaba 100.100.100.200), IDNA2008 pinning, and FQDN trailing dots."""

import ipaddress
import socket
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.http_safety import _PinnedNetworkBackend, _ip_is_blocked
from app.services.openapi_importer import OpenAPIImporter


@pytest.mark.parametrize(
    "url",
    [
        "http://100.100.100.200/latest/meta-data/",
        "http://[::ffff:100.100.100.200]/latest/meta-data/",
    ],
)
@pytest.mark.asyncio
async def test_url_import_blocks_alibaba_metadata_ip_literals(monkeypatch, url):
    def forbidden_client(**kwargs):
        raise AssertionError("httpx.AsyncClient must not be created for blocked metadata IPs")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    result = await OpenAPIImporter().import_from_url(url)
    assert not result.success
    assert "cloud metadata" in result.error.lower()


@pytest.mark.asyncio
async def test_url_import_blocks_dns_resolving_to_alibaba_metadata(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.100.100.200", port)),
        ],
    )

    def forbidden_client(**kwargs):
        raise AssertionError("httpx.AsyncClient must not be created when DNS resolves to metadata IP")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    result = await OpenAPIImporter().import_from_url("https://metadata.invalid/openapi.json")
    assert not result.success
    assert "cloud metadata" in result.error.lower()


def test_private_ips_remain_allowed_when_allow_private_is_true():
    assert _ip_is_blocked(ipaddress.ip_address("100.100.100.200"), allow_private=True) is True
    assert _ip_is_blocked(ipaddress.ip_address("10.0.0.15"), allow_private=True) is False
    assert _ip_is_blocked(ipaddress.ip_address("192.168.1.10"), allow_private=True) is False


@pytest.mark.parametrize(
    "url,expected_wire_host",
    [
        ("https://bücher.de/spec", "xn--bcher-kva.de"),
        ("https://xn--bcher-kva.de/spec", "xn--bcher-kva.de"),
        ("https://faß.de/spec", "xn--fa-hia.de"),
        ("https://xn--fa-hia.de/spec", "xn--fa-hia.de"),
        ("https://api.example.com./spec", "api.example.com."),
    ],
)
@pytest.mark.asyncio
async def test_pinned_network_backend_and_dns_match_httpx_idna2008_and_fqdn_trailing_dot(
    monkeypatch, url, expected_wire_host
):
    parsed = OpenAPIImporter._spec_url(url)
    seen_hosts: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        seen_hosts.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    ips = OpenAPIImporter._resolve_spec_ips(parsed)
    assert ips == ("93.184.216.34",)
    assert seen_hosts == [expected_wire_host]

    # Verify both parsed.host (unicode) and _ascii_host(parsed) (wire ASCII) match httpcore connect_tcp.
    for expected_arg in (parsed.host, OpenAPIImporter._ascii_host(parsed)):
        inner = AsyncMock()
        inner.connect_tcp.return_value = "stream"
        backend = _PinnedNetworkBackend(inner, expected_arg, ips)

        stream = await backend.connect_tcp(expected_wire_host, 443)
        assert stream == "stream"
        inner.connect_tcp.assert_awaited_once()
        assert inner.connect_tcp.call_args.args[0] == "93.184.216.34"
        assert inner.connect_tcp.call_args.args[1] == 443
