"""MCP transports.

POST /mcp is Streamable HTTP (JSON responses, no server-initiated stream), for
current clients such as Claude Code, Cursor and VS Code. The legacy 2024-11-05
HTTP+SSE transport stays available: GET /mcp/sse advertises a POST URI and
replies arrive only on that SSE connection.
"""

import json
import math
import asyncio
import logging
import secrets
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import JSONResponse, Response
import anyio
from fastapi.responses import StreamingResponse

from app.services.mcp_server import mcp_server, MCPTransportError, SUPPORTED_PROTOCOL_VERSIONS

logger = logging.getLogger(__name__)
def _sanitize_json_value(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(item) for item in value]
    return value

router = APIRouter(tags=["mcp"])


class _MCPStreamingResponse(StreamingResponse):
    """Own the session even if ASGI send fails while the generator is suspended."""
    def __init__(self, content, server, session, **kwargs):
        self.server = server
        self.session = session
        super().__init__(content, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                # The shared response closes its iterator. This additionally
                # owns sessions when headers fail before iteration ever starts.
                await self.server.close_session(self.session)


async def init_mcp_server():
    """Register all tools, resources, and prompts — called from main.py lifespan."""
    mcp_server.register_all_agent_tools()
    mcp_server.register_all_resources()
    mcp_server.register_all_prompts()
    logger.info(f"MCP Server initialized: {len(mcp_server._tools)} tools, "
                f"{len(mcp_server._resources)} resources, "
                f"{len(mcp_server._prompts)} prompts")


@router.get("/mcp/status")
async def mcp_status():
    """Get MCP server status — tools, resources, prompts count."""
    return {
        "server_name": mcp_server.name,
        "server_version": mcp_server.version,
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "transports": ["streamable-http", "sse"],
        "tools_count": len(mcp_server._tools),
        "resources_count": len(mcp_server._resources),
        "resource_templates_count": len(mcp_server._resource_templates),
        "prompts_count": len(mcp_server._prompts),
        "tools": [
            {"name": t.name, "description": t.description, "risk": t.risk}
            for t in mcp_server._tools.values()
        ],
        "resources": [
            {"uri": r.uri, "name": r.name, "description": r.description}
            for r in mcp_server._resources.values()
        ],
        "resource_templates": [
            {"uriTemplate": rt.uriTemplate, "name": rt.name, "description": rt.description}
            for rt in mcp_server._resource_templates.values()
        ],
        "prompts": [
            {"name": p.name, "description": p.description}
            for p in mcp_server._prompts.values()
        ],
        "endpoints": {
            "streamable_http": "/api/v1/mcp",
            "messages": "/api/v1/mcp/messages",
            "sse": "/api/v1/mcp/sse",
            "status": "/api/v1/mcp/status",
        },
    }


async def _client_left(request: Request, stop: asyncio.Event | None = None):
    while not (stop and stop.is_set()):
        if await request.is_disconnected():
            return
        if stop and stop.is_set():
            return
        await asyncio.sleep(0.25)


@router.post("/mcp")
async def mcp_streamable_http(request: Request):
    """Streamable HTTP: one JSON-RPC message in, one JSON response out (202 for notifications)."""
    version = request.headers.get("mcp-protocol-version")
    if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
        raise HTTPException(400, f"Unsupported MCP protocol version: {version}")
    session_id = request.headers.get("mcp-session-id", "").strip()
    if session_id and mcp_server.is_http_session_closed(session_id):
        raise HTTPException(404, "MCP session has been terminated")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1024 * 1024:
            raise HTTPException(413, "MCP message exceeds 1 MiB")
    stop_left = asyncio.Event()
    work = asyncio.create_task(mcp_server.handle_request(bytes(body), session_id))
    left = asyncio.create_task(_client_left(request, stop_left))
    try:
        # Work nobody is waiting for must not continue, such as a confirmation left on the user's screen.
        await asyncio.wait({work, left}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_left.set()
        left.cancel()
        work_cancelled = not work.done()
        if work_cancelled:
            work.cancel()
        pending = [left, work] if work_cancelled else [left]
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*pending, return_exceptions=True)
    if work.cancelled() or not work.done():
        await asyncio.gather(work, return_exceptions=True)
        return Response(status_code=204)
    response = work.result()
    if response is None:
        return Response(status_code=202)
    # Stateless apart from telling clients apart: the ID only scopes cancellation, so it is not checked.
    result = response.get("result")
    initialized = isinstance(result, dict) and "protocolVersion" in result
    headers = {"Mcp-Session-Id": secrets.token_urlsafe(16)} if initialized else None
    return JSONResponse(_sanitize_json_value(response), headers=headers)


@router.get("/mcp")
async def mcp_streamable_http_stream():
    # No server-initiated messages: the spec lets servers decline the GET stream.
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/mcp")
async def mcp_streamable_http_delete(request: Request):
    """Terminate a Streamable HTTP session and cancel any in-flight requests for it."""
    session_id = request.headers.get("mcp-session-id", "").strip()
    if session_id:
        await mcp_server.close_http_session(session_id)
    return Response(status_code=204)


@router.post("/mcp/messages")
async def mcp_messages(request: Request):
    """Accept one session message. Missing sessions are not a custom HTTP transport."""
    session_id = request.query_params.get("session_id")
    if not session_id:
        raise HTTPException(400, "Connect to /api/v1/mcp/sse first")
    try:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 1024 * 1024:
                raise HTTPException(413, "MCP message exceeds 1 MiB")
        session = mcp_server.get_session(session_id)
        mcp_server.submit(session, bytes(body))
    except MCPTransportError as error:
        raise HTTPException(error.status_code, error.detail) from error
    return Response(status_code=202)


@router.get("/mcp/sse")
async def mcp_sse(request: Request):
    """Each stream owns its queue and pending tasks; disconnect revokes its POST URI."""
    server = mcp_server
    try:
        # Admission must happen before response headers, so limits return HTTP 429.
        session = server.create_session()
    except MCPTransportError as error:
        raise HTTPException(error.status_code, error.detail) from error

    async def event_stream():
        try:
            root = request.scope.get("root_path", "").rstrip("/")
            endpoint = f"{root}/api/v1/mcp/messages?session_id={session.id}"
            yield f"event: endpoint\ndata: {endpoint}\n\n"
            last_heartbeat = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    response = await asyncio.wait_for(session.queue.get(), timeout=15.0)
                    yield f"event: message\ndata: {json.dumps(_sanitize_json_value(response), ensure_ascii=False, allow_nan=False)}\n\n"
                except asyncio.TimeoutError:
                    if asyncio.get_running_loop().time() - last_heartbeat >= 15:
                        last_heartbeat = asyncio.get_running_loop().time()
                        yield ": heartbeat\n\n"
        finally:
            # Starlette cancels streams on disconnect. Shield task cleanup from
            # its AnyIO cancellation scope, then wait for tool finally blocks.
            with anyio.CancelScope(shield=True):
                await server.close_session(session)

    return _MCPStreamingResponse(event_stream(), server, session, media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
