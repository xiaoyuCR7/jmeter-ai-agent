"""Tests for PR-H: native async LLM SSE streaming load engine, lifecycle, policy & redaction."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.core.config import settings
from app.models.db import init_db
from app.models.schemas import TestExecutionStatus
from app.services import pr_reporter
from app.services.ai.agent.tools.benchmark import run_llm_benchmark
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.validators import FactValidator
from app.services.confirmations import ConfirmationManager, _redact_arguments_for_storage
from app.services.engines import STREAM_METRICS_FILE, get_engine, list_engines
from app.services.execution_lifecycle import execution_lifecycle
from app.services.mcp_server import MCPServer
from app.services.requirements import PerformanceRequirements, RequirementItem, evaluate


class _MockSSEServer:
    """Zero-external-network in-process HTTP server for OpenAI & Anthropic SSE tests."""

    def __init__(self, *, interrupt_every: int = 0, redirect_all: bool = False, redirect_target: str = "", delay_ms: float = 15.0):
        self.interrupt_every = interrupt_every
        self.redirect_all = redirect_all
        self.redirect_target = redirect_target
        self.delay_ms = delay_ms
        self.request_count = 0
        self.received_headers: list[dict[str, str]] = []
        self._lock = threading.Lock()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                with server_ref._lock:
                    server_ref.request_count += 1
                    server_ref.received_headers.append(dict(self.headers.items()))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                _ = self.rfile.read(length) if length > 0 else b""
                with server_ref._lock:
                    server_ref.request_count += 1
                    req_idx = server_ref.request_count
                    server_ref.received_headers.append(dict(self.headers.items()))

                if server_ref.redirect_all:
                    self.send_response(302)
                    self.send_header("Location", server_ref.redirect_target or f"http://127.0.0.1:{server_ref.port}/never")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                should_interrupt = server_ref.interrupt_every > 0 and (req_idx % server_ref.interrupt_every == 0)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                is_anthropic = "messages" in self.path
                time.sleep(server_ref.delay_ms / 1000.0)

                if is_anthropic:
                    chunks = [
                        b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello"}}\n\n',
                        b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":" world"}}\n\n',
                    ]
                    if not should_interrupt:
                        chunks.extend([
                            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}\n\n',
                            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                        ])
                else:
                    chunks = [
                        b'data: {"choices":[{"delta":{"content":"Hello"},"finish_reason":null}]}\n\n',
                        b'data: {"choices":[{"delta":{"content":" world"},"finish_reason":null}]}\n\n',
                    ]
                    if not should_interrupt:
                        chunks.extend([
                            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"completion_tokens":4}}\n\n',
                            b"data: [DONE]\n\n",
                        ])

                for chunk in chunks:
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    time.sleep(0.005)
                self.close_connection = True

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3)


@pytest.mark.asyncio
async def test_openai_and_anthropic_sse_end_to_end_with_fact_and_pr_check(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    monkeypatch.setattr("app.core.config.load_paths_config", lambda: {})
    monkeypatch.setattr(settings, "POLICY_FILE", "")
    assert "async_stream" in list_engines()

    secret_key = "sk-super-secret-benchmark-key-999"
    with _MockSSEServer(delay_ms=15.0) as srv:
        for proto, path in (("openai_sse", "/v1/chat/completions"), ("anthropic_sse", "/v1/messages")):
            res = await run_llm_benchmark(
                target_url=f"{srv.base_url}{path}?token=should-not-appear-in-jtl",
                model=f"mock-{proto}",
                protocol=proto,
                prompts=["Say hi"],
                concurrency=2,
                duration_seconds=1,
                api_key=secret_key,
                headers={"X-Custom-Secret": "top-secret-header"},
            )
            assert res["engine"] == "async_stream"
            execution = await execution_lifecycle.wait(res["execution_id"])
            assert execution is not None
            assert execution.status == TestExecutionStatus.COMPLETED, execution.error_message
            assert execution.summary is not None
            assert execution.summary.total_requests >= 2
            sm = execution.summary.streaming_metrics
            assert sm is not None
            assert sm.kind == "llm_sse"
            assert sm.completed_streams == sm.total_streams
            assert sm.stream_interruption_rate == 0.0
            assert sm.ttft_avg_ms is not None and sm.ttft_avg_ms >= 5.0
            assert sm.tpot_avg_ms is not None and sm.tpot_avg_ms >= 0.0
            assert sm.tokens_per_sec is not None and sm.tokens_per_sec > 0.0
            assert sm.total_output_tokens >= sm.total_streams * 4

            # Verify zero plaintext secrets on disk across ALL artifacts
            run_dir = Path(execution.report_dir)
            for fname in ("snapshot.workload.json", "result.jtl", STREAM_METRICS_FILE):
                text = (run_dir / fname).read_text(encoding="utf-8")
                assert secret_key not in text, f"Secret leaked into {fname}"
                assert "top-secret-header" not in text, f"Custom header leaked into {fname}"
                assert "should-not-appear-in-jtl" not in text, f"URL query leaked into {fname}"

            # FactLedger + FactValidator + PR Reporter check
            fact = FactLedger.compute_from_jtl(str(run_dir / "result.jtl"), execution_id=execution.id)
            assert fact.streaming_metrics is not None
            claim_text = (
                f"TTFT P95 为 {sm.ttft_percentiles['p95']}ms，Tokens/s 为 {sm.tokens_per_sec} tok/s，"
                f"流中断率 {sm.stream_interruption_rate}%。"
            )
            v = FactValidator().validate(claim_text, fact)
            assert v.is_valid is True, v.mismatches

            pr_out = await pr_reporter.build_pr_comment(
                execution.id,
                watchdog_report={"gate_status": "pass", "gate_reasons": []},
            )
            assert "### Streaming / AI Metrics" in pr_out["markdown"]
            assert pr_out["fact_check"]["valid"] is True, pr_out["fact_check"]
            assert pr_out["fact_check"]["mismatches"] == []

        # Verify in-memory runtime headers were actually transmitted over HTTP
        auth_seen = any(
            h.get("Authorization") == f"Bearer {secret_key}" or h.get("authorization") == f"Bearer {secret_key}"
            for h in srv.received_headers
        )
        x_api_seen = any(
            h.get("x-api-key") == secret_key or h.get("X-Api-Key") == secret_key
            for h in srv.received_headers
        )
        assert auth_seen is True
        assert x_api_seen is True


@pytest.mark.asyncio
async def test_stream_interruption_triggers_requirements_fail(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    monkeypatch.setattr("app.core.config.load_paths_config", lambda: {})
    monkeypatch.setattr(settings, "POLICY_FILE", "")

    # Interrupt every 3rd stream (~33% interruption rate)
    with _MockSSEServer(interrupt_every=3, delay_ms=10.0) as srv:
        res = await run_llm_benchmark(
            target_url=f"{srv.base_url}/v1/chat/completions",
            model="flaky-llm",
            protocol="openai_sse",
            concurrency=2,
            duration_seconds=1,
        )
        execution = await execution_lifecycle.wait(res["execution_id"])
        assert execution is not None and execution.summary is not None
        sm = execution.summary.streaming_metrics
        assert sm is not None
        assert sm.interrupted_streams >= 1
        assert sm.stream_interruption_rate > 10.0
        assert sm.protocol_errors.get("stream_truncated", 0) >= 1

        reqs = PerformanceRequirements(
            items=[
                RequirementItem(
                    id="R-INT",
                    scope="global",
                    metric="stream_interruption_rate",
                    operator="lte",
                    value=5.0,
                )
            ]
        )
        verdict = evaluate(reqs, execution.summary)
        assert verdict.verdict == "fail"
        assert verdict.items[0].status == "fail"


@pytest.mark.asyncio
async def test_redirect_blocked_and_cancellation_clean(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    monkeypatch.setattr("app.core.config.load_paths_config", lambda: {})
    monkeypatch.setattr(settings, "POLICY_FILE", "")

    with _MockSSEServer(delay_ms=5.0) as redirect_sink, _MockSSEServer(
        redirect_all=True,
        redirect_target=f"{redirect_sink.base_url}/redirected",
        delay_ms=5.0,
    ) as srv:
        res = await run_llm_benchmark(
            target_url=f"{srv.base_url}/v1/chat/completions",
            model="redirect-test",
            protocol="openai_sse",
            concurrency=1,
            duration_seconds=1,
        )
        execution = await execution_lifecycle.wait(res["execution_id"])
        assert execution is not None and execution.summary is not None
        sm = execution.summary.streaming_metrics
        assert sm is not None
        assert sm.protocol_errors.get("redirect_blocked", 0) >= 1
        assert execution.summary.error_rate == 100.0
        assert redirect_sink.request_count == 0

    # Cancellation during an active run must cleanly stop tasks with zero leaks
    with _MockSSEServer(delay_ms=200.0) as slow_srv:
        res2 = await run_llm_benchmark(
            target_url=f"{slow_srv.base_url}/v1/chat/completions",
            model="cancel-test",
            protocol="openai_sse",
            concurrency=2,
            duration_seconds=15,
        )
        await asyncio.sleep(0.15)
        stopped = await execution_lifecycle.cancel(res2["execution_id"])
        assert stopped is True
        await execution_lifecycle.wait(res2["execution_id"])
        engine = get_engine("async_stream")
        assert engine.owns(res2["execution_id"]) is False


@pytest.mark.asyncio
async def test_policy_enforcement_and_ticket_credential_redaction(tmp_path, monkeypatch):
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n"
        "  - '127.0.0.1'\n"
        "  - 'localhost'\n"
        "denied_hosts:\n"
        "  - 'prod.*'\n"
        "max_threads: 4\n"
        "max_duration_seconds: 60\n"
        "auto_approve_tools:\n"
        "  - run_llm_benchmark\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    await init_db()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    monkeypatch.setattr("app.core.config.load_paths_config", lambda: {})

    # Pure unit test of recursive redaction
    redacted = _redact_arguments_for_storage({
        "target_url": "http://127.0.0.1:8000/v1/chat/completions",
        "api_key": "sk-secret-123",
        "api_key_env": "BENCH_LLM_API_KEY",
        "max_tokens": 128,
        "headers": {"Authorization": "Bearer abcdef", "X-Trace-Id": "trace-1", "x-api-key": "ant-secret"},
        "callback_url": "https://hooks.example.com/secret/path?tok=xyz",
    })
    assert redacted["api_key"] == "<redacted>"
    assert redacted["api_key_env"] == "BENCH_LLM_API_KEY"
    assert redacted["max_tokens"] == 128
    assert redacted["headers"]["Authorization"] == "<redacted>"
    assert redacted["headers"]["x-api-key"] == "<redacted>"
    assert redacted["headers"]["X-Trace-Id"] == "<redacted>"
    assert redacted["callback_url"] == "https://hooks.example.com"

    # Full MCPServer policy flow: denied_hosts -> deny; over max_threads -> approval_required with redacted ticket
    server = MCPServer()
    server.register_all_agent_tools()

    deny_resp = await server.handle_request(json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_llm_benchmark",
            "arguments": {
                "target_url": "https://prod.llm.internal/v1/chat/completions",
                "model": "gpt-4o",
                "concurrency": 2,
                "duration_seconds": 10,
                "api_key": "sk-never-store",
            },
        },
    }))
    assert deny_resp["result"]["isError"] is True
    assert "denied_hosts" in deny_resp["result"]["content"][0]["text"]

    # Over max_threads -> approval_required, and persisted ticket must redact api_key and Authorization header
    with _MockSSEServer(delay_ms=10.0) as srv:
        call_args = {
            "target_url": f"{srv.base_url}/v1/chat/completions",
            "model": "gpt-4o",
            "concurrency": 10,  # exceeds max_threads=4
            "duration_seconds": 1,
            "api_key": "sk-super-secret-ticket-key",
            "headers": {"Authorization": "Bearer secret-hdr-val"},
        }
        approval_resp = await server.handle_request(json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "run_llm_benchmark", "arguments": call_args},
        }))
        assert approval_resp["result"]["isError"] is True
        payload = json.loads(approval_resp["result"]["content"][0]["text"])
        assert payload["data"]["status"] == "approval_required"
        ticket_id = payload["data"]["ticket_id"]

        cm = ConfirmationManager()
        pending = await cm.list_tickets(status="pending")
        ticket = next((t for t in pending if t.get("ticket_id") == ticket_id or t.get("id") == ticket_id), None)
        assert ticket is not None
        assert ticket["arguments"]["api_key"] == "<redacted>"
        assert ticket["arguments"]["headers"]["Authorization"] == "<redacted>"

        # Approve ticket and retry with _meta.approval_ticket_id
        await cm.decide_ticket(ticket_id, approved=True)
        retry_resp = await server.handle_request(json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "run_llm_benchmark",
                "arguments": call_args,
                "_meta": {"approval_ticket_id": ticket_id},
            },
        }))
        assert retry_resp["result"].get("isError") is not True
        retry_payload = json.loads(retry_resp["result"]["content"][0]["text"])
        exe = await execution_lifecycle.wait(retry_payload["execution_id"])
        assert exe is not None and exe.status == TestExecutionStatus.COMPLETED
