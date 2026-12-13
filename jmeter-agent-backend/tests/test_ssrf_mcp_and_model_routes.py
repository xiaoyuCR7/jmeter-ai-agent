"""Regression tests for IPv6-embedded metadata SSRF, MCP async transport setup, and model_routes TOCTOU."""

from __future__ import annotations

import asyncio
import ipaddress
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import model_routes
from app.models.schemas import AIModelConfig
from app.services import http_safety, mcp_benchmark


@pytest.mark.parametrize(
    "ip_text",
    [
        "64:ff9b::169.254.169.254",                 # RFC 6052 NAT64 -> AWS/GCP IMDS
        "64:ff9b:1::169.254.169.254",               # RFC 8215 local-use NAT64 /96 -> IMDS
        "64:ff9b:1:0:a9:fea9:fe00:0",               # RFC 8215 local-use NAT64 /64 -> IMDS
        "64:ff9b:1:a9:fe:a9fe:0:0",                 # RFC 8215 local-use NAT64 /56 -> IMDS
        "64:ff9b:1:a9fe:a9:fe00:0:0",               # RFC 8215 local-use NAT64 /48 -> IMDS
        "64:ff9b::169.254.170.2",                   # NAT64 -> AWS ECS metadata
        "64:ff9b::100.100.100.200",                 # NAT64 -> Alibaba metadata
        "::ffff:0:169.254.169.254",                 # RFC 2765 SIIT -> IMDS
        "2002:a9fe:a9fe::1",                        # 6to4 -> 169.254.169.254
        "2001:0000:4136:e378:8000:63bf:5601:5601",  # Teredo -> client 169.254.169.254
    ],
)
def test_ipv6_embedded_cloud_metadata_blocked_even_when_allow_private(ip_text: str):
    ip_obj = ipaddress.ip_address(ip_text)
    assert http_safety._ip_is_blocked(ip_obj, allow_private=True) is True


def test_ipv6_embedded_public_ip_still_allowed_when_allow_private():
    ip_obj = ipaddress.ip_address("64:ff9b::93.184.216.34")
    assert http_safety._ip_is_blocked(ip_obj, allow_private=True) is False


@pytest.mark.asyncio
async def test_discover_mcp_server_offloads_transport_creation(monkeypatch):
    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(mcp_benchmark.asyncio, "to_thread", _spy_to_thread)
    monkeypatch.setattr(
        mcp_benchmark,
        "resolve_and_validate_mcp_target_url",
        lambda url, **kw: ("https://example.com/mcp", ["93.184.216.34"]),
    )

    class _StopEarly(RuntimeError):
        pass

    def _fake_build(*args, **kwargs):
        raise _StopEarly("stop after offload check")

    monkeypatch.setattr(mcp_benchmark, "_build_pinned_stream_transport", _fake_build)

    with pytest.raises(_StopEarly):
        await mcp_benchmark.discover_mcp_server("https://example.com/mcp")

    assert "_fake_build" in to_thread_calls


@pytest.mark.asyncio
async def test_add_model_config_does_not_resurrect_deleted_model_with_masked_key(monkeypatch):
    stored = [
        {
            "id": "m1",
            "name": "Model 1",
            "provider": "openai",
            "adapter_type": "openai_compatible",
            "model": "gpt-4o",
            "api_key": "sk-secret-key",
            "api_base": "https://api.openai.com/v1",
            "enabled": True,
        }
    ]
    saved_snapshots: list[list[dict]] = []

    monkeypatch.setattr(model_routes, "_load_writable_model_configs", lambda: list(stored))
    monkeypatch.setattr(model_routes, "save_user_model_configs", lambda cfgs: saved_snapshots.append(list(cfgs)))
    monkeypatch.setattr(model_routes.AIAdapterFactory, "invalidate", AsyncMock())

    async def _delete_during_probe(merged):
        stored.clear()
        return merged

    monkeypatch.setattr(model_routes, "_fill_context_window", _delete_during_probe)

    model = AIModelConfig(
        id="m1",
        name="Model 1 Edited",
        provider="openai",
        adapter_type="openai_compatible",
        model="gpt-4o",
        api_key="***",
        api_base="https://api.openai.com/v1",
        enabled=True,
    )

    with pytest.raises(HTTPException) as exc_info:
        await model_routes.add_model_config(model)

    assert exc_info.value.status_code == 404
    assert saved_snapshots == []
