"""MCP Streamable-HTTP discovery and target-URL policy/SSRF validation."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import zlib
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.services.engines.async_stream_engine import (
    MAX_SSE_EVENT_BYTES,
    MAX_SSE_LINE_BYTES,
    _build_pinned_stream_transport,
    resolve_and_validate_stream_target_url,
    sanitize_target_url,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB safety bound for discovery responses


def resolve_and_validate_mcp_target_url(url: str) -> tuple[str, tuple[str, ...]]:
    """Validate MCP target URL scheme, cloud-metadata IP block, and policy host rules.

    Returns ``(cleaned_url, pinned_ips)``.
    """
    cleaned, pinned_ips = resolve_and_validate_stream_target_url(url)

    # Enforce policy.yaml denied_hosts / allowed_hosts when configured or in headless mode.
    policy_path = (settings.POLICY_FILE or "").strip()
    if policy_path or settings.DEPLOY_MODE == "headless":
        from app.services.policy import _matches_patterns, _normalize_host, load_policy

        host = _normalize_host(cleaned)
        if not host:
            raise ValueError("MCP target URL host could not be normalized")
        if policy_path:
            evaluator = load_policy(policy_path)
            if evaluator.config is None:
                raise ValueError(evaluator.load_error or "Policy file could not be loaded (fail-closed)")
            if _matches_patterns(host, evaluator.config.denied_hosts):
                raise ValueError(f"MCP target host '{host}' is denied by policy")
            if evaluator.config.allowed_hosts and not _matches_patterns(host, evaluator.config.allowed_hosts):
                raise ValueError(f"MCP target host '{host}' is not in policy allowed_hosts")

    return cleaned, pinned_ips


def validate_mcp_target_url(url: str) -> str:
    """Validate MCP target URL and return the cleaned URL string."""
    cleaned, _ = resolve_and_validate_mcp_target_url(url)
    return cleaned


def _enforce_plain_http_loopback(url: str, pinned_ips: tuple[str, ...], runtime_headers: dict[str, str]) -> None:
    parts = urlsplit(url)
    if (parts.scheme or "").lower() == "http" and (bool(runtime_headers) or bool(parts.query)):
        if not (pinned_ips and all(ipaddress.ip_address(ip).is_loopback for ip in pinned_ips)):
            raise ValueError(
                "Refusing to transmit credentials, custom headers, or URL query parameters "
                "over plain HTTP to a non-loopback address; use HTTPS"
            )


def _skeleton_from_schema(schema: Any, *, depth: int = 0) -> Any:
    """Generate a minimal, deterministic placeholder value from a JSON Schema fragment."""
    if depth > 4 or not isinstance(schema, dict):
        return {}
    if "default" in schema:
        return schema["default"]
    enum_vals = schema.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]
    schema_type = schema.get("type")
    if isinstance(schema_type, list) and schema_type:
        schema_type = schema_type[0]
    if schema_type == "object" or "properties" in schema:
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = set(schema.get("required") or []) if isinstance(schema.get("required"), list) else set()
        out: dict[str, Any] = {}
        for key, prop_schema in props.items():
            if not required or key in required:
                out[str(key)] = _skeleton_from_schema(prop_schema, depth=depth + 1)
        return out
    if schema_type == "array":
        items = schema.get("items")
        return [_skeleton_from_schema(items, depth=depth + 1)] if isinstance(items, dict) else []
    if schema_type == "integer":
        return 1
    if schema_type == "number":
        return 1.0
    if schema_type == "boolean":
        return False
    return ""


async def _read_bounded_body(resp: httpx.Response, *, max_bytes: int) -> bytes:
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    decompressor = None
    if encoding in ("gzip", "x-gzip"):
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj()
    elif encoding not in ("", "identity"):
        raise ValueError(f"Unsupported MCP response Content-Encoding: {encoding}")

    buf = bytearray()
    async for raw_chunk in resp.aiter_raw():
        if not raw_chunk:
            continue
        if decompressor is not None:
            remaining = max_bytes - len(buf) + 1
            decoded = decompressor.decompress(raw_chunk, remaining)
            if len(buf) + len(decoded) > max_bytes or decompressor.unconsumed_tail:
                raise ValueError("MCP server response exceeded maximum allowed size")
            buf.extend(decoded)
        else:
            if len(buf) + len(raw_chunk) > max_bytes:
                raise ValueError("MCP server response exceeded maximum allowed size")
            buf.extend(raw_chunk)
    if decompressor is not None:
        remaining = max_bytes - len(buf) + 1
        tail = decompressor.flush(remaining)
        if len(buf) + len(tail) > max_bytes:
            raise ValueError("MCP server response exceeded maximum allowed size")
        buf.extend(tail)
    return bytes(buf)


def _extract_jsonrpc_from_sse(raw_text: str, *, expected_id: Optional[int] = None) -> dict[str, Any]:
    """Parse an SSE Streamable-HTTP response body and extract the matching JSON-RPC object."""
    data_lines: list[str] = []
    candidates: list[dict[str, Any]] = []

    def _flush() -> None:
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or len(joined.encode("utf-8")) > MAX_SSE_EVENT_BYTES:
            return
        try:
            obj = json.loads(joined)
        except json.JSONDecodeError:
            return
        if isinstance(obj, dict):
            candidates.append(obj)

    for raw_line in raw_text.splitlines():
        if len(raw_line.encode("utf-8")) > MAX_SSE_LINE_BYTES:
            raise ValueError("MCP SSE line exceeded maximum allowed size")
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    _flush()

    if expected_id is not None:
        for item in candidates:
            if item.get("id") == expected_id:
                return item
    if candidates:
        return candidates[-1]
    raise ValueError("No valid JSON-RPC payload found in MCP SSE response")


async def _post_mcp_jsonrpc(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    expect_body: bool = True,
) -> tuple[Optional[dict[str, Any]], httpx.Headers]:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    async with client.stream("POST", url, content=body_bytes, headers=headers) as resp:
        status = resp.status_code
        if 300 <= status < 400:
            raise ValueError(f"MCP target returned redirect HTTP {status} (redirect_blocked)")
        if not (200 <= status < 300):
            raise ValueError(f"MCP target returned HTTP {status}")
        resp_headers = resp.headers
        if not expect_body or status in (202, 204):
            return None, resp_headers
        raw_bytes = await _read_bounded_body(resp, max_bytes=MAX_MCP_JSON_BYTES)
        content_type = (resp_headers.get("content-type") or "").lower()
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return None, resp_headers
        if "text/event-stream" in content_type:
            parsed = _extract_jsonrpc_from_sse(text, expected_id=payload.get("id"))
        else:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("MCP target returned invalid JSON payload") from exc
            if not isinstance(parsed, dict):
                raise ValueError("MCP target JSON-RPC response must be an object")
        return parsed, resp_headers


async def discover_mcp_server(
    target_url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Perform read-only MCP Streamable-HTTP discovery (initialize -> initialized -> tools/list).

    Never executes any discovered tool and never echoes credentials or URL query parameters.
    """
    cleaned_url, pinned_ips = await asyncio.to_thread(resolve_and_validate_mcp_target_url, target_url)
    runtime_headers: dict[str, str] = {}
    if isinstance(headers, dict):
        for k, v in headers.items():
            ks = str(k).strip()
            vs = str(v)
            if not ks or "\n" in ks or "\r" in ks or "\n" in vs or "\r" in vs:
                raise ValueError(f"Invalid header key/value for {ks!r}")
            if ks.lower() == "host":
                raise ValueError("Custom Host header is not allowed")
            runtime_headers[ks] = vs

    _enforce_plain_http_loopback(cleaned_url, pinned_ips, runtime_headers)

    httpx_url = httpx.URL(cleaned_url)
    target_host = (httpx_url.raw_host or b"").decode("ascii", errors="ignore").strip().lower().rstrip(".")
    sanitized_url = sanitize_target_url(cleaned_url)

    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Accept-Encoding": "identity",
        **runtime_headers,
    }
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    transport = _build_pinned_stream_transport(target_host, pinned_ips, limits=limits)
    timeout = httpx.Timeout(max(1.0, float(timeout_seconds)), connect=min(10.0, max(1.0, float(timeout_seconds))))

    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        timeout=timeout,
    ) as client:
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "jmeter-ai-agent-bench", "version": "1.0.0"},
            },
        }
        init_resp, init_headers = await _post_mcp_jsonrpc(client, cleaned_url, init_payload, base_headers)
        if not isinstance(init_resp, dict) or "error" in init_resp:
            err = (init_resp or {}).get("error") if isinstance(init_resp, dict) else None
            code = err.get("code") if isinstance(err, dict) else "unknown"
            raise ValueError(f"MCP initialize failed (jsonrpc_{code})")

        session_id = (init_headers.get("mcp-session-id") or "").strip()
        session_headers = dict(base_headers)
        if session_id:
            session_headers["Mcp-Session-Id"] = session_id

        # Send notifications/initialized (best-effort per Streamable-HTTP spec)
        notif_payload = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        try:
            await _post_mcp_jsonrpc(client, cleaned_url, notif_payload, session_headers, expect_body=False)
        except Exception:
            pass

        list_payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        list_resp, _ = await _post_mcp_jsonrpc(client, cleaned_url, list_payload, session_headers)
        if not isinstance(list_resp, dict) or "error" in list_resp:
            err = (list_resp or {}).get("error") if isinstance(list_resp, dict) else None
            code = err.get("code") if isinstance(err, dict) else "unknown"
            raise ValueError(f"MCP tools/list failed (jsonrpc_{code})")

    init_result = init_resp.get("result") if isinstance(init_resp.get("result"), dict) else {}
    protocol_version = str(init_result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
    server_info = init_result.get("serverInfo") if isinstance(init_result.get("serverInfo"), dict) else {}

    list_result = list_resp.get("result") if isinstance(list_resp.get("result"), dict) else {}
    raw_tools = list_result.get("tools") if isinstance(list_result.get("tools"), list) else []

    tools_catalog: list[dict[str, Any]] = []
    safe_skeleton: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"]).strip()
        desc = str(item.get("description") or "")[:300]
        input_schema = item.get("inputSchema") if isinstance(item.get("inputSchema"), dict) else {}
        annotations = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        read_only_hint = annotations.get("readOnlyHint") if isinstance(annotations.get("readOnlyHint"), bool) else None
        destructive_hint = (
            annotations.get("destructiveHint") if isinstance(annotations.get("destructiveHint"), bool) else None
        )
        idempotent_hint = (
            annotations.get("idempotentHint") if isinstance(annotations.get("idempotentHint"), bool) else None
        )
        recommended = read_only_hint is True and destructive_hint is not True
        entry = {
            "name": name,
            "description": desc,
            "inputSchema": input_schema,
            "readOnlyHint": read_only_hint,
            "destructiveHint": destructive_hint,
            "idempotentHint": idempotent_hint,
            "recommended_for_benchmark": recommended,
        }
        tools_catalog.append(entry)
        if recommended:
            safe_skeleton.append(
                {
                    "name": name,
                    "arguments": _skeleton_from_schema(input_schema),
                    "weight": 1,
                }
            )

    return {
        "target_url": sanitized_url,
        "protocol_version": protocol_version,
        "server_info": {
            "name": str(server_info.get("name") or ""),
            "version": str(server_info.get("version") or ""),
        },
        "session_supported": bool(session_id),
        "total_tools": len(tools_catalog),
        "read_only_count": len(safe_skeleton),
        "tools": tools_catalog,
        "safe_skeleton": safe_skeleton,
        "note": (
            "Read-only discovery completed. Only tools with annotations.readOnlyHint=true are included in "
            "safe_skeleton; write or unannotated tools are never auto-executed."
        ),
    }
