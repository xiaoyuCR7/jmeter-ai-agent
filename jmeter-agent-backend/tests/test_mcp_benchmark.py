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


def test_mcp_template_security_and_structural_controls():
    # 1. Credential headers must be rejected for non-loopback HTTP and HTTPS targets
    for remote_url in ("http://mcp.example.com/mcp", "https://mcp.example.com/mcp"):
        with pytest.raises(ValueError, match="credential-bearing header"):
            generate_mcp_jmx(
                remote_url,
                [{"name": "echo"}],
                headers={"Authorization": "Bearer secret"},
                pinned_ips=("93.184.216.34",),
            )
    # 2. Non-credential custom header on remote target with pinned_ips emits DNSCacheManager & multiline regex
    xml_text = generate_mcp_jmx(
        "https://mcp.example.com/mcp",
        [{"name": "heavy", "weight": 6}, {"name": "light", "weight": 2}],
        headers={"X-Trace-Source": "bench"},
        pinned_ips=("93.184.216.34",),
        session_mode="new_session_per_request",
    )
    assert jmx_lint.lint(xml_text) == []
    assert script_risk.scan(xml_text.encode("utf-8")) == []
    assert "DNSCacheManager" in xml_text
    assert "93.184.216.34" in xml_text
    assert "(?im)^Mcp-Session-Id:" in xml_text
    assert "JSONPathAssertion" in xml_text
    assert "IfController" in xml_text
    assert "Weight x3 (heavy)" in xml_text
    # Separate initialize handshake per tool call in new_session_per_request mode
    assert xml_text.count('testname="mcp-lifecycle:initialize"') == 2


