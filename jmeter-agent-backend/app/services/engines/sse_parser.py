"""Bounded SSE line/frame reader and OpenAI/Anthropic streaming chunk parsers.

Extracted from ``async_stream_engine.py`` for modular testing and maintenance.
"""

from __future__ import annotations

import asyncio
import http
import json
import re
import zlib
from typing import Any, Callable, Optional

import httpx

MAX_SSE_LINE_BYTES = 256 * 1024
MAX_SSE_EVENT_BYTES = 512 * 1024
MAX_ERROR_SNIPPET_CHARS = 200
MAX_ERROR_READ_BYTES = 4096
ERROR_READ_TIMEOUT_SECONDS = 0.1

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b((?:bearer|basic|token)\s+)[A-Za-z0-9._\-~+/=]{6,}"),
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{10,})"),
    re.compile(
        r"(?i)(['\"]?(?:proxy-authorization|authorization|x-api-key|api[_-]?key|access[_-]?token|token|secret|password)['\"]?\s*[:=]\s*['\"]?)"
        r"(?:(?:bearer|basic|token)\s+)?([^'\"\s,;}{\]]{4,})"
    ),
)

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


def sanitize_error_snippet(raw: Any, *, max_len: int = MAX_ERROR_SNIPPET_CHARS) -> str:
    """Return a single-line, secret-redacted, length-bounded diagnostic snippet."""
    if raw is None:
        return ""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    text = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", text)
    text = _SECRET_PATTERNS[1].sub("[REDACTED]", text)
    text = _SECRET_PATTERNS[2].sub(r"\1[REDACTED]", text)
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


async def read_bounded_error_summary(
    resp: httpx.Response,
    *,
    max_bytes: int = MAX_ERROR_READ_BYTES,
    timeout: float = ERROR_READ_TIMEOUT_SECONDS,
) -> str:
    """Read a bounded, sanitized error summary from an HTTP response (also draining Keep-Alive tail)."""
    buf = bytearray()

    async def _read_chunked() -> None:
        async for chunk in resp.aiter_raw():
            if not chunk:
                continue
            remaining = max_bytes - len(buf)
            if remaining <= 0:
                break
            buf.extend(chunk[:remaining])
            if len(buf) >= max_bytes:
                break

    already_decoded = bool(getattr(resp, "is_stream_consumed", False))
    if already_decoded:
        try:
            raw_loaded = resp.content
            if raw_loaded:
                buf.extend(raw_loaded[:max_bytes])
        except Exception:
            pass
    else:
        try:
            await asyncio.wait_for(_read_chunked(), timeout=timeout)
        except Exception:
            pass

    snippet = ""
    if buf:
        encoding = (resp.headers.get("content-encoding") or "").strip().lower()
        raw_bytes = bytes(buf)
        if not already_decoded and encoding in ("gzip", "x-gzip"):
            try:
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                out = decomp.decompress(raw_bytes, max_bytes)
                raw_bytes = b"" if decomp.unconsumed_tail else out
            except zlib.error:
                raw_bytes = b""
        elif not already_decoded and encoding == "deflate":
            try:
                decomp = zlib.decompressobj()
                out = decomp.decompress(raw_bytes, max_bytes)
                raw_bytes = b"" if decomp.unconsumed_tail else out
            except zlib.error:
                try:
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                    out = decomp.decompress(raw_bytes, max_bytes)
                    raw_bytes = b"" if decomp.unconsumed_tail else out
                except zlib.error:
                    raw_bytes = b""
        elif not already_decoded and encoding not in ("", "identity"):
            raw_bytes = b""

        if raw_bytes:
            text = raw_bytes.decode("utf-8", errors="replace").strip()
            extracted = text
            if text.startswith("{"):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        err_obj = parsed.get("error")
                        if isinstance(err_obj, dict):
                            err_msg = err_obj.get("message") or err_obj.get("type") or err_obj.get("code")
                            if err_msg:
                                extracted = str(err_msg)
                        elif isinstance(err_obj, str) and err_obj.strip():
                            extracted = err_obj
                        elif parsed.get("message"):
                            extracted = str(parsed["message"])
                        elif parsed.get("detail"):
                            extracted = str(parsed["detail"])
                except json.JSONDecodeError:
                    pass
            snippet = sanitize_error_snippet(extracted)

    retry_after = sanitize_error_snippet(resp.headers.get("retry-after") or "", max_len=32)
    parts: list[str] = []
    if snippet:
        parts.append(snippet)
    if retry_after:
        parts.append(f"retry_after={retry_after}")
    return "; ".join(parts)


