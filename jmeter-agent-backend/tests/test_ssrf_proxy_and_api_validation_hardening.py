import asyncio
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.api import data_routes, memory_routes, system_routes
from app.models.schemas import AIChatMessage
from app.services.ai import model_limits
from app.services.ai.adapters import anthropic_adapter as anthropic_mod
from app.services.ai.adapters.anthropic_adapter import AnthropicAdapter
from app.services.ai.adapters.openai_adapter import OpenAIAdapter
from app.services.openapi_importer import OpenAPIImporter, _fields


def test_model_limits_rejects_bool_metadata_ip_and_oversized_response():
    assert model_limits._reported_size({"context_window": True}) is None
    assert model_limits._reported_size({"context_window": 128000}) == 128000
    assert model_limits._reported_size("not-a-dict") is None

    with pytest.raises(ValueError):
        model_limits._validated_api_base("http://169.254.169.254/latest")
    with pytest.raises(ValueError):
        model_limits._validated_api_base("ftp://example.com")

    small_json = b'{"data": [{"id": "custom-model", "context_window": 128000, "padding": "ok"}]}'
    small_transport = httpx.MockTransport(lambda req: httpx.Response(200, content=small_json))
    assert asyncio.run(
        model_limits.detect_context_window(
            {"model": "custom-model", "api_key": "k", "api_base": "https://api.example.com/v1"},
            transport=small_transport,
        )
    ) == 128000

    bom_transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"\xef\xbb\xbf" + small_json))
    assert asyncio.run(
        model_limits.detect_context_window(
            {"model": "custom-model", "api_key": "k", "api_base": "https://api.example.com/v1"},
            transport=bom_transport,
        )
    ) == 128000

    pad = b"a" * (model_limits._MAX_RESPONSE_BYTES + 10)
    big_json = b'{"data": [{"id": "custom-model", "context_window": 128000, "padding": "' + pad + b'"}]}'
    big_transport = httpx.MockTransport(lambda req: httpx.Response(200, content=big_json))
    res = asyncio.run(
        model_limits.detect_context_window(
            {"model": "custom-model", "api_key": "k", "api_base": "https://api.example.com/v1"},
            transport=big_transport,
        )
    )
    assert res is None


def test_anthropic_and_openai_adapter_edge_cases(monkeypatch):
    monkeypatch.setattr(anthropic_mod, "AsyncAnthropic", lambda **kwargs: SimpleNamespace(**kwargs))
    # Malformed URL should not crash __init__ urlparse check
    adapter = AnthropicAdapter(api_key="k", model="claude", api_base="https://bad:[url")
    assert adapter.prompt_caching is False

    # Invalid JSON / non-dict arguments in tool_calls fall back to {}
    msg = AIChatMessage(
        role="assistant",
        content="",
        tool_calls=[
            {"id": "1", "function": {"name": "t1", "arguments": "{bad json"}},
            {"id": "2", "function": {"name": "t2", "arguments": "[1, 2]"}},
        ],
    )
    _, chat = AnthropicAdapter._convert_messages([msg])
    assert chat[0]["content"][0]["input"] == {}
    assert chat[0]["content"][1]["input"] == {}

    # Empty choices in OpenAIAdapter should not raise IndexError
    oa = OpenAIAdapter(api_key="k", model="gpt-4o")
    empty_resp = SimpleNamespace(choices=[], usage=None)

    async def fake_create(_client, _req):
        return empty_resp

    oa._create = fake_create
    assert asyncio.run(oa.chat([AIChatMessage(role="user", content="hi")])) == ""
    tool_resp = asyncio.run(oa.chat_with_tools([AIChatMessage(role="user", content="hi")], []))
    assert tool_resp.text == ""
    assert tool_resp.tool_calls == []


def test_openapi_importer_handles_non_string_meta_and_openapi31_list_type():
    importer = OpenAPIImporter()
    parsed = importer._parse_spec(
        {
            "openapi": "3.1.0",
            "info": {"title": 123, "version": 1.0, "description": None},
            "servers": [{"url": "https://api.example.com"}],
            "paths": {
                "/items": {
                    "get": {
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "name": {"type": ["string", "null"], "enum": ["a", "b"]}
                                            },
                                        }
                                    }
                                },
                            }
                        }
                    }
                }
            },
        },
        "",
    )
    assert parsed.title == "123"
    assert parsed.version == "1.0"
    assert parsed.description == ""

    shape = _fields({"type": ["string", "null"], "enum": ["a", "b"]})
    assert "string | null" in shape


def test_data_routes_invalid_path_and_partial_upload_cleanup(tmp_path):
    with pytest.raises(HTTPException) as exc_info:
        data_routes._data_path("bad\x00path")
    assert exc_info.value.status_code == 400

    class FailingSpool:
        def seek(self, _pos):
            pass

        def read(self, _n=-1):
            raise OSError("disk read failed")

    target = tmp_path / "partial.csv"
    with pytest.raises(OSError):
        data_routes._copy_upload_exclusive(FailingSpool(), str(target))
    assert not target.exists()

    # Normal copy still works
    ok_target = tmp_path / "ok.csv"
    data_routes._copy_upload_exclusive(BytesIO(b"a,b\n1,2\n"), str(ok_target))
    assert ok_target.read_bytes() == b"a,b\n1,2\n"


def test_system_routes_rejects_nul_in_paths():
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            system_routes.update_paths_config(
                {"test_plans_dir": "/tmp/a\x00b", "reports_dir": "/tmp/reports"}
            )
        )
    assert exc_info.value.status_code == 400


def test_memory_routes_decide_hypothesis_returns_404_if_deleted_concurrently(monkeypatch):
    calls = {"n": 0}

    async def fake_get(_hid, *, strict=False):
        calls["n"] += 1
        if calls["n"] == 2:
            assert strict is True
        return SimpleNamespace(id="h1") if calls["n"] == 1 else None

    async def fake_update(_hid, _status, notes=""):
        return True

    monkeypatch.setattr(memory_routes.hypothesis_ledger, "get", fake_get)
    monkeypatch.setattr(memory_routes.hypothesis_ledger, "update_status", fake_update)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            memory_routes.decide_hypothesis(
                "h1", memory_routes.HypothesisDecision(status="confirmed", note="ok")
            )
        )
    assert exc_info.value.status_code == 404
