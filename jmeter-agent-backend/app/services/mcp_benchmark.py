"""MCP Streamable-HTTP discovery and target-URL policy/SSRF validation."""

from __future__ import annotations

import asyncio
import codecs
import ipaddress
import json
import math
import time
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
from app.services.engines.sse_parser import (
    merge_headers_ci,
    read_bounded_error_summary,
)
from app.services.http_safety import drain_response_bounded

MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB safety bound per discovery response


class _MCPResponseSizeLimitError(ValueError):
    """Raised when a local response byte-limit guard is exceeded during MCP reading."""
MAX_MCP_DISCOVERY_TOTAL_BYTES = 4 * 1024 * 1024  # 4 MiB cumulative bound across paginated tools/list
MAX_MCP_DISCOVERY_PAGES = 50


def resolve_and_validate_mcp_target_url(
    url: str,
    *,
    skip_host_allowlist: bool = False,
    allow_proxy_resolution: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """Validate MCP target URL scheme, cloud-metadata IP block, and policy host rules.

    Returns ``(cleaned_url, pinned_ips)``.
    When ``skip_host_allowlist=True`` (explicitly approved via an approval ticket), hard-deny
    redlines (cloud metadata IP, scheme, and ``denied_hosts``) are still enforced.
    """
    cleaned, pinned_ips = resolve_and_validate_stream_target_url(
        url, allow_proxy_resolution=allow_proxy_resolution
    )

    # Enforce policy.yaml denied_hosts / allowed_hosts when configured or in headless mode.
    policy_path = (settings.POLICY_FILE or "").strip()
    if policy_path or settings.DEPLOY_MODE == "headless":
        from app.services.policy import _matches_patterns, _normalize_host, load_policy

        host = _normalize_host(cleaned)
        if not host:
            raise ValueError("MCP target URL host could not be normalized")
        evaluator = load_policy(policy_path)
        if evaluator.config is None:
            raise ValueError(evaluator.load_error or "Policy file could not be loaded (fail-closed)")
        if _matches_patterns(host, evaluator.config.denied_hosts):
            raise ValueError(f"MCP target host '{host}' is denied by policy")
        if (
            not skip_host_allowlist
            and evaluator.config.allowed_hosts
            and not _matches_patterns(host, evaluator.config.allowed_hosts)
        ):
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
        required = {k for k in (schema.get("required") or []) if isinstance(k, str)} if isinstance(schema.get("required"), list) else set()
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


def _jsonrpc_ids_match(actual: Any, expected: Any) -> bool:
    """Compare JSON-RPC 2.0 request/response IDs strictly (avoiding bool/int equality)."""
    if expected is None:
        return True
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    return actual == expected


def _validate_jsonrpc_envelope(
    parsed: Any,
    *,
    expected_id: Any = None,
    method: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Validate a JSON-RPC 2.0 MCP response envelope.

    Returns ``(is_valid, error_code)`` where ``error_code`` is ``None`` on success.
    """
    if not isinstance(parsed, dict):
        return False, "invalid_json"
    if parsed.get("jsonrpc") != "2.0":
        return False, "invalid_jsonrpc_envelope"
    if expected_id is not None:
        if "id" not in parsed or not _jsonrpc_ids_match(parsed.get("id"), expected_id):
            return False, "jsonrpc_id_mismatch"
    if "error" in parsed and parsed["error"] is not None:
        err_obj = parsed["error"]
        code = err_obj.get("code") if isinstance(err_obj, dict) else None
        if isinstance(code, int) and not isinstance(code, bool):
            return False, f"jsonrpc_{code}"
        return False, "jsonrpc_error"
    res_obj = parsed.get("result")
    if not isinstance(res_obj, dict):
        return False, "invalid_jsonrpc_envelope"
    if method == "initialize":
        if not any(k in res_obj for k in ("protocolVersion", "capabilities", "serverInfo")):
            return False, "invalid_jsonrpc_envelope"
    elif method == "tools/list":
        if not isinstance(res_obj.get("tools"), list):
            return False, "invalid_jsonrpc_envelope"
    elif method == "tools/call":
        if res_obj.get("isError") is True:
            return False, "tool_is_error"
        has_content = isinstance(res_obj.get("content"), list)
        has_structured = isinstance(res_obj.get("structuredContent"), dict)
        if not (has_content or has_structured):
            return False, "invalid_jsonrpc_envelope"
    return True, None


def _make_decompressor(resp: httpx.Response) -> Optional[Any]:
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoding in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if encoding == "deflate":
        return zlib.decompressobj()
    if encoding not in ("", "identity"):
        raise ValueError(f"Unsupported MCP response Content-Encoding: {encoding}")
    return None


async def _read_bounded_body(resp: httpx.Response, *, max_bytes: int) -> bytes:
    decompressor = _make_decompressor(resp)

    buf = bytearray()
    raw_bytes = 0
    async for raw_chunk in resp.aiter_raw():
        if not raw_chunk:
            continue
        raw_bytes += len(raw_chunk)
        if raw_bytes > max_bytes:
            raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
        if decompressor is not None:
            remaining = max_bytes - len(buf) + 1
            try:
                decoded = decompressor.decompress(raw_chunk, remaining)
            except zlib.error as exc:
                raise ValueError("MCP server response had malformed compression") from exc
            if len(buf) + len(decoded) > max_bytes or decompressor.unconsumed_tail:
                raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
            buf.extend(decoded)
        else:
            if len(buf) + len(raw_chunk) > max_bytes:
                raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
            buf.extend(raw_chunk)
    if decompressor is not None:
        remaining = max_bytes - len(buf) + 1
        try:
            tail = decompressor.flush(remaining)
        except zlib.error as exc:
            raise ValueError("MCP server response had malformed compression") from exc
        if len(buf) + len(tail) > max_bytes:
            raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
        buf.extend(tail)
    return bytes(buf)


def _is_jsonrpc_response_envelope(obj: dict[str, Any]) -> bool:
    """Return True for a JSON-RPC 2.0 response (result or error), False for server-initiated requests/notifications."""
    if obj.get("jsonrpc") != "2.0":
        return False
    if "method" in obj:
        return False
    return "result" in obj or "error" in obj


async def _read_bounded_mcp_sse(
    resp: httpx.Response,
    *,
    max_bytes: int,
    expected_id: Any = None,
    raw_iter: Any = None,
) -> tuple[dict[str, Any], int]:
    """Incrementally read a bounded MCP SSE stream and return as soon as a matching JSON-RPC reply arrives.

    Recognizes CR, LF, and CRLF line endings across chunk boundaries per the SSE specification and
    discards any trailing unterminated event at EOF (only complete blank-line-delimited events dispatch).
    """
    decompressor = _make_decompressor(resp)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    total_bytes = 0
    line_buf = ""
    pending_cr = False
    data_lines: list[str] = []

    def _try_flush_event() -> Optional[dict[str, Any]]:
        if not data_lines:
            return None
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or len(joined.encode("utf-8")) > MAX_SSE_EVENT_BYTES:
            return None
        try:
            obj = json.loads(joined)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict) or not _is_jsonrpc_response_envelope(obj):
            return None
        if expected_id is not None:
            if "id" in obj and _jsonrpc_ids_match(obj.get("id"), expected_id):
                return obj
            return None
        return obj

    def _consume_line(raw_line: str) -> Optional[dict[str, Any]]:
        if len(raw_line.encode("utf-8")) > MAX_SSE_LINE_BYTES:
            raise _MCPResponseSizeLimitError("MCP SSE line exceeded maximum allowed size")
        # Per SSE specification, only a truly empty line dispatches the event (whitespace-only lines do not).
        if raw_line == "":
            return _try_flush_event()
        if raw_line.startswith(":"):
            return None
        if raw_line.startswith("data:"):
            val = raw_line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
        return None

    def _process_text(text_chunk: str) -> Optional[dict[str, Any]]:
        nonlocal line_buf, pending_cr
        if not text_chunk:
            return None
        start = 0
        if pending_cr:
            pending_cr = False
            if text_chunk.startswith("\n"):
                start = 1
        i = start
        n = len(text_chunk)
        while i < n:
            ch = text_chunk[i]
            if ch == "\n":
                matched = _consume_line(line_buf)
                line_buf = ""
                if matched is not None:
                    return matched
                i += 1
            elif ch == "\r":
                matched = _consume_line(line_buf)
                line_buf = ""
                if matched is not None:
                    return matched
                if i + 1 < n and text_chunk[i + 1] == "\n":
                    i += 2
                else:
                    if i + 1 == n:
                        pending_cr = True
                    i += 1
            else:
                j = i + 1
                while j < n and text_chunk[j] not in ("\r", "\n"):
                    j += 1
                line_buf += text_chunk[i:j]
                if len(line_buf.encode("utf-8")) > MAX_SSE_LINE_BYTES:
                    raise _MCPResponseSizeLimitError("MCP SSE line exceeded maximum allowed size")
                i = j
        return None

    raw_bytes = 0
    chunk_iter = raw_iter if raw_iter is not None else resp.aiter_raw()
    async for raw_chunk in chunk_iter:
        if not raw_chunk:
            continue
        raw_bytes += len(raw_chunk)
        if raw_bytes > max_bytes:
            raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
        if decompressor is not None:
            remaining = max_bytes - total_bytes + 1
            try:
                decoded_bytes = decompressor.decompress(raw_chunk, remaining)
            except zlib.error as exc:
                raise ValueError("MCP server response had malformed compression") from exc
            if total_bytes + len(decoded_bytes) > max_bytes or decompressor.unconsumed_tail:
                raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
        else:
            if total_bytes + len(raw_chunk) > max_bytes:
                raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
            decoded_bytes = raw_chunk
        total_bytes += len(decoded_bytes)
        matched = _process_text(decoder.decode(decoded_bytes, final=False))
        if matched is not None:
            return matched, total_bytes

    if decompressor is not None:
        remaining = max_bytes - total_bytes + 1
        try:
            tail = decompressor.flush(remaining)
        except zlib.error as exc:
            raise ValueError("MCP server response had malformed compression") from exc
        if total_bytes + len(tail) > max_bytes:
            raise _MCPResponseSizeLimitError("MCP server response exceeded maximum allowed size")
        total_bytes += len(tail)
        matched = _process_text(decoder.decode(tail, final=False))
        if matched is not None:
            return matched, total_bytes

    matched = _process_text(decoder.decode(b"", final=True))
    if matched is not None:
        return matched, total_bytes
    # Per SSE specification, an unterminated event without a trailing blank line is discarded on EOF.
    raise ValueError("No matching JSON-RPC payload found in MCP SSE response")


def _extract_jsonrpc_from_sse(raw_text: str, *, expected_id: Optional[int] = None) -> dict[str, Any]:
    """Parse an SSE Streamable-HTTP response body and extract the matching JSON-RPC response object."""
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
        if isinstance(obj, dict) and _is_jsonrpc_response_envelope(obj):
            candidates.append(obj)

    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    # Only complete lines (terminated by a line break) participate; a trailing blank line dispatches the last event.
    for raw_line in lines[:-1]:
        if len(raw_line.encode("utf-8")) > MAX_SSE_LINE_BYTES:
            raise _MCPResponseSizeLimitError("MCP SSE line exceeded maximum allowed size")
        if raw_line == "":
            _flush()
            continue
        if raw_line.startswith(":"):
            continue
        if raw_line.startswith("data:"):
            val = raw_line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)

    if expected_id is not None:
        for item in candidates:
            if "id" in item and _jsonrpc_ids_match(item.get("id"), expected_id):
                return item
        raise ValueError("No matching JSON-RPC payload found in MCP SSE response")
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
    max_bytes: int = MAX_MCP_JSON_BYTES,
) -> tuple[Optional[dict[str, Any]], httpx.Headers, int]:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    expected_id = payload.get("id")
    async with client.stream("POST", url, content=body_bytes, headers=headers) as resp:
        status = resp.status_code
        if 300 <= status < 400:
            await drain_response_bounded(resp)
            raise ValueError(f"MCP target returned redirect HTTP {status} (redirect_blocked)")
        if not (200 <= status < 300):
            err_detail = await read_bounded_error_summary(resp)
            msg = f"MCP target returned HTTP {status}: {err_detail}" if err_detail else f"MCP target returned HTTP {status}"
            raise ValueError(msg)
        resp_headers = resp.headers
        if not expect_body or status in (202, 204):
            await drain_response_bounded(resp)
            return None, resp_headers, 0
        content_type = (resp_headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            sse_raw_iter = resp.aiter_raw()
            parsed, recv_len = await _read_bounded_mcp_sse(
                resp, max_bytes=max_bytes, expected_id=expected_id, raw_iter=sse_raw_iter
            )
            await drain_response_bounded(resp, raw_iter=sse_raw_iter)
            return parsed, resp_headers, recv_len
        raw_bytes = await _read_bounded_body(resp, max_bytes=max_bytes)
        recv_len = len(raw_bytes)
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return None, resp_headers, recv_len
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError("MCP target returned invalid JSON payload") from exc
        if not isinstance(parsed, dict):
            raise ValueError("MCP target JSON-RPC response must be an object")
        if expected_id is not None:
            if parsed.get("jsonrpc") != "2.0" or "id" not in parsed or not _jsonrpc_ids_match(parsed.get("id"), expected_id):
                raise ValueError("MCP target returned invalid JSON-RPC envelope or mismatched id")
        return parsed, resp_headers, recv_len


async def discover_mcp_server(
    target_url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Perform read-only MCP Streamable-HTTP discovery (initialize -> initialized -> tools/list).

    Never executes any discovered tool and never echoes credentials or URL query parameters.
    """
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ValueError("timeout_seconds must be a finite positive number")
    try:
        timeout_val = float(timeout_seconds)
    except OverflowError as exc:
        raise ValueError("timeout_seconds must be a finite positive number") from exc
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise ValueError("timeout_seconds must be a finite positive number")
    cleaned_url, pinned_ips = await asyncio.to_thread(
        resolve_and_validate_mcp_target_url,
        target_url,
        allow_proxy_resolution=True,
    )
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
    target_host = (httpx_url.raw_host or b"").decode("ascii", errors="ignore").strip().lower()
    sanitized_url = sanitize_target_url(cleaned_url)

    base_headers = merge_headers_ci(
        {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
        },
        runtime_headers,
    )
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    parsed_cleaned = urlsplit(cleaned_url)
    skip_proxy_for_loopback_http = (
        (parsed_cleaned.scheme or "").lower() == "http"
        and (bool(runtime_headers) or bool(parsed_cleaned.query))
    )
    transport = await asyncio.to_thread(
        _build_pinned_stream_transport,
        target_host,
        pinned_ips,
        limits=limits,
        target_url=cleaned_url,
        allow_proxy=not skip_proxy_for_loopback_http,
    )
    total_timeout = max(1.0, float(timeout_seconds))
    deadline = time.monotonic() + total_timeout
    timeout = httpx.Timeout(total_timeout, connect=min(10.0, total_timeout))

    session_id = ""
    raw_tools: list[Any] = []
    pages_fetched = 0
    truncated = False
    truncation_reason: Optional[str] = None

    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        timeout=timeout,
    ) as client:
        try:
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
            rem = max(0.1, deadline - time.monotonic())
            init_resp, init_headers, _ = await asyncio.wait_for(
                _post_mcp_jsonrpc(client, cleaned_url, init_payload, base_headers),
                timeout=rem,
            )
            ok_init, init_err = _validate_jsonrpc_envelope(init_resp, expected_id=1, method="initialize")
            if not ok_init:
                raise ValueError(f"MCP initialize failed ({init_err})")

            def _validate_header_val(val: str, name: str) -> str:
                if any(ord(c) < 32 or ord(c) >= 127 for c in val):
                    raise ValueError(f"Invalid {name} header value returned by MCP server")
                return val

            session_id = _validate_header_val((init_headers.get("mcp-session-id") or "").strip(), "Mcp-Session-Id")
            init_res = init_resp.get("result") if isinstance(init_resp, dict) and isinstance(init_resp.get("result"), dict) else {}
            negotiated_version = _validate_header_val(str(init_res.get("protocolVersion") or "").strip(), "MCP-Protocol-Version")
            session_headers = {k: v for k, v in base_headers.items() if k.lower() != "mcp-protocol-version"}
            if session_id:
                session_headers["Mcp-Session-Id"] = session_id
            if negotiated_version:
                session_headers["MCP-Protocol-Version"] = negotiated_version

            # Session is only ready after notifications/initialized succeeds.
            notif_payload = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            rem = max(0.1, deadline - time.monotonic())
            await asyncio.wait_for(
                _post_mcp_jsonrpc(client, cleaned_url, notif_payload, session_headers, expect_body=False),
                timeout=rem,
            )

            # Fetch all pages of tools/list following result.nextCursor within time/byte/page bounds.
            total_bytes = 0
            rpc_id = 2
            cursor: Optional[str] = None
            seen_cursors: set[str] = set()
            while True:
                if pages_fetched >= MAX_MCP_DISCOVERY_PAGES:
                    truncated = True
                    truncation_reason = "max_pages_reached"
                    break
                remaining_bytes = MAX_MCP_DISCOVERY_TOTAL_BYTES - total_bytes
                if remaining_bytes <= 0:
                    truncated = True
                    truncation_reason = "max_bytes_reached"
                    break
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    if pages_fetched == 0:
                        raise TimeoutError("MCP discovery timed out before fetching tools/list")
                    truncated = True
                    truncation_reason = "timeout_reached"
                    break
                list_params: dict[str, Any] = {"cursor": cursor} if cursor is not None else {}
                list_payload = {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/list", "params": list_params}
                try:
                    list_resp, _, page_bytes = await asyncio.wait_for(
                        _post_mcp_jsonrpc(
                            client,
                            cleaned_url,
                            list_payload,
                            session_headers,
                            max_bytes=min(MAX_MCP_JSON_BYTES, remaining_bytes),
                        ),
                        timeout=remaining_time,
                    )
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    if pages_fetched == 0:
                        raise
                    truncated = True
                    truncation_reason = "timeout_reached"
                    break
                except _MCPResponseSizeLimitError:
                    if pages_fetched > 0:
                        truncated = True
                        truncation_reason = "max_bytes_reached"
                        break
                    raise

                ok_list, list_err = _validate_jsonrpc_envelope(list_resp, expected_id=rpc_id, method="tools/list")
                if not ok_list:
                    raise ValueError(f"MCP tools/list failed ({list_err})")

                assert isinstance(list_resp, dict)
                list_result = list_resp["result"]
                raw_tools.extend(list_result["tools"])
                pages_fetched += 1
                total_bytes += page_bytes
                rpc_id += 1

                next_cursor = list_result.get("nextCursor")
                if isinstance(next_cursor, str) and next_cursor:
                    if next_cursor in seen_cursors:
                        truncated = True
                        truncation_reason = "cursor_cycle"
                        break
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                else:
                    break
        finally:
            if session_id:
                try:
                    del_headers = {k: v for k, v in base_headers.items() if k.lower() != "mcp-protocol-version"}
                    del_headers["Mcp-Session-Id"] = session_id
                    if "negotiated_version" in locals() and negotiated_version:
                        del_headers["MCP-Protocol-Version"] = negotiated_version

                    async def _close_discovery_session() -> None:
                        async with client.stream("DELETE", cleaned_url, headers=del_headers) as del_resp:
                            await drain_response_bounded(del_resp)

                    await asyncio.wait_for(
                        _close_discovery_session(),
                        timeout=min(2.0, total_timeout),
                    )
                except Exception:
                    pass

    assert isinstance(init_resp, dict)
    init_result = init_resp.get("result") if isinstance(init_resp.get("result"), dict) else {}
    protocol_version = str(init_result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
    server_info = init_result.get("serverInfo") if isinstance(init_result.get("serverInfo"), dict) else {}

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
        "pages_fetched": pages_fetched,
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "tools": tools_catalog,
        "safe_skeleton": safe_skeleton,
        "note": (
            "Read-only discovery completed. Only tools with annotations.readOnlyHint=true are included in "
            "safe_skeleton; write or unannotated tools are never auto-executed."
        ),
    }
