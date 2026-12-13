"""Regression tests for notifications gzip-bomb protection and mcp_benchmark raw-byte / schema bounds."""
import gzip

import pytest

from app.services.mcp_benchmark import (
    _MCPResponseSizeLimitError,
    _read_bounded_body,
    _read_bounded_mcp_sse,
    _skeleton_from_schema,
)
from app.services.notifications import _post, _post_bounded


class _FakeStreamResponse:
    def __init__(self, chunks: list[bytes], *, status_code: int = 200, headers: dict | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeClient:
    def __init__(self, response: _FakeStreamResponse):
        self._response = response

    def stream(self, method, url, content=None, headers=None):
        return self._response


@pytest.mark.asyncio
async def test_notifications_post_bounded_stops_gzip_bomb():
    bomb = gzip.compress(b"A" * 200_000)
    resp = _FakeStreamResponse([bomb], headers={"content-encoding": "gzip"})
    status, text, truncated = await _post_bounded(_FakeClient(resp), "https://example.com", b"{}", {}, max_bytes=128)
    assert status == 200
    assert truncated is True
    assert len(text) == 128

    resp2 = _FakeStreamResponse([bomb], headers={"content-encoding": "gzip"})
    status2, text2 = await _post(_FakeClient(resp2), "https://example.com", b"{}", {}, max_bytes=64)
    assert status2 == 200
    assert len(text2) == 64


@pytest.mark.asyncio
async def test_mcp_read_bounded_body_and_sse_reject_zero_output_compressed_flood():
    # Build compressed stream of repeated empty deflate sync-flush blocks that expand to 0 bytes
    # Valid zlib header followed by repeated empty stored deflate blocks (0 bytes decompressed each)
    flood_chunks = [b"\x78\x9c"] + [b"\x00\x00\x00\xff\xff"] * 30  # 152 raw bytes, 0 decompressed bytes

    resp_body = _FakeStreamResponse(flood_chunks, headers={"content-encoding": "deflate"})
    with pytest.raises(_MCPResponseSizeLimitError):
        await _read_bounded_body(resp_body, max_bytes=64)

    resp_sse = _FakeStreamResponse(flood_chunks, headers={"content-encoding": "deflate"})
    with pytest.raises(_MCPResponseSizeLimitError):
        await _read_bounded_mcp_sse(resp_sse, max_bytes=64)


def test_mcp_skeleton_from_schema_ignores_unhashable_required_entries():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "count": {"type": "integer"}},
        "required": [{"bad": 1}, ["nested"], "name"],
    }
    skeleton = _skeleton_from_schema(schema)
    assert skeleton == {"name": ""}