def merge_headers_ci(base: dict[str, str], overrides: dict[str, str]) -> dict[str, str]:
    """Merge HTTP headers case-insensitively, dropping any Host header."""
    merged: dict[str, str] = {}
    lower_to_key: dict[str, str] = {}
    for k, v in base.items():
        ks = str(k).strip()
        if not ks or ks.lower() == "host":
            continue
        merged[ks] = str(v)
        lower_to_key[ks.lower()] = ks
    for k, v in overrides.items():
        ks = str(k).strip()
        if not ks or ks.lower() == "host":
            continue
        lk = ks.lower()
        existing = lower_to_key.get(lk)
        if existing is not None and existing != ks:
            merged.pop(existing, None)
        merged[ks] = str(v)
        lower_to_key[lk] = ks
    return merged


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
    """Parse one assembled OpenAI SSE event payload. Returns True if stream reached [DONE] or mid-stream error."""
    if data_str == "[DONE]":
        state["stream_completed"] = True
        return True
    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False

    err_obj = payload.get("error")
    if err_obj is not None:
        if isinstance(err_obj, dict):
            raw_type = str(err_obj.get("type") or err_obj.get("code") or "").strip().lower()
            raw_msg = str(err_obj.get("message") or "").strip()
        else:
            raw_type = ""
            raw_msg = str(err_obj).strip()
        safe_type = re.sub(r"[^a-z0-9_.-]+", "_", raw_type)[:48].strip("_") if raw_type else ""
        state["protocol_error_code"] = safe_type or "openai_stream_error"
        if raw_msg:
            state["error_detail"] = sanitize_error_snippet(raw_msg)
        state["interrupted"] = True
        return True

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
        raw_msg = str(err.get("message") or "").strip()
        if raw_msg:
            state["error_detail"] = sanitize_error_snippet(raw_msg)
        state["interrupted"] = True
        return True
    return False


class _SSEFrameTooLarge(Exception):
    """Raised when an SSE line or assembled event exceeds safety limits."""


class _UnsupportedContentEncoding(Exception):
    """Raised when an SSE response uses an unsupported Content-Encoding such as br or zstd."""

    def __init__(self, encoding: str):
        super().__init__(f"Unsupported SSE Content-Encoding: {encoding}")
        self.encoding = encoding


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
    raw_iter: Any = None,
):
    """Yield bounded SSE lines (LF, CR, CRLF) with bounded decompression to prevent memory bombs."""
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    decomp = None
    deflate_raw_fallback_pending = False
    if encoding in ("gzip", "x-gzip"):
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decomp = zlib.decompressobj()
        deflate_raw_fallback_pending = True
    elif encoding not in ("", "identity"):
        raise _UnsupportedContentEncoding(encoding)

    buf = bytearray()
    skip_next_lf = False
    chunk_iter = raw_iter if raw_iter is not None else resp.aiter_raw()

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
                    raise _SSEFrameTooLarge() from None
                break
            if cr_idx != -1 and (lf_idx == -1 or cr_idx < lf_idx):
                if cr_idx > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge() from None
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
                    raise _SSEFrameTooLarge() from None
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
                pending = decomp.unconsumed_tail
                while pending:
                    try:
                        decoded = decomp.decompress(pending, MAX_SSE_LINE_BYTES + 1)
                    except zlib.error as exc:
                        raise httpx.DecodingError("Invalid compressed SSE stream") from exc
                    if decoded:
                        buf.extend(decoded)
                        for ln in _extract_lines():
                            yield ln
                    pending = decomp.unconsumed_tail
                    if pending and len(buf) > MAX_SSE_LINE_BYTES:
                        raise _SSEFrameTooLarge() from None
                try:
                    tail = decomp.flush(MAX_SSE_LINE_BYTES + 1)
                except zlib.error as exc:
                    raise httpx.DecodingError("Invalid compressed SSE stream") from exc
                if len(tail) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge() from None
                if tail:
                    buf.extend(tail)
                    for ln in _extract_lines():
                        yield ln
            if buf:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge() from None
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
                    deflate_raw_fallback_pending = False
                except zlib.error as exc:
                    if deflate_raw_fallback_pending:
                        deflate_raw_fallback_pending = False
                        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                        try:
                            decoded = decomp.decompress(pending, MAX_SSE_LINE_BYTES)
                        except zlib.error as raw_exc:
                            raise httpx.DecodingError("Invalid compressed SSE stream") from raw_exc
                    else:
                        raise httpx.DecodingError("Invalid compressed SSE stream") from exc
                if decoded:
                    buf.extend(decoded)
                    for ln in _extract_lines():
                        yield ln
                pending = decomp.unconsumed_tail
                if pending and len(buf) > MAX_SSE_LINE_BYTES:
                    raise _SSEFrameTooLarge() from None
