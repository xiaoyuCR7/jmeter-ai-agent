"""Lightweight local mock LLM SSE gateway and Streamable-HTTP MCP server.

Designed for zero-external-dependency benchmarks (`benchmarks/run_ai_benchmark.py --mode demo`)
and end-to-end Stage 3 integration tests (`tests/test_stage3_e2e.py`).
Uses only dependencies already pinned in `jmeter-agent-backend/requirements.in`
(FastAPI, Uvicorn, Python stdlib).
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse


@dataclass
class MockLLMConfig:
    """Configuration for the local Mock LLM SSE Gateway."""

    base_ttft_ms: float = 35.0
    knee_concurrency: int = 4
    knee_delay_step_ms: float = 110.0
    tpot_ms: float = 8.0
    output_tokens: int = 8
    interruption_rate: float = 0.0
    knee_interruption_rate: float = 0.0
    model_name: str = "mock-gpt-4o-mini"


@dataclass
class MockMCPConfig:
    """Configuration for the local Mock Streamable-HTTP MCP Server."""

    base_latency_ms: float = 15.0
    slow_tool_base_ms: float = 35.0
    knee_concurrency: int = 4
    knee_delay_step_ms: float = 95.0
    pool_limit: int = 3
    require_session: bool = True
    use_sse_for_slow_tool: bool = False
    protocol_version: str = "2025-06-18"


def _should_interrupt(request_index: int, rate: float) -> bool:
    """Deterministic interruption decision for flake-free CI benchmarks."""
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    period = max(1, int(round(1.0 / rate)))
    return (request_index % period) == 0


def create_mock_llm_app(config: Optional[MockLLMConfig] = None) -> FastAPI:
    """Create a FastAPI app mimicking OpenAI `/v1/chat/completions` and Anthropic `/v1/messages` SSE."""
    cfg = config or MockLLMConfig()
    app = FastAPI(title="Mock LLM SSE Gateway")

    state: dict[str, int] = {"in_flight": 0, "counter": 0}
    lock = asyncio.Lock()

    def _compute_ttft_seconds(active: int) -> float:
        extra_ms = 0.0
        if active >= cfg.knee_concurrency:
            overflow = (active - cfg.knee_concurrency) + 1
            extra_ms = cfg.knee_delay_step_ms * (overflow ** 1.35)
        return max(0.001, (cfg.base_ttft_ms + extra_ms) / 1000.0)

    def _effective_interruption_rate(active: int) -> float:
        if active >= cfg.knee_concurrency and cfg.knee_interruption_rate > cfg.interruption_rate:
            return cfg.knee_interruption_rate
        return cfg.interruption_rate

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "mock-llm-gateway", "model": cfg.model_name}

    @app.post("/v1/chat/completions")
    async def openai_chat_completions(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "invalid json"}}, status_code=400)

        model = str(body.get("model") or cfg.model_name)
        max_tokens = body.get("max_tokens")
        token_count = cfg.output_tokens
        if isinstance(max_tokens, int) and max_tokens > 0:
            token_count = max(2, min(token_count, max_tokens))
        stream = bool(body.get("stream", True))

        async with lock:
            state["in_flight"] += 1
            state["counter"] += 1
            active = state["in_flight"]
            req_idx = state["counter"]

        ttft_s = _compute_ttft_seconds(active)
        tpot_s = max(0.001, cfg.tpot_ms / 1000.0)
        interrupt = _should_interrupt(req_idx, _effective_interruption_rate(active))

        if not stream:
            try:
                await asyncio.sleep(ttft_s + tpot_s * max(0, token_count - 1))
                return JSONResponse(
                    {
                        "id": f"chatcmpl-mock-{req_idx}",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok " * token_count},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": token_count,
                            "total_tokens": 12 + token_count,
                        },
                    }
                )
            finally:
                async with lock:
                    state["in_flight"] = max(0, state["in_flight"] - 1)

        async def _sse_generator() -> AsyncIterator[bytes]:
            try:
                await asyncio.sleep(ttft_s)
                emit_count = max(1, token_count // 2) if interrupt else token_count
                for idx in range(emit_count):
                    if idx > 0:
                        await asyncio.sleep(tpot_s)
                    chunk = {
                        "id": f"chatcmpl-mock-{req_idx}",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": f"tok{idx} "},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")

                if interrupt:
                    # End HTTP 200 SSE stream prematurely without finish_reason or [DONE]
                    return

                final_chunk = {
                    "id": f"chatcmpl-mock-{req_idx}",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": token_count,
                        "total_tokens": 12 + token_count,
                    },
                }
                yield f"data: {json.dumps(final_chunk)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"
            finally:
                async with lock:
                    state["in_flight"] = max(0, state["in_flight"] - 1)

        return StreamingResponse(_sse_generator(), media_type="text/event-stream")

    @app.post("/v1/messages")
    async def anthropic_messages(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"type": "invalid_request_error", "message": "invalid json"}}, status_code=400)

        model = str(body.get("model") or cfg.model_name)
        max_tokens = body.get("max_tokens")
        token_count = cfg.output_tokens
        if isinstance(max_tokens, int) and max_tokens > 0:
            token_count = max(2, min(token_count, max_tokens))

        async with lock:
            state["in_flight"] += 1
            state["counter"] += 1
            active = state["in_flight"]
            req_idx = state["counter"]

        ttft_s = _compute_ttft_seconds(active)
        tpot_s = max(0.001, cfg.tpot_ms / 1000.0)
        interrupt = _should_interrupt(req_idx, _effective_interruption_rate(active))

        async def _anthropic_sse() -> AsyncIterator[bytes]:
            try:
                msg_start = {
                    "type": "message_start",
                    "message": {
                        "id": f"msg_mock_{req_idx}",
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                }
                yield f"event: message_start\ndata: {json.dumps(msg_start)}\n\n".encode("utf-8")
                await asyncio.sleep(ttft_s)

                emit_count = max(1, token_count // 2) if interrupt else token_count
                for idx in range(emit_count):
                    if idx > 0:
                        await asyncio.sleep(tpot_s)
                    delta = {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": f"tok{idx} "},
                    }
                    yield f"event: content_block_delta\ndata: {json.dumps(delta)}\n\n".encode("utf-8")

                if interrupt:
                    return

                msg_delta = {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": token_count},
                }
                yield f"event: message_delta\ndata: {json.dumps(msg_delta)}\n\n".encode("utf-8")
                yield b'event: message_stop\ndata: {"type": "message_stop"}\n\n'
            finally:
                async with lock:
                    state["in_flight"] = max(0, state["in_flight"] - 1)

        return StreamingResponse(_anthropic_sse(), media_type="text/event-stream")

    return app


def create_mock_mcp_app(config: Optional[MockMCPConfig] = None) -> FastAPI:
    """Create a FastAPI app mimicking a Streamable-HTTP MCP Server at `/mcp`."""
    cfg = config or MockMCPConfig()
    app = FastAPI(title="Mock Streamable-HTTP MCP Server")

    sessions: set[str] = set()
    state: dict[str, int] = {"in_flight": 0}
    lock = asyncio.Lock()

    tools_catalog = [
        {
            "name": "get_service_health",
            "description": "Fast read-only health check for downstream services.",
            "inputSchema": {
                "type": "object",
                "properties": {"service": {"type": "string", "default": "checkout"}},
                "required": [],
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "query_metrics_window",
            "description": "Read-only metrics aggregation query that exhibits queueing delay under high concurrency.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "default": "checkout"},
                    "window_minutes": {"type": "integer", "default": 15},
                },
                "required": [],
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "pool_limited_lookup",
            "description": "Read-only lookup backed by a small connection pool that returns tool isError when saturated.",
            "inputSchema": {
                "type": "object",
                "properties": {"key": {"type": "string", "default": "order-1"}},
                "required": [],
            },
            "annotations": {"readOnlyHint": True},
        },
    ]

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "mock-mcp-server", "active_sessions": len(sessions)}

    @app.delete("/mcp")
    async def delete_mcp_session(request: Request) -> Response:
        sid = request.headers.get("mcp-session-id")
        if sid:
            sessions.discard(sid)
        return Response(status_code=204)

    @app.post("/mcp")
    async def post_mcp(request: Request) -> Response:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )

        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}

        if method == "initialize":
            session_id = f"mock-sess-{uuid.uuid4().hex[:12]}"
            sessions.add(session_id)
            requested_ver = str(params.get("protocolVersion") or cfg.protocol_version)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": requested_ver,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "mock-mcp-server", "version": "1.0.0"},
                    },
                },
                headers={"Mcp-Session-Id": session_id},
            )

        if method == "notifications/initialized":
            return Response(status_code=202)

        sid = request.headers.get("mcp-session-id")
        if cfg.require_session and (not sid or sid not in sessions):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": "Missing or unknown Mcp-Session-Id"},
                },
                status_code=400,
            )

        if method == "tools/list":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": tools_catalog},
                }
            )

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            async with lock:
                state["in_flight"] += 1
                active = state["in_flight"]
            try:
                if tool_name == "get_service_health":
                    await asyncio.sleep(max(0.001, cfg.base_latency_ms / 1000.0))
                    rpc_resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {"service": tool_args.get("service", "checkout"), "status": "healthy"}
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                    return JSONResponse(rpc_resp)

                if tool_name == "query_metrics_window":
                    extra_ms = 0.0
                    if active >= cfg.knee_concurrency:
                        overflow = (active - cfg.knee_concurrency) + 1
                        extra_ms = cfg.knee_delay_step_ms * (overflow ** 1.35)
                    delay_s = max(0.001, (cfg.slow_tool_base_ms + extra_ms) / 1000.0)
                    await asyncio.sleep(delay_s)
                    rpc_resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "service": tool_args.get("service", "checkout"),
                                            "active_requests": active,
                                            "p95_ms": round(delay_s * 1000.0, 2),
                                        }
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                    if cfg.use_sse_for_slow_tool:
                        async def _sse_once() -> AsyncIterator[bytes]:
                            yield f"event: message\ndata: {json.dumps(rpc_resp)}\n\n".encode("utf-8")

                        return StreamingResponse(_sse_once(), media_type="text/event-stream")
                    return JSONResponse(rpc_resp)

                if tool_name == "pool_limited_lookup":
                    await asyncio.sleep(max(0.001, cfg.base_latency_ms / 1000.0))
                    if active > cfg.pool_limit:
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "content": [{"type": "text", "text": "connection pool exhausted"}],
                                    "isError": True,
                                },
                            }
                        )
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [
                                    {"type": "text", "text": json.dumps({"key": tool_args.get("key", "order-1"), "found": True})}
                                ],
                                "isError": False,
                            },
                        }
                    )

                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                )
            finally:
                async with lock:
                    state["in_flight"] = max(0, state["in_flight"] - 1)

        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )

    return app


class LocalUvicornServer:
    """In-process async Uvicorn server bound to an ephemeral loopback port."""

    def __init__(self, app: FastAPI, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self._app = app
        self._host = host
        self._port = port
        self._socket: Optional[socket.socket] = None
        self._server: Optional[uvicorn.Server] = None
        self._task: Optional[asyncio.Task[Any]] = None
        self.port: int = port

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    async def start(self) -> str:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._host, self._port))
        sock.listen(128)
        sock.setblocking(False)
        self._socket = sock
        self.port = sock.getsockname()[1]

        uv_config = uvicorn.Config(
            self._app,
            host=self._host,
            port=self.port,
            log_level="error",
            access_log=False,
            lifespan="off",
        )
        self._server = uvicorn.Server(uv_config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[assignment]
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))

        for _ in range(100):
            if self._server.started:
                break
            await asyncio.sleep(0.02)
        if not self._server.started:
            await self.stop()
            raise RuntimeError("Mock server failed to start within timeout")
        return self.base_url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            self._task = None
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    async def __aenter__(self) -> "LocalUvicornServer":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()