@pytest.mark.asyncio
async def test_mcp_discovery_pagination_handshake_failure_and_policy_api_key_env(tmp_path, monkeypatch):
    state = {"fail_initialized": False, "deleted_sessions": []}

    class PagedMCPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send_json(self, status: int, body: dict, *, sid: str | None = None):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if sid:
                self.send_header("Mcp-Session-Id", sid)
            self.end_headers()
            self.wfile.write(raw)

        def do_DELETE(self):
            sid = self.headers.get("Mcp-Session-Id")
            if sid:
                state["deleted_sessions"].append(sid)
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            method, rid = req.get("method"), req.get("id")
            if method == "initialize":
                return self._send_json(
                    200,
                    {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-03-26", "serverInfo": {"name": "paged", "version": "1"}}},
                    sid="disc-sess-1",
                )
            if method == "notifications/initialized":
                if state["fail_initialized"]:
                    return self._send_json(503, {"error": "unavailable"})
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method == "tools/list":
                cursor = (req.get("params") or {}).get("cursor")
                if cursor is None:
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "tools": [{"name": "tool_page_1", "annotations": {"readOnlyHint": True}}],
                                "nextCursor": "page-2",
                            },
                        },
                    )
                if cursor == "page-2":
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "tools": [{"name": "tool_page_2", "annotations": {"readOnlyHint": True}}],
                            },
                        },
                    )
            return self._send_json(400, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), PagedMCPHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 1. Follows nextCursor across pages and cleans up session via DELETE
        info = await inspect_mcp_server(f"http://127.0.0.1:{port}/mcp")
        assert info["total_tools"] == 2
        assert info["pages_fetched"] == 2
        assert info["truncated"] is False
        assert [t["name"] for t in info["tools"]] == ["tool_page_1", "tool_page_2"]
        assert "disc-sess-1" in state["deleted_sessions"]

        # 2. Failed notifications/initialized aborts discovery
        state["fail_initialized"] = True
        with pytest.raises(ValueError, match="HTTP 503"):
            await inspect_mcp_server(f"http://127.0.0.1:{port}/mcp")
        state["fail_initialized"] = False

        # 3. Policy allowed_api_key_envs is enforced on read-risk inspect_mcp_server
        policy_file = tmp_path / "policy.yaml"
        policy_file.write_text(
            "allowed_hosts:\n  - '127.0.0.1'\nallowed_api_key_envs:\n  - 'BENCH_ALLOWED_KEY'\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
        monkeypatch.setenv("BENCH_FORBIDDEN_KEY", "should-not-be-used")
        monkeypatch.setenv("BENCH_ALLOWED_KEY", "allowed-token")
        with pytest.raises(ValueError, match="allowed_api_key_envs"):
            await inspect_mcp_server(f"http://127.0.0.1:{port}/mcp", api_key_env="BENCH_FORBIDDEN_KEY")
        ok_info = await inspect_mcp_server(f"http://127.0.0.1:{port}/mcp", api_key_env="BENCH_ALLOWED_KEY")
        assert ok_info["total_tools"] == 2
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_mcp_native_sse_keepopen_malformed_gzip_envelope_and_session_delete(tmp_path, monkeypatch):
    import time

    await init_db()
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))

    release_keepopen = threading.Event()
    stream_entered = threading.Event()
    stats = {
        "deleted": [],
        "delete_versions": [],
        "notif_versions": [],
        "tool_versions": [],
        "tool_calls_after_bad_init": 0,
        "fail_init_notif": False,
        "slow_delete_s": 0.0,
    }

    class EdgeMCPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send_json(self, status: int, body: dict, *, sid: str | None = None):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if sid:
                self.send_header("Mcp-Session-Id", sid)
            self.end_headers()
            self.wfile.write(raw)

        def do_DELETE(self):
            sid = self.headers.get("Mcp-Session-Id")
            if sid:
                stats["deleted"].append(sid)
            stats["delete_versions"].append(self.headers.get("MCP-Protocol-Version"))
            if stats["slow_delete_s"] > 0:
                time.sleep(stats["slow_delete_s"])
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            method, rid = req.get("method"), req.get("id")
            if method == "initialize":
                return self._send_json(
                    200,
                    {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18"}},
                    sid=f"s-{rid}",
                )
            if method == "notifications/initialized":
                stats["notif_versions"].append(self.headers.get("MCP-Protocol-Version"))
                if stats["fail_init_notif"]:
                    return self._send_json(503, {"error": "not_ready"})
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method == "tools/call":
                stats["tool_versions"].append(self.headers.get("MCP-Protocol-Version"))
                if stats["fail_init_notif"]:
                    stats["tool_calls_after_bad_init"] += 1
                name = (req.get("params") or {}).get("name")
                if name == "keepopen_sse":
                    # Sends a server-initiated JSON-RPC request with the SAME numeric id first,
                    # then the real response using CR-only line endings, then holds stream open until released.
                    srv_req = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "ping", "params": {}})
                    ev = json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "fast"}]}}
                    )
                    chunk = f"data: {srv_req}\r\rdata: {ev}\r\r".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    try:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                        stream_entered.set()
                        release_keepopen.wait(timeout=5.0)
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                if name == "unterminated_sse":
                    # EOF without trailing blank line must be discarded and marked stream_truncated
                    ev = json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "partial"}]}}
                    )
                    body = f"data: {ev}".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if name == "bad_gzip":
                    bad = b"not-valid-gzip-bytes"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(bad)))
                    self.end_headers()
                    self.wfile.write(bad)
                    return
                if name == "empty_obj":
                    return self._send_json(200, {})
                if name == "wrong_id_json":
                    return self._send_json(
                        200,
                        {"jsonrpc": "2.0", "id": rid + 999, "result": {"content": [{"type": "text", "text": "wrong"}]}},
                    )
                if name == "wrong_id_sse":
                    ev = json.dumps(
                        {"jsonrpc": "2.0", "id": rid + 999, "result": {"content": [{"type": "text", "text": "wrong"}]}}
                    )
                    body = f"data: {ev}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            return self._send_json(400, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), EdgeMCPHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 1. Keep-open SSE completes while stream is STILL held open, skips server-initiated request with same id,
        #    handles CR-only endings, excludes slow DELETE from tool latency, and sends negotiated MCP-Protocol-Version
        #    (requesting 2025-03-26 while server negotiates 2025-06-18).
        stats["slow_delete_s"] = 0.25
        try:
            ex1 = await execution_lifecycle.submit_native_workload(
                {
                    "workload_kind": "mcp",
                    "target_url": f"http://127.0.0.1:{port}/mcp",
                    "protocol": "mcp_streamable_http",
                    "protocol_version": "2025-03-26",
                    "session_mode": "new_session_per_request",
                    "tool_calls": [{"name": "keepopen_sse", "arguments": {}, "weight": 1}],
                    "concurrency": 1,
                    "duration_seconds": 10.0,
                    "iterations": 1,
                    "request_timeout_seconds": 2.0,
                },
                engine="async_stream",
                project_id="default",
            )
            ex1_done = await execution_lifecycle.wait(ex1.id)
            assert stream_entered.is_set()
            assert not release_keepopen.is_set()  # Completed while server stream was still open
            assert ex1_done.status == TestExecutionStatus.COMPLETED
            assert ex1_done.summary is not None and ex1_done.summary.total_requests == 1
            assert ex1_done.summary.error_rate == 0.0
            recs1 = [
                json.loads(line)
                for line in (Path(ex1_done.report_dir) / "stream_metrics.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            # Tool latency must exclude the 250ms slow DELETE cleanup
            assert recs1[0]["total_ms"] < 200.0
            assert len(stats["deleted"]) >= 1
            assert "2025-06-18" in stats["notif_versions"]
            assert "2025-06-18" in stats["tool_versions"]
            assert "2025-06-18" in stats["delete_versions"]
        finally:
            stats["slow_delete_s"] = 0.0
            release_keepopen.set()

        # 2. Deterministic 5-iteration run covering malformed gzip, empty {}, wrong JSON id, wrong SSE id, and unterminated SSE
        ex2 = await execution_lifecycle.submit_native_workload(
            {
                "workload_kind": "mcp",
                "target_url": f"http://127.0.0.1:{port}/mcp",
                "protocol": "mcp_streamable_http",
                "protocol_version": "2025-03-26",
                "session_mode": "reuse_session",
                "tool_calls": [
                    {"name": "bad_gzip", "arguments": {}, "weight": 1},
                    {"name": "empty_obj", "arguments": {}, "weight": 1},
                    {"name": "wrong_id_json", "arguments": {}, "weight": 1},
                    {"name": "wrong_id_sse", "arguments": {}, "weight": 1},
                    {"name": "unterminated_sse", "arguments": {}, "weight": 1},
                ],
                "concurrency": 1,
                "duration_seconds": 15.0,
                "iterations": 5,
                "request_timeout_seconds": 5.0,
            },
            engine="async_stream",
            project_id="default",
        )
        ex2_done = await execution_lifecycle.wait(ex2.id)
        assert ex2_done.status == TestExecutionStatus.COMPLETED
        assert ex2_done.summary is not None and ex2_done.summary.total_requests == 5
        assert ex2_done.summary.error_rate == 100.0
        recs = [
            json.loads(line)
            for line in (Path(ex2_done.report_dir) / "stream_metrics.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        codes = {r.get("protocol_error_code") for r in recs}
        assert "malformed_compression" in codes
        assert "invalid_jsonrpc_envelope" in codes
        assert "jsonrpc_id_mismatch" in codes
        assert "stream_truncated" in codes

        # 3. Failed notifications/initialized prevents tools/call on unready session and cleans up session via DELETE
        deleted_before = len(stats["deleted"])
        stats["fail_init_notif"] = True
        ex3 = await execution_lifecycle.submit_native_workload(
            {
                "workload_kind": "mcp",
                "target_url": f"http://127.0.0.1:{port}/mcp",
                "protocol": "mcp_streamable_http",
                "protocol_version": "2025-03-26",
                "session_mode": "reuse_session",
                "tool_calls": [{"name": "keepopen_sse", "arguments": {}, "weight": 1}],
                "concurrency": 1,
                "duration_seconds": 10.0,
                "iterations": 1,
                "request_timeout_seconds": 5.0,
            },
            engine="async_stream",
            project_id="default",
        )
        ex3_done = await execution_lifecycle.wait(ex3.id)
        assert ex3_done.status == TestExecutionStatus.COMPLETED
        assert ex3_done.summary is not None and ex3_done.summary.error_rate == 100.0
        assert stats["tool_calls_after_bad_init"] == 0
        assert len(stats["deleted"]) > deleted_before
    finally:
        release_keepopen.set()
        srv.shutdown()


def test_mcp_environment_retargeting_blocks_metadata_and_updates_dns_pin():
    import xml.etree.ElementTree as ET
    from app.services.jmeter import environment as jmeter_env

    plan = generate_mcp_jmx(
        "https://mcp.example.com/mcp",
        [{"name": "echo", "arguments": {}}],
        pinned_ips=("93.184.216.34",),
    )
    # Add an unrelated fixture host mapping to verify retargeting preserves non-replaced DNS pins
    root = ET.fromstring(plan)
    hosts_coll = root.find(".//DNSCacheManager/collectionProp[@name='DNSCacheManager.hosts']")
    assert hosts_coll is not None
    extra = ET.SubElement(hosts_coll, "elementProp", {"name": "fixture.internal", "elementType": "StaticHost"})
    n = ET.SubElement(extra, "stringProp", {"name": "StaticHost.Name"})
    n.text = "fixture.internal"
    a = ET.SubElement(extra, "stringProp", {"name": "StaticHost.Address"})
    a.text = "10.0.0.5"
    plan_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)

    # Retargeting an MCP plan to a cloud metadata address must be rejected
    with pytest.raises(ValueError, match="metadata|blocked"):
        jmeter_env.apply(plan_bytes, {"base_url": "http://169.254.169.254/latest"}, [])

    # Retargeting to localhost updates only replaced host and preserves fixture.internal
    retargeted, applied = jmeter_env.apply(plan_bytes, {"base_url": "http://localhost:8080/mcp"}, [])
    assert applied["hosts_replaced"] == ["mcp.example.com"]
    xml_out = retargeted.decode("utf-8")
    assert "mcp.example.com" not in xml_out
    assert "fixture.internal" in xml_out and "10.0.0.5" in xml_out
    assert "127.0.0.1" in xml_out or "::1" in xml_out


def test_report_parser_excludes_mcp_maintenance_labels_from_aggregates_and_sse_blank_line(tmp_path):
    from app.services.jmeter.report_parser import ReportParser
    from app.services.mcp_benchmark import _extract_jsonrpc_from_sse

    # 1. Space-only line must NOT dispatch an SSE event
    with pytest.raises(ValueError, match="No matching JSON-RPC"):
        _extract_jsonrpc_from_sse('data: {"jsonrpc":"2.0","id":1,"result":{"content":[]}}\n \n', expected_id=1)

    # 2. MCP maintenance rows stay in per_label but do not dilute tool aggregate error_rate/total_requests
    jtl = tmp_path / "result.jtl"
    jtl.write_text(
        "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect\n"
        "1700000000000,10,mcp-lifecycle:initialize,200,OK,TG 1-1,text,true,,100,100,1,1,http://127.0.0.1/mcp,10,0,1\n"
        "1700000000015,5,mcp-lifecycle:notifications/initialized,202,Accepted,TG 1-1,text,true,,0,50,1,1,http://127.0.0.1/mcp,5,0,0\n"
        "1700000000025,20,mcp:fail_tool,200,OK,TG 1-1,text,false,isError,120,80,1,1,http://127.0.0.1/mcp,20,0,0\n"
        "1700000000040,40,mcp:initialize,200,OK,TG 1-1,text,true,,140,90,1,1,http://127.0.0.1/mcp,40,0,0\n"
        "1700000000050,500,mcp-lifecycle:session_cleanup,405,Method Not Allowed,TG 1-1,text,true,,0,40,1,1,http://127.0.0.1/mcp,500,0,0\n",
        encoding="utf-8",
    )
    summary = ReportParser().parse_jtl(str(jtl))
    # Both mcp:fail_tool and a user tool literally named "initialize" (mcp:initialize) stay in aggregates;
    # lifecycle handshake/cleanup rows (mcp-lifecycle:*) remain in per_label with is_maintenance=True.
    assert summary.total_requests == 2
    assert summary.error_rate == 50.0
    assert summary.avg_response_time == 30.0
    assert summary.per_label is not None
    assert "mcp:fail_tool" in summary.per_label
    assert "mcp:initialize" in summary.per_label and not summary.per_label["mcp:initialize"].get("is_maintenance")
    assert "mcp-lifecycle:initialize" in summary.per_label and summary.per_label["mcp-lifecycle:initialize"]["is_maintenance"] is True
    assert "mcp-lifecycle:session_cleanup" in summary.per_label and summary.per_label["mcp-lifecycle:session_cleanup"]["is_maintenance"] is True


@pytest.mark.asyncio
async def test_run_mcp_benchmark_jmeter_rejects_query_and_unifies_env_fingerprint(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.services.confirmations import approved_details

    await init_db()
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))

    # 1. Query-bearing URL rejected before automatic JMeter run
    with pytest.raises(ValueError, match="query parameters"):
        await run_mcp_benchmark(
            target_url="http://127.0.0.1:8080/mcp?route=v2",
            tool_calls=[{"name": "echo", "arguments": {}}],
            engine="jmeter",
            concurrency=1,
            duration_seconds=5,
        )

    # 2. confirm_production forwarded & no-env fingerprint accepted by execution_lifecycle.prepare
    captured = {}

    async def fake_submit(jmx_path, **kwargs):
        captured.update(kwargs)
        exe = await execution_lifecycle.prepare(jmx_path, **kwargs)
        execution_lifecycle._prepared.discard(exe.id)
        return exe

    monkeypatch.setattr(execution_lifecycle, "submit", fake_submit)
    token = approved_details.set(
        {
            "env_fingerprint": {"id": None, "kind": "none", "base_url": ""},
            "production_approved": True,
        }
    )
    try:
        res = await run_mcp_benchmark(
            target_url="http://127.0.0.1:8080/mcp",
            tool_calls=[{"name": "echo", "arguments": {}}],
            engine="jmeter",
            concurrency=1,
            duration_seconds=5,
        )
        assert res["engine"] == "jmeter"
        assert captured["confirm_production"] is True
        assert captured["expected_env_fingerprint"] == {"id": None, "kind": "none", "base_url": ""}
    finally:
        approved_details.reset(token)
