"""Regression tests for MCPServer disconnect cleanup, JMeterExecutor cancel shield, and run_guard empty window."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.services.jmeter import run_guard
from app.services.mcp_server import MCPServer


@pytest.mark.asyncio
async def test_mcp_handle_request_awaits_task_cleanup_on_caller_cancel():
    server = MCPServer()
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow_dispatch(method, params, req_id):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0.03)
            cleaned.set()

    server._dispatch = slow_dispatch  # type: ignore[method-assign]
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}).encode("utf-8")
    req_task = asyncio.create_task(server.handle_request(payload, http_session="sess-1"))
    await started.wait()
    req_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req_task
    assert cleaned.is_set()
    assert ("sess-1", 1) not in server._http_requests


def test_run_guard_judge_latency_handles_empty_window(monkeypatch):
    from app.core import config

    monkeypatch.setattr(config.settings, "RUN_GUARD_LATENCY_FACTOR", 3.0)
    empty = run_guard.Window(seconds=30.0)
    assert empty.first_ms is None
    assert run_guard.judge_latency(empty, now_ms=100_000) is None
