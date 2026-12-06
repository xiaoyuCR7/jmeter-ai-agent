"""Portable tests for PR-I: MCP Streamable-HTTP discovery, zero-Groovy JMX template, and native async_stream MCP benchmarking."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import pytest

from app.core.config import settings
from app.models.db import init_db
from app.models.schemas import TestExecutionStatus
from app.services.ai.agent.tools.benchmark import (
    generate_mcp_test_plan,
    inspect_mcp_server,
    run_mcp_benchmark,
)
from app.services.execution_lifecycle import execution_lifecycle
from app.services.jmeter import jmx_lint, script_risk
from app.services.jmeter.mcp_template import generate_mcp_jmx


@pytest.fixture
def mock_mcp_server():
    """Local Streamable-HTTP MCP server supporting initialize, tools/list, tools/call (JSON, SSE, JSON-RPC error, isError, 302)."""
    stats = {
        "initialize": 0,
        "initialized": 0,
        "tools_list": 0,
        "tools_call": 0,
        "seen_sessions": set(),
        "seen_auth": [],
        "sink_hits": 0,
    }

    class SinkHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _hit(self):
            stats["sink_hits"] += 1
            self.send_response(200)
            self.end_headers()

        do_GET = do_POST = _hit

    sink = ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
    sink_port = sink.server_address[1]
    threading.Thread(target=sink.serve_forever, daemon=True).start()

    class MCPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send_json(self, status: int, body: dict, *, session_id: str | None = None):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if session_id:
                self.send_header("Mcp-Session-Id", session_id)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{sink_port}/leaked")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            auth = self.headers.get("Authorization")
            if auth:
                stats["seen_auth"].append(auth)
            req = json.loads(raw)
            method = req.get("method")
            req_id = req.get("id")
            sid = self.headers.get("Mcp-Session-Id")
            if sid:
                stats["seen_sessions"].add(sid)

            if method == "initialize":
                stats["initialize"] += 1
                new_sid = f"sess-{stats['initialize']}"
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "serverInfo": {"name": "mock-mcp", "version": "0.1.0"},
                            "capabilities": {"tools": {}},
                        },
                    },
                    session_id=new_sid,
                )
                return

            if method == "notifications/initialized":
                stats["initialized"] += 1
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if method == "tools/list":
                stats["tools_list"] += 1
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "echo",
                                    "description": "Echo text",
                                    "annotations": {"readOnlyHint": True},
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"text": {"type": "string", "default": "hi"}},
                                        "required": ["text"],
                                    },
                                },
                                {
                                    "name": "sse_echo",
                                    "description": "SSE echo",
                                    "inputSchema": {"type": "object", "properties": {}},
                                },
                            ]
                        },
                    },
                )
                return

            if method == "tools/call":
                stats["tools_call"] += 1
                name = (req.get("params") or {}).get("name")
                if name == "echo":
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                        },
                    )
                    return
                if name == "sse_echo":
                    payload = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"content": [{"type": "text", "text": "sse-ok"}], "isError": False},
                        }
                    )
                    sse_bytes = f"event: message\ndata: {payload}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse_bytes)))
                    self.end_headers()
                    self.wfile.write(sse_bytes)
                    return
                if name == "fail_rpc":
                    self._send_json(
                        200,
                        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "boom"}},
                    )
                    return
                if name == "fail_tool":
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"content": [{"type": "text", "text": "bad"}], "isError": True},
                        },
                    )
                    return

            self._send_json(400, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}", stats
    finally:
        server.shutdown()
        sink.shutdown()


@pytest.mark.asyncio
async def test_inspect_mcp_server_is_read_only_and_generates_skeletons(mock_mcp_server):
    base_url, stats = mock_mcp_server
    info = await inspect_mcp_server(f"{base_url}/mcp", api_key="secret-disc-token")
    assert info["server_info"]["name"] == "mock-mcp"
    assert info["total_tools"] == 2
    assert info["tools"][0]["name"] == "echo"
    assert info["safe_skeleton"] and info["safe_skeleton"][0]["name"] == "echo" and info["safe_skeleton"][0]["arguments"] == {"text": "hi"}
    assert stats["tools_call"] == 0
    assert set(stats["seen_auth"]) == {"Bearer secret-disc-token"} and len(stats["seen_auth"]) == 3
    assert "secret-disc-token" not in json.dumps(info)


@pytest.mark.asyncio
async def test_inspect_mcp_server_blocks_metadata_and_cleartext_non_loopback():
    with pytest.raises(ValueError, match="metadata|blocked|Refusing"):
        await inspect_mcp_server("http://169.254.169.254/mcp")
    with pytest.raises(ValueError, match="Custom Host header"):
        await inspect_mcp_server("http://127.0.0.1:9999/mcp", headers={"Host": "evil.internal"})


@pytest.mark.asyncio
async def test_generate_mcp_test_plan_is_zero_groovy_and_never_persists_secrets(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    res = await generate_mcp_test_plan(
        target_url="http://127.0.0.1:8080/mcp?token=topsecret",
        tool_calls=[{"name": "echo", "arguments": {"text": "hello"}, "weight": 2}],
        concurrency=3,
        duration_seconds=10,
        headers={"Authorization": "Bearer super-secret-val", "X-Custom": "secret-hdr-val"},
    )
    jmx_path = Path(res["jmx_path"])
    assert jmx_path.is_file()
    xml_text = jmx_path.read_text(encoding="utf-8")
    assert jmx_lint.lint(xml_text) == []
    assert script_risk.scan(xml_text.encode("utf-8")) == []
    assert "super-secret-val" not in xml_text
    assert "secret-hdr-val" not in xml_text
    assert "topsecret" not in xml_text
    assert "${__P(" in xml_text


@pytest.mark.asyncio
async def test_run_mcp_benchmark_native_session_modes_and_error_detection(mock_mcp_server, tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    base_url, stats = mock_mcp_server

    # 1. Healthy JSON + SSE calls in reuse_session mode with credential zero-persistence check
    res = await run_mcp_benchmark(
        target_url=f"{base_url}/mcp",
        tool_calls=[
            {"name": "echo", "arguments": {"text": "ping"}, "weight": 1},
            {"name": "sse_echo", "arguments": {}, "weight": 1},
        ],
        engine="async_stream",
        concurrency=2,
        duration_seconds=1,
        session_mode="reuse_session",
        api_key="mcp-live-secret-999",
    )
    execution = await execution_lifecycle.wait(res["execution_id"])
    assert execution.status == TestExecutionStatus.COMPLETED
    assert execution.summary is not None
    assert execution.summary.total_requests >= 2
    assert execution.summary.error_rate == 0.0

    run_dir = Path(execution.report_dir)
    for fname in ("snapshot.workload.json", "result.jtl", "stream_metrics.jsonl"):
        content = (run_dir / fname).read_text(encoding="utf-8")
        assert "mcp-live-secret-999" not in content
    stream_lines = [json.loads(line) for line in (run_dir / "stream_metrics.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r["kind"] == "mcp" and r["label"] == "mcp:echo" for r in stream_lines)
    assert any(r["kind"] == "mcp" and r["label"] == "mcp:sse_echo" for r in stream_lines)
    # reuse_session should initialize roughly once per VU (2 VUs), far fewer than total calls
    assert stats["initialize"] <= 4

    # 2. JSON-RPC error (-32000) and result.isError=true must be marked as failures despite HTTP 200
    res_err = await run_mcp_benchmark(
        target_url=f"{base_url}/mcp",
        tool_calls=[
            {"name": "fail_rpc", "arguments": {}, "weight": 1},
            {"name": "fail_tool", "arguments": {}, "weight": 1},
        ],
        engine="async_stream",
        concurrency=2,
        duration_seconds=1,
        session_mode="new_session_per_request",
    )
    exec_err = await execution_lifecycle.wait(res_err["execution_id"])
    assert exec_err.status == TestExecutionStatus.COMPLETED
    assert exec_err.summary is not None
    assert exec_err.summary.error_rate == 100.0
    err_records = [
        json.loads(line)
        for line in (Path(exec_err.report_dir) / "stream_metrics.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    codes = {r.get("protocol_error_code") for r in err_records}
    assert "jsonrpc_-32000" in codes
    assert "tool_is_error" in codes

    # 3. 3xx redirect must be blocked without contacting sink
    res_redir = await run_mcp_benchmark(
        target_url=f"{base_url}/redirect",
        tool_calls=[{"name": "echo", "arguments": {}}],
        engine="async_stream",
        concurrency=1,
        duration_seconds=1,
    )
    exec_redir = await execution_lifecycle.wait(res_redir["execution_id"])
    assert exec_redir.status == TestExecutionStatus.COMPLETED
    assert stats["sink_hits"] == 0
    redir_records = [
        json.loads(line)
        for line in (Path(exec_redir.report_dir) / "stream_metrics.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("protocol_error_code") == "redirect_blocked" for r in redir_records)


def test_mcp_template_rejects_empty_tools_and_userinfo():
    with pytest.raises(ValueError, match="non-empty"):
        generate_mcp_jmx("http://127.0.0.1:8080/mcp", [])
    with pytest.raises(ValueError, match="embedded credentials"):
        generate_mcp_jmx("http://user:pass@127.0.0.1:8080/mcp", [{"name": "echo"}])
