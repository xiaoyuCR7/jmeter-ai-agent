"""Bounded SSE line/frame reader and OpenAI/Anthropic streaming chunk parsers.

Extracted from ``async_stream_engine.py`` for modular testing and maintenance.
"""

from __future__ import annotations

import asyncio
import http
import json
import zlib
from typing import Any, Callable, Optional

import httpx

MAX_SSE_LINE_BYTES = 256 * 1024
MAX_SSE_EVENT_BYTES = 512 * 1024

_ALLOWED_ANTHROPIC_ERROR_TYPES = frozenset({
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    "not_found_error",
    "request_too_large",
    "rate_limit_error",
    "api_error",
    "overloaded_error",
})

_ALLOWED_FINISH_REASONS = frozenset({
    "stop",
    "length",
    "content_filter",
    "tool_calls",
    "function_call",
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "pause_turn",
    "refusal",
})


def _bound_finish_reason(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return cleaned if cleaned in _ALLOWED_FINISH_REASONS else "other"


def _parse_openai_sse_chunk(
    data_str: str,
    *,
    now_mono: float,
    req_start_mono: float,
    state: dict[str, Any],
) -> bool:
    """Parse one assembled OpenAI SSE event payload. Returns True if stream reached [DONE]."""
    if data_str == "[DONE]":
        state["stream_completed"] = True
        return True
    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False

    usage = payload.get("usage")
    if isinstance(usage, dict):
        comp_tokens = usage.get("completion_tokens")
        if isinstance(comp_tokens, int) and not isinstance(comp_tokens, bool) and comp_tokens >= 0:
            state["usage_tokens"] = comp_tokens

    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice0.get("delta") if isinstance(choice0.get("delta"), dict) else {}
        token_text = delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")
        has_token_delta = isinstance(token_text, str) and len(token_text) > 0
        if not has_token_delta:
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        if fn.get("arguments") or fn.get("name") or tc.get("id"):
                            has_token_delta = True
                            break
            if not has_token_delta:
                fn_call = delta.get("function_call")
                if isinstance(fn_call, dict) and (fn_call.get("arguments") or fn_call.get("name")):
                    has_token_delta = True
        if has_token_delta:
            if state["ttft_ms"] is None:
                state["ttft_ms"] = round((now_mono - req_start_mono) * 1000.0, 3)
            state["last_token_mono"] = now_mono
            state["chunk_tokens"] += 1
        finish_reason = _bound_finish_reason(choice0.get("finish_reason"))
        if finish_reason:
            state["finish_reason"] = finish_reason
            state["has_finish_reason"] = True
    return False


def _parse_anthropic_sse_chunk(
    event_name: str,
    data_str: str,
    *,
    now_mono: float,
    req_start_mono: float,
    state: dict[str, Any],
) -> bool:
    """Parse one assembled Anthropic SSE event payload. Returns True if stream reached message_stop or error."""
    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False

    ev_type = (event_name or str(payload.get("type") or "")).strip()
    if ev_type == "content_block_delta":
        delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
        token_text = delta.get("text") or delta.get("thinking") or delta.get("partial_json")
        if isinstance(token_text, str) and len(token_text) > 0:
            if state["ttft_ms"] is None:
                state["ttft_ms"] = round((now_mono - req_start_mono) * 1000.0, 3)
            state["last_token_mono"] = now_mono
            state["chunk_tokens"] += 1
    elif ev_type == "message_delta":
        delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
        stop_reason = _bound_finish_reason(delta.get("stop_reason"))
        if stop_reason:
            state["finish_reason"] = stop_reason
            state["has_finish_reason"] = True
        usage = payload.get("usage")
        if isinstance(usage, dict):
            out_tokens = usage.get("output_tokens")
            if isinstance(out_tokens, int) and not isinstance(out_tokens, bool) and out_tokens >= 0:
                state["usage_tokens"] = out_tokens
    elif ev_type == "message_stop":
        state["stream_completed"] = True
        return True
    elif ev_type == "error":
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        raw_err_type = str(err.get("type") or "").strip().lower()
        state["protocol_error_code"] = (
            raw_err_type if raw_err_type in _ALLOWED_ANTHROPIC_ERROR_TYPES else "anthropic_stream_error"
        )
        state["interrupted"] = True
        return True
    return False


class _SSEFrameTooLarge(Exception):
    """Raised when an SSE line or assembled event exceeds safety limits."""


def _safe_http_reason(status_code: int) -> str:
    try:
        return http.HTTPStatus(status_code).phrase
    except ValueError:
        return f"HTTP {status_code}" if status_code else ""


async def _iter_bounded_sse_lines(
    resp: httpx.Response,
    *,
    get_timeout: Callable[[], float],
    stop_event: asyncio.Event,
):
    """Yield bounded SSE lines (LF, CR, CRLF) with bounded decompression to prevent memory bombs."""
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    decomp = None
    if encoding in ("gzip", "x-gzip"):
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decomp = zlib.decompressobj()
    elif encoding not in ("", "identity"):
        raise _SSEFrameTooLarge()

    buf = bytearray()
    skip_next_lf = False
    chunk_iter = resp.aiter_raw()

    def _extract_lines():
        nonlocal skip_next_lf
        out: list[str] = []
        if skip_next_lf and buf.startswith(b"\n"):
            del buf[:1]
            skip_next_lf = False
        elif skip_next_lf and buf:
            skip_next_lf = False
        while True:
            lf_idx = buf.find(b"\n")
            cr_idx = buf.find(b"\r")
            if lf_idx == -1 and cr_idx == -1:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
                break
            if cr_idx != -1 and (lf_idx == -1 or cr_idx < lf_idx):
                if cr_idx > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
                raw_line = bytes(buf[:cr_idx])
                if cr_idx + 1 < len(buf) and buf[cr_idx + 1] == ord(b"\n"):
                    del buf[: cr_idx + 2]
                else:
                    if cr_idx + 1 == len(buf):
                        skip_next_lf = True
                    del buf[: cr_idx + 1]
                out.append(raw_line.decode("utf-8", errors="replace"))
            else:
                if lf_idx > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
                raw_line = bytes(buf[:lf_idx])
                del buf[: lf_idx + 1]
                out.append(raw_line.decode("utf-8", errors="replace"))
        return out

    while True:
        if stop_event.is_set():
            return
        timeout = get_timeout()
        if timeout <= 0:
            raise asyncio.TimeoutError()
        try:
            raw_chunk = await asyncio.wait_for(chunk_iter.__anext__(), timeout=timeout)
        except StopAsyncIteration:
            if decomp is not None:
                try:
                    tail = decomp.flush(MAX_SSE_LINE_BYTES + 1)
                except zlib.error as exc:
                    raise httpx.DecodingError("Invalid compressed SSE stream") from exc
                if len(tail) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
                if tail:
                    buf.extend(tail)
                    for ln in _extract_lines():
                        yield ln
            if buf:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
                yield buf.decode("utf-8", errors="replace")
            return
        if not raw_chunk:
            continue
        if decomp is None:
            buf.extend(raw_chunk)
            for ln in _extract_lines():
                yield ln
        else:
            pending = raw_chunk
            while pending:
                try:
                    decoded = decomp.decompress(pending, MAX_SSE_LINE_BYTES)
                except zlib.error as exc:
                    raise httpx.DecodingError("Invalid compressed SSE stream") from exc
                if decoded:
                    buf.extend(decoded)
                    for ln in _extract_lines():
                        yield ln
                pending = decomp.unconsumed_tail
                if pending and len(buf) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge()
