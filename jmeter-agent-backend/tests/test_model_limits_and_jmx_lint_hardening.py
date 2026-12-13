"""Regression tests for model_limits bounded decompression and jmx_lint type safety."""

import gzip
import zlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from app.services.ai import model_limits
from app.services.jmeter import jmx_lint

_REAL_LOAD_CHECK = jmx_lint.load_check


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes, chunk_size: int = 1024):
        self._data = data
        self._chunk_size = chunk_size

    async def __aiter__(self):
        for i in range(0, len(self._data), self._chunk_size):
            yield self._data[i : i + self._chunk_size]


@pytest.mark.asyncio
async def test_get_bounded_json_rejects_gzip_bomb():
    oversized_plain = b' ' * (model_limits._MAX_RESPONSE_BYTES + 1024) + b'{}'
    compressed = gzip.compress(oversized_plain)
    assert len(compressed) < 64 * 1024

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'},
            stream=_ChunkStream(compressed),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match='exceeded maximum allowed size'):
            await model_limits._get_bounded_json(client, 'https://api.example.com/v1/models', {})


@pytest.mark.asyncio
async def test_get_bounded_json_accepts_valid_gzip_within_limit():
    payload = {'data': [{'id': 'test-model', 'context_window': 128000}]}
    compressed = gzip.compress(json.dumps(payload).encode('utf-8'))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get('accept-encoding') == 'identity'
        return httpx.Response(
            200,
            headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'},
            stream=_ChunkStream(compressed),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        parsed = await model_limits._get_bounded_json(client, 'https://api.example.com/v1/models', {})
    assert parsed == payload


@pytest.mark.asyncio
async def test_get_bounded_json_rejects_unsupported_encoding():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={'Content-Encoding': 'br', 'Content-Type': 'application/json'},
            stream=_ChunkStream(b'{}'),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match='Unsupported Content-Encoding'):
            await model_limits._get_bounded_json(client, 'https://api.example.com/v1/models', {})


def test_jmx_lint_handles_none_and_non_string_without_type_error():
    for bad in (None, 12345, {'xml': '<jmeterTestPlan/>'}):
        issues = jmx_lint.lint(bad)
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert issues[0]['code'] == 'invalid_xml'


def test_jmx_load_check_handles_none_without_type_error():
    fake_executor = SimpleNamespace(jmeter_path='/usr/bin/jmeter')
    with patch('app.services.jmeter.executor.get_executor', return_value=fake_executor):
        result = _REAL_LOAD_CHECK(None)  # type: ignore[arg-type]
    assert result['checked'] is True
    assert result['ok'] is False
    assert result['error']


@pytest.mark.asyncio
async def test_get_bounded_json_accepts_raw_deflate_and_rejects_bomb():
    payload = {'data': [{'id': 'raw-deflate-model', 'context_window': 65536}]}
    comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = comp.compress(json.dumps(payload).encode('utf-8')) + comp.flush()

    def ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={'Content-Encoding': 'deflate', 'Content-Type': 'application/json'},
            stream=_ChunkStream(raw_deflate, chunk_size=1),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        parsed = await model_limits._get_bounded_json(client, 'https://api.example.com/v1/models', {})
    assert parsed == payload

    bomb_comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    bomb = bomb_comp.compress(b' ' * (model_limits._MAX_RESPONSE_BYTES + 1024) + b'{}') + bomb_comp.flush()

    def bomb_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={'Content-Encoding': 'deflate', 'Content-Type': 'application/json'},
            stream=_ChunkStream(bomb),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(bomb_handler)) as client:
        with pytest.raises(ValueError, match='exceeded maximum allowed size'):
            await model_limits._get_bounded_json(client, 'https://api.example.com/v1/models', {})


@pytest.mark.asyncio
async def test_get_bounded_json_parses_prebuffered_gzip_without_double_decompress():
    import gzip
    payload = b'{"data":[{"id":"custom-model","context_length":128000}]}'
    gz = gzip.compress(payload)

    class _PrebufferedClient:
        def __init__(self, resp):
            self._resp = resp

        def stream(self, method, url, headers=None):
            resp = self._resp
            class _Ctx:
                async def __aenter__(self_inner):
                    return resp
                async def __aexit__(self_inner, exc_type, exc, tb):
                    return False
            return _Ctx()

    resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=gz,
        request=httpx.Request("GET", "https://example.com/v1/models"),
    )
    assert resp.is_stream_consumed
    data = await model_limits._get_bounded_json(_PrebufferedClient(resp), "https://example.com/v1/models", {})
    assert data == {"data": [{"id": "custom-model", "context_length": 128000}]}

    oversized = httpx.Response(
        200,
        content=b"x" * (model_limits._MAX_RESPONSE_BYTES + 1),
        request=httpx.Request("GET", "https://example.com/v1/models"),
    )
    with pytest.raises(ValueError, match="exceeded maximum allowed size"):
        await model_limits._get_bounded_json(_PrebufferedClient(oversized), "https://example.com/v1/models", {})
