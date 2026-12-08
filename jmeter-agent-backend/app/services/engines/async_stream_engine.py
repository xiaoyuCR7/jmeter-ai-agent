"""Native asyncio streaming load engine (zero-Java) for LLM SSE & MCP workloads."""

from __future__ import annotations

import asyncio
import csv
import ipaddress
import json
import logging
import socket
import http
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.core.ids import validate_id
from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services.engines.base import STREAM_METRICS_FILE
from app.services.notifications import _PinnedNetworkBackend, _ip_is_blocked

logger = logging.getLogger(__name__)

JTL_FIELDNAMES = [
    "timeStamp",
    "elapsed",
    "label",
    "responseCode",
    "responseMessage",
    "threadName",
    "dataType",
    "success",
    "failureMessage",
    "bytes",
    "sentBytes",
    "grpThreads",
    "allThreads",
    "URL",
    "Latency",
    "IdleTime",
    "Connect",
]

MAX_WORKLOAD_CONCURRENCY = 500
PROGRESS_TICK_SECONDS = 1.0
MAX_SSE_LINE_BYTES = 256 * 1024
MAX_SSE_EVENT_BYTES = 512 * 1024
DEADLINE_GRACE_SECONDS = 2.0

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


def sanitize_target_url(url: str) -> str:
    """Return scheme://host[:port]/path with query, fragment, and userinfo stripped."""
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.hostname:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    path = parts.path or "/"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def resolve_and_validate_stream_target_url(url: str) -> tuple[str, tuple[str, ...]]:
    """Validate target URL scheme/host, reject cloud metadata IPs, and return pinned IPs."""
    if not isinstance(url, str):
        raise ValueError("Target URL must be a string")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048:
        raise ValueError("Target URL is empty or exceeds maximum length")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Target URL contains invalid control characters")
    try:
        httpx_url = httpx.URL(cleaned)
    except Exception as exc:
        raise ValueError("Target URL is malformed") from exc
    scheme = (httpx_url.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Target URL must use http or https")
    if httpx_url.username or httpx_url.password:
        raise ValueError("Target URL must not contain embedded credentials")
    raw_host_bytes = httpx_url.raw_host or b""
    host = raw_host_bytes.decode("ascii", errors="ignore").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Target URL must include a valid hostname")
    port = httpx_url.port or (443 if scheme == "https" else 80)

    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Target host '{host}' could not be resolved") from exc
    if not addrinfos:
        raise ValueError(f"Target host '{host}' resolved to no addresses")

    validated_ips: list[str] = []
    for _fam, _st, _proto, _canon, sockaddr in addrinfos:
        try:
            ip_obj = ipaddress.ip_address(sockaddr[0])
        except ValueError as exc:
            raise ValueError(f"Target host '{host}' resolved to invalid IP address") from exc
        # Cloud metadata IPs are always blocked even when private/loopback targets are allowed by policy.
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError(f"Target host '{host}' resolved to a blocked cloud metadata IP address")
        ip_str = str(ip_obj)
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)

    return cleaned, tuple(validated_ips)


def validate_stream_target_url(url: str) -> str:
    """Validate target URL scheme/host and reject cloud metadata IPs via DNS resolution."""
    cleaned, _ = resolve_and_validate_stream_target_url(url)
    return cleaned


def _build_pinned_stream_transport(
    expected_host: str,
    pinned_ips: tuple[str, ...],
    *,
    limits: httpx.Limits,
) -> httpx.AsyncHTTPTransport:
    """Pin TCP dialing to DNS-validated IPs so connections cannot rebind to metadata addresses."""
    transport = httpx.AsyncHTTPTransport(limits=limits)
    pool = getattr(transport, "_pool", None)
    if pool is not None and getattr(pool, "_network_backend", None) is not None:
        pool._network_backend = _PinnedNetworkBackend(pool._network_backend, expected_host, pinned_ips)
    return transport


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


class AsyncStreamEngine:
    """Native httpx-based async streaming load engine for LLM SSE & MCP workloads."""

    name: str = "async_stream"

    def __init__(self) -> None:
        self._running: dict[str, dict[str, Any]] = {}

    def owns(self, execution_id: str) -> bool:
        return execution_id in self._running

    def cleanup_failed(self, execution_id: str) -> bool:
        return bool(self._running.get(execution_id, {}).get("cleanup_failed"))

    async def stop(self, execution_id: str) -> bool:
        entry = self._running.get(execution_id)
        if entry is None:
            return False
        entry["cancel_requested"] = True
        stop_event: asyncio.Event | None = entry.get("stop_event")
        if stop_event is not None:
            stop_event.set()
        tasks: list[asyncio.Task] = list(entry.get("tasks") or [])
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        client: httpx.AsyncClient | None = entry.get("client")
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass
        self._running.pop(execution_id, None)
        return True

    # Alias for ExecutionLifecycle compatibility
    cancel = stop

    async def execute(
        self,
        plan_path: str,
        execution_id: str,
        progress_callback: Optional[Callable[[Optional[int]], None]] = None,
        *,
        runtime_headers: Optional[dict[str, str]] = None,
        runtime_target_url: Optional[str] = None,
        **_kwargs: Any,
    ) -> TestExecutionInfo:
        validate_id(execution_id)
        if execution_id in self._running:
            raise ValueError("Execution ID is already running")

        workload_path = Path(plan_path).resolve()
        if not workload_path.is_file():
            raise FileNotFoundError(f"Workload specification not found: {plan_path}")
        spec = json.loads(workload_path.read_text(encoding="utf-8"))
        if not isinstance(spec, dict):
            raise ValueError("Workload specification must be a JSON object")

        workload_kind = str(spec.get("workload_kind") or "llm_sse").strip().lower()
        if workload_kind not in ("llm_sse", "mcp"):
            raise ValueError(f"Unsupported workload_kind: {workload_kind}")

        raw_target_url = str(runtime_target_url or spec.get("target_url") or "")
        target_url, pinned_ips = await asyncio.to_thread(resolve_and_validate_stream_target_url, raw_target_url)
        httpx_url = httpx.URL(target_url)
        if httpx_url.scheme.lower() == "http" and (bool(runtime_headers) or bool(httpx_url.query)):
            if not (pinned_ips and all(ipaddress.ip_address(ip).is_loopback for ip in pinned_ips)):
                raise ValueError(
                    "Refusing to transmit credentials, custom headers, or URL query parameters "
                    "over plain HTTP to a non-loopback address; use HTTPS"
                )
        target_host = (httpx_url.raw_host or b"").decode("ascii", errors="ignore").strip().lower().rstrip(".")
        sanitized_url = sanitize_target_url(target_url)

        concurrency = max(1, min(int(spec.get("concurrency") or 1), MAX_WORKLOAD_CONCURRENCY))
        duration_seconds = float(spec.get("duration_seconds") or 0)
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be a positive finite number")
        ramp_up_seconds = max(0.0, float(spec.get("ramp_up_seconds") or 0.0))
        iterations = spec.get("iterations")
        if iterations is not None:
            iterations = max(1, int(iterations))

        report_dir = Path(settings.REPORTS_DIR) / execution_id
        report_dir.mkdir(parents=True, exist_ok=True)
        jtl_path = report_dir / "result.jtl"
        stream_path = report_dir / STREAM_METRICS_FILE
        log_path = report_dir / "async_stream.log"

        info = TestExecutionInfo(
            id=execution_id,
            test_plan_id="",
            status=TestExecutionStatus.RUNNING,
            start_time=datetime.now(),
            jmx_path=str(workload_path),
            report_dir=str(report_dir),
            log_path=str(log_path),
        )

        stop_event = asyncio.Event()
        request_timeout = max(1.0, float(spec.get("request_timeout_seconds") or 60.0))
        max_connections = int(spec.get("max_connections") or max(concurrency * 2, 20))
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
        )
        transport = _build_pinned_stream_transport(target_host, pinned_ips, limits=limits)
        client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            timeout=httpx.Timeout(request_timeout, connect=min(10.0, request_timeout)),
        )

        entry: dict[str, Any] = {
            "client": client,
            "stop_event": stop_event,
            "tasks": [],
            "cancel_requested": False,
            "cleanup_failed": False,
            "active_vus": 0,
        }
        self._running[execution_id] = entry
        start_mono = time.monotonic()
        deadline = start_mono + duration_seconds

        jtl_file = None
        stream_file = None
        log_file = None
        progress_task: Optional[asyncio.Task] = None
        writer_task: Optional[asyncio.Task] = None
        sample_queue: asyncio.Queue[Optional[tuple[Optional[dict[str, Any]], dict[str, Any]]]] = asyncio.Queue(maxsize=2048)
        sample_counter = {"count": 0}
        writer_error: list[BaseException] = []

        def _append_log(msg: str) -> None:
            if log_file is None:
                return
            try:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                log_file.write(f"[{ts}] {msg}\n")
                log_file.flush()
            except OSError:
                pass

        try:
            log_file = log_path.open("w", encoding="utf-8")
            _append_log(
                f"START execution_id={execution_id} kind={workload_kind} "
                f"concurrency={concurrency} duration={duration_seconds}s target={sanitized_url}"
            )
            jtl_file = jtl_path.open("w", encoding="utf-8", newline="")
            stream_file = stream_path.open("w", encoding="utf-8")
            jtl_writer = csv.DictWriter(jtl_file, fieldnames=JTL_FIELDNAMES)
            jtl_writer.writeheader()
            jtl_file.flush()

            def _flush_batch(batch: list[tuple[Optional[dict[str, Any]], dict[str, Any]]]) -> None:
                for jtl_row, stream_rec in batch:
                    if jtl_row is not None:
                        jtl_writer.writerow(jtl_row)
                    stream_file.write(json.dumps(stream_rec, ensure_ascii=False) + "\n")
                jtl_file.flush()
                stream_file.flush()

            async def _writer_loop() -> None:
                while True:
                    item = await sample_queue.get()
                    if item is None:
                        sample_queue.task_done()
                        return
                    batch = [item]
                    eof = False
                    while len(batch) < 64:
                        try:
                            nxt = sample_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if nxt is None:
                            sample_queue.task_done()
                            eof = True
                            break
                        batch.append(nxt)
                    try:
                        await asyncio.to_thread(_flush_batch, batch)
                    except BaseException as exc:
                        if not isinstance(exc, asyncio.CancelledError):
                            writer_error.append(exc)
                            stop_event.set()
                        raise
                    finally:
                        for _ in batch:
                            sample_queue.task_done()
                    if eof:
                        return

            writer_task = asyncio.create_task(_writer_loop())

            async def _record_sample(jtl_row: Optional[dict[str, Any]], stream_rec: dict[str, Any]) -> None:
                while True:
                    if writer_error:
                        raise writer_error[0]
                    if writer_task is not None and writer_task.done():
                        exc = writer_task.exception() if not writer_task.cancelled() else None
                        raise (exc or RuntimeError("Sample writer exited unexpectedly"))
                    try:
                        sample_queue.put_nowait((jtl_row, stream_rec))
                        sample_counter["count"] += 1
                        return
                    except asyncio.QueueFull:
                        if stop_event.is_set():
                            return
                        await asyncio.sleep(0.005)

            async def _progress_loop() -> None:
                if progress_callback is None:
                    return
                while not stop_event.is_set():
                    elapsed = time.monotonic() - start_mono
                    pct = min(99, int((elapsed / duration_seconds) * 100))
                    try:
                        progress_callback(pct)
                    except Exception:
                        logger.debug("Progress callback failed for %s", execution_id, exc_info=True)
                    if elapsed >= duration_seconds:
                        break
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=PROGRESS_TICK_SECONDS)
                    except asyncio.TimeoutError:
                        continue

            progress_task = asyncio.create_task(_progress_loop())

            vu_tasks: list[asyncio.Task] = []
            for vu_idx in range(concurrency):
                delay = (ramp_up_seconds * vu_idx / concurrency) if (ramp_up_seconds > 0 and concurrency > 1) else 0.0
                if workload_kind == "llm_sse":
                    coro = self._run_llm_vu(
                        vu_idx=vu_idx,
                        start_delay=delay,
                        deadline=deadline,
                        iterations=iterations,
                        spec=spec,
                        target_url=target_url,
                        sanitized_url=sanitized_url,
                        runtime_headers=runtime_headers or {},
                        client=client,
                        entry=entry,
                        stop_event=stop_event,
                        record_sample=_record_sample,
                    )
                elif workload_kind == "mcp":
                    coro = self._run_mcp_vu(
                        vu_idx=vu_idx,
                        start_delay=delay,
                        deadline=deadline,
                        iterations=iterations,
                        spec=spec,
                        target_url=target_url,
                        sanitized_url=sanitized_url,
                        runtime_headers=runtime_headers or {},
                        client=client,
                        entry=entry,
                        stop_event=stop_event,
                        record_sample=_record_sample,
                    )
                else:
                    raise ValueError(f"Unsupported workload_kind: {workload_kind}")
                vu_tasks.append(asyncio.create_task(coro))
            entry["tasks"] = vu_tasks

            remaining_total = max(0.5, (deadline - time.monotonic()) + DEADLINE_GRACE_SECONDS)
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*vu_tasks, return_exceptions=True),
                    timeout=remaining_total,
                )
            except asyncio.TimeoutError:
                stop_event.set()
                for task in vu_tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*vu_tasks, return_exceptions=True)

            unexpected_errors = [
                res for res in results if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError)
            ]
            if entry["cancel_requested"]:
                info.status = TestExecutionStatus.CANCELLED
            elif writer_error:
                info.status = TestExecutionStatus.FAILED
                info.error_message = f"Sample writer error: {writer_error[0]}"
            elif unexpected_errors:
                info.status = TestExecutionStatus.FAILED
                info.error_message = f"Virtual user worker error: {unexpected_errors[0]}"
            else:
                info.status = TestExecutionStatus.COMPLETED
                if progress_callback is not None:
                    try:
                        progress_callback(100)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            entry["cancel_requested"] = True
            stop_event.set()
            for task in entry["tasks"]:
                if not task.done():
                    task.cancel()
            if entry["tasks"]:
                await asyncio.gather(*entry["tasks"], return_exceptions=True)
            info.status = TestExecutionStatus.CANCELLED
            raise
        except Exception as exc:
            info.status = TestExecutionStatus.FAILED
            info.error_message = str(exc)
        finally:
            stop_event.set()
            if progress_task is not None:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
            for task in entry["tasks"]:
                if not task.done():
                    task.cancel()
            if entry["tasks"]:
                await asyncio.gather(*entry["tasks"], return_exceptions=True)
            if writer_task is not None:
                if not writer_task.done():
                    try:
                        sample_queue.put_nowait(None)
                    except asyncio.QueueFull:
                        put_task = asyncio.create_task(sample_queue.put(None))
                        _, pending_set = await asyncio.wait(
                            {put_task, writer_task}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if put_task in pending_set:
                            put_task.cancel()
                            await asyncio.gather(put_task, return_exceptions=True)
                writer_results = await asyncio.gather(writer_task, return_exceptions=True)
                if writer_results and isinstance(writer_results[0], BaseException) and not isinstance(writer_results[0], asyncio.CancelledError):
                    if not writer_error:
                        writer_error.append(writer_results[0])
            if writer_error and info.status == TestExecutionStatus.COMPLETED:
                info.status = TestExecutionStatus.FAILED
                info.error_message = f"Sample writer error: {writer_error[0]}"
            if not client.is_closed:
                await client.aclose()
            if jtl_file is not None:
                jtl_file.close()
            if stream_file is not None:
                stream_file.close()
            _append_log(
                f"END execution_id={execution_id} status={info.status.value} "
                f"samples={sample_counter['count']} error={info.error_message or 'none'}"
            )
            if log_file is not None:
                log_file.close()
            info.end_time = datetime.now()
            self._running.pop(execution_id, None)

        return info

    async def _run_llm_vu(
        self,
        *,
        vu_idx: int,
        start_delay: float,
        deadline: float,
        iterations: Optional[int],
        spec: dict[str, Any],
        target_url: str,
        sanitized_url: str,
        runtime_headers: dict[str, str],
        client: httpx.AsyncClient,
        entry: dict[str, Any],
        stop_event: asyncio.Event,
        record_sample: Callable[[Optional[dict[str, Any]], dict[str, Any]], Any],
    ) -> None:
        if start_delay > 0:
            wait_budget = min(start_delay, max(0.0, deadline - time.monotonic()))
            if wait_budget <= 0:
                return
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_budget)
                return
            except asyncio.TimeoutError:
                pass
            if time.monotonic() >= deadline:
                return

        protocol = str(spec.get("protocol") or "openai_sse").strip().lower()
        model = str(spec.get("model") or "default-model")
        prompts = [str(p) for p in (spec.get("prompts") or ["Say hello."]) if str(p).strip()]
        if not prompts:
            prompts = ["Say hello."]
        max_tokens = int(spec.get("max_tokens") or 128)
        include_usage = bool(spec.get("include_usage", True))
        ft_timeout = max(0.2, float(spec.get("first_token_timeout_seconds") or 15.0))
        req_timeout = max(ft_timeout, float(spec.get("request_timeout_seconds") or 60.0))
        extra_body = spec.get("extra_body") if isinstance(spec.get("extra_body"), dict) else {}
        label = str(spec.get("label") or model)
        thread_name = f"async-vu-{vu_idx + 1}"

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "Accept-Encoding": "identity"}
        if protocol == "anthropic_sse":
            headers["anthropic-version"] = "2023-06-01"
        headers.update({k: v for k, v in runtime_headers.items() if str(k).strip().lower() != "host"})

        entry["active_vus"] += 1
        completed_iters = 0
        try:
            while not stop_event.is_set() and time.monotonic() < deadline:
                if iterations is not None and completed_iters >= iterations:
                    break
                prompt = prompts[(vu_idx + completed_iters) % len(prompts)]
                body: dict[str, Any] = {
                    "model": model,
                    "max_tokens": max_tokens,
                    "stream": True,
                    "messages": [{"role": "user", "content": prompt}],
                    **extra_body,
                }
                if protocol != "anthropic_sse" and include_usage and "stream_options" not in body:
                    body["stream_options"] = {"include_usage": True}

                body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
                start_ts_ms = int(time.time() * 1000)
                req_start = time.monotonic()
                req_deadline = min(req_start + req_timeout, deadline)
                ft_deadline = min(req_start + ft_timeout, req_deadline)
                stream_end_mono: Optional[float] = None
                state: dict[str, Any] = {
                    "ttft_ms": None,
                    "last_token_mono": None,
                    "chunk_tokens": 0,
                    "usage_tokens": None,
                    "stream_completed": False,
                    "has_finish_reason": False,
                    "finish_reason": None,
                    "interrupted": False,
                    "protocol_error_code": None,
                }
                status_code = 0
                response_msg = ""
                failure_msg = ""
                recv_bytes = 0
                success = False

                def _dispatch_event(ev_name: str, data_lines: list[str]) -> bool:
                    if not data_lines:
                        return False
                    data_str = "\n".join(data_lines).strip()
                    if not data_str:
                        return False
                    now_m = time.monotonic()
                    if protocol == "anthropic_sse":
                        return _parse_anthropic_sse_chunk(
                            ev_name,
                            data_str,
                            now_mono=now_m,
                            req_start_mono=req_start,
                            state=state,
                        )
                    return _parse_openai_sse_chunk(
                        data_str,
                        now_mono=now_m,
                        req_start_mono=req_start,
                        state=state,
                    )

                stream_ctx = None
                resp = None
                try:
                    setup_budget = min(ft_deadline, deadline) - time.monotonic()
                    if setup_budget <= 0:
                        raise asyncio.TimeoutError()
                    stream_ctx = client.stream("POST", target_url, content=body_bytes, headers=headers)
                    resp = await asyncio.wait_for(stream_ctx.__aenter__(), timeout=setup_budget)
                    status_code = resp.status_code
                    response_msg = _safe_http_reason(status_code)
                    if 300 <= status_code < 400:
                        state["protocol_error_code"] = "redirect_blocked"
                        failure_msg = f"redirect_blocked (HTTP {status_code})"
                    elif not (200 <= status_code < 300):
                        state["protocol_error_code"] = f"http_{status_code}"
                        failure_msg = f"HTTP {status_code}"
                    else:
                        current_event = ""
                        event_data_lines: list[str] = []
                        event_bytes = 0

                        def _next_timeout() -> float:
                            now_t = time.monotonic()
                            if state["ttft_ms"] is None:
                                return min(ft_deadline, req_deadline) - now_t
                            return req_deadline - now_t

                        async for line in _iter_bounded_sse_lines(
                            resp, get_timeout=_next_timeout, stop_event=stop_event
                        ):
                            recv_bytes += len(line.encode("utf-8")) + 1
                            stripped = line.strip()
                            if not stripped:
                                done = _dispatch_event(current_event, event_data_lines)
                                current_event = ""
                                event_data_lines = []
                                event_bytes = 0
                                if done:
                                    break
                                continue
                            if stripped.startswith(":"):
                                continue
                            if stripped.startswith("event:"):
                                current_event = stripped[6:].strip()
                                continue
                            if stripped.startswith("data:"):
                                data_part = stripped[5:].lstrip()
                                event_bytes += len(data_part.encode("utf-8")) + 1
                                if event_bytes > MAX_SSE_EVENT_BYTES:
                                    raise _SSEFrameTooLarge()
                                event_data_lines.append(data_part)
                                if data_part == "[DONE]" and protocol != "anthropic_sse":
                                    done = _dispatch_event(current_event, event_data_lines)
                                    current_event = ""
                                    event_data_lines = []
                                    event_bytes = 0
                                    if done:
                                        break

                        stream_end_mono = time.monotonic()
                        # Per SSE spec, discard any trailing unterminated frame at EOF without dispatching.
                        if stop_event.is_set() and not (state["stream_completed"] or state["has_finish_reason"]):
                            state["interrupted"] = True
                            state["protocol_error_code"] = "cancelled"
                            failure_msg = "cancelled"
                        elif not state["interrupted"]:
                            if state["stream_completed"] or state["has_finish_reason"]:
                                state["stream_completed"] = True
                                success = True
                            else:
                                state["interrupted"] = True
                                state["protocol_error_code"] = "stream_truncated"
                                failure_msg = "stream_truncated"
                except _SSEFrameTooLarge:
                    state["interrupted"] = True
                    state["protocol_error_code"] = "sse_frame_too_large"
                    failure_msg = "sse_frame_too_large"
                except asyncio.TimeoutError:
                    if time.monotonic() >= deadline:
                        # Record deadline cutoff separately in stream_metrics.jsonl for coverage visibility
                        # without inflating provider error_rate or stream_interruption_rate.
                        cutoff_ms = round((time.monotonic() - req_start) * 1000.0, 3)
                        cutoff_row = {
                            "kind": "llm_sse",
                            "label": label,
                            "protocol": protocol,
                            "start_ts_ms": start_ts_ms,
                            "end_ts_ms": start_ts_ms + max(0, int(round(cutoff_ms))),
                            "total_ms": cutoff_ms,
                            "ttft_ms": state["ttft_ms"],
                            "tpot_ms": None,
                            "output_tokens": state["chunk_tokens"],
                            "tokens_per_sec": 0.0,
                            "stream_completed": False,
                            "interrupted": False,
                            "deadline_cutoff": True,
                            "finish_reason": None,
                            "protocol_error_code": "benchmark_deadline",
                        }
                        await record_sample(None, cutoff_row)
                        break
                    stream_end_mono = time.monotonic()
                    state["interrupted"] = True
                    if state["ttft_ms"] is None:
                        state["protocol_error_code"] = "ttft_timeout"
                        failure_msg = "ttft_timeout"
                    else:
                        state["protocol_error_code"] = "request_timeout"
                        failure_msg = "request_timeout"
                except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError, httpx.StreamError) as exc:
                    if status_code == 200:
                        state["interrupted"] = True
                        state["protocol_error_code"] = "stream_truncated"
                        failure_msg = f"stream_truncated: {type(exc).__name__}"
                    else:
                        state["interrupted"] = True
                        state["protocol_error_code"] = type(exc).__name__.lower()
                        failure_msg = type(exc).__name__
                except httpx.HTTPError as exc:
                    state["interrupted"] = True
                    state["protocol_error_code"] = type(exc).__name__.lower()
                    failure_msg = type(exc).__name__
                finally:
                    if stream_end_mono is None:
                        stream_end_mono = time.monotonic()
                    if stream_ctx is not None and resp is not None:
                        try:
                            await stream_ctx.__aexit__(None, None, None)
                        except Exception:
                            pass

                total_ms = round((stream_end_mono - req_start) * 1000.0, 3)
                end_ts_ms = start_ts_ms + max(0, int(round(total_ms)))
                token_count_source = "usage" if state["usage_tokens"] is not None else "chunk_estimate"
                output_tokens = (
                    state["usage_tokens"] if state["usage_tokens"] is not None else state["chunk_tokens"]
                )
                ttft_ms = state["ttft_ms"]
                tpot_ms: Optional[float] = None
                if not state["interrupted"] and output_tokens >= 2 and ttft_ms is not None:
                    last_tok_ms = (
                        round((state["last_token_mono"] - req_start) * 1000.0, 3)
                        if state["last_token_mono"] is not None
                        else total_ms
                    )
                    if last_tok_ms >= ttft_ms:
                        tpot_ms = round((last_tok_ms - ttft_ms) / (output_tokens - 1), 3)
                per_stream_tps = (
                    round(output_tokens / (total_ms / 1000.0), 3)
                    if output_tokens > 0 and total_ms > 0
                    else 0.0
                )

                active_now = max(1, entry["active_vus"])
                jtl_row = {
                    "timeStamp": start_ts_ms,
                    "elapsed": max(0, int(round(total_ms))),
                    "label": label,
                    "responseCode": str(status_code) if status_code else "0",
                    "responseMessage": response_msg or ("OK" if success else failure_msg),
                    "threadName": thread_name,
                    "dataType": "text",
                    "success": "true" if success else "false",
                    "failureMessage": "" if success else failure_msg,
                    "bytes": recv_bytes,
                    "sentBytes": len(body_bytes),
                    "grpThreads": active_now,
                    "allThreads": active_now,
                    "URL": sanitized_url,
                    "Latency": max(0, int(round(ttft_ms))) if ttft_ms is not None else 0,
                    "IdleTime": 0,
                    "Connect": 0,
                }
                stream_rec = {
                    "kind": "llm_sse",
                    "label": label,
                    "protocol": protocol,
                    "start_ts_ms": start_ts_ms,
                    "end_ts_ms": end_ts_ms,
                    "total_ms": total_ms,
                    "ttft_ms": ttft_ms,
                    "tpot_ms": tpot_ms,
                    "output_tokens": output_tokens,
                    "token_count_source": token_count_source,
                    "tokens_per_sec": per_stream_tps,
                    "stream_completed": bool(state["stream_completed"]),
                    "interrupted": bool(state["interrupted"]),
                    "finish_reason": state["finish_reason"],
                    "protocol_error_code": state["protocol_error_code"],
                }
                await record_sample(jtl_row, stream_rec)
                completed_iters += 1
        finally:
            entry["active_vus"] = max(0, entry["active_vus"] - 1)

    async def _run_mcp_vu(
        self,
        *,
        vu_idx: int,
        start_delay: float,
        deadline: float,
        iterations: Optional[int],
        spec: dict[str, Any],
        target_url: str,
        sanitized_url: str,
        runtime_headers: dict[str, str],
        client: httpx.AsyncClient,
        entry: dict[str, Any],
        stop_event: asyncio.Event,
        record_sample: Callable[[Optional[dict[str, Any]], dict[str, Any]], Any],
    ) -> None:
        from app.services.mcp_benchmark import (
            _jsonrpc_ids_match,
            _read_bounded_body,
            _read_bounded_mcp_sse,
            _validate_jsonrpc_envelope,
        )

        if start_delay > 0:
            wait_budget = min(start_delay, max(0.0, deadline - time.monotonic()))
            if wait_budget <= 0:
                return
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_budget)
                return
            except asyncio.TimeoutError:
                pass
            if time.monotonic() >= deadline:
                return

        raw_tool_calls = spec.get("tool_calls") or []
        weighted_calls: list[dict[str, Any]] = []
        for item in raw_tool_calls:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            try:
                weight = max(1, min(20, int(item.get("weight") or 1)))
            except (TypeError, ValueError):
                weight = 1
            for _ in range(weight):
                weighted_calls.append({"name": name, "arguments": args})
        if not weighted_calls:
            raise ValueError("MCP workload requires at least one valid tool_calls entry")

        session_mode = str(spec.get("session_mode") or "reuse_session").strip().lower()
        if session_mode not in ("reuse_session", "new_session_per_request"):
            session_mode = "reuse_session"
        protocol_version = str(spec.get("protocol_version") or "2025-03-26").strip() or "2025-03-26"
        req_timeout = max(1.0, float(spec.get("request_timeout_seconds") or 30.0))
        max_resp_bytes = 2 * 1024 * 1024
        thread_name = f"async-mcp-vu-{vu_idx + 1}"

        base_headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
        }
        base_headers.update(
            {k: v for k, v in runtime_headers.items() if str(k).strip().lower() != "host"}
        )

        rpc_id_seq = vu_idx * 100000 + 1

        class _HandshakeTimeoutError(asyncio.TimeoutError):
            def __init__(self, occurred_at: float):
                super().__init__()
                self.occurred_at = occurred_at

        async def _terminate_session(
            session_id: Optional[str],
            *,
            negotiated_version: Optional[str] = None,
        ) -> None:
            """Best-effort bounded MCP session termination (DELETE); closes response without buffering body."""
            if not session_id:
                return
            del_hdrs = {k: v for k, v in base_headers.items() if k.lower() != "mcp-protocol-version"}
            del_hdrs["Mcp-Session-Id"] = session_id
            if negotiated_version:
                del_hdrs["MCP-Protocol-Version"] = negotiated_version

            async def _do_delete() -> None:
                async with client.stream("DELETE", target_url, headers=del_hdrs):
                    pass

            try:
                await asyncio.wait_for(_do_delete(), timeout=min(2.0, req_timeout))
            except Exception:
                pass

        async def _send_mcp_rpc(
            payload: dict[str, Any],
            *,
            session_id: Optional[str],
            mcp_protocol_version: Optional[str] = None,
            expect_response: bool = True,
        ) -> tuple[int, dict[str, Any] | None, Optional[str], int, Optional[str]]:
            """Return (status_code, parsed_jsonrpc, new_session_id, recv_bytes, error_code)."""
            hdrs = {k: v for k, v in base_headers.items() if k.lower() != "mcp-protocol-version"}
            if session_id:
                hdrs["Mcp-Session-Id"] = session_id
            if mcp_protocol_version:
                hdrs["MCP-Protocol-Version"] = mcp_protocol_version
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            expected_id = payload.get("id")
            budget = min(req_timeout, deadline - time.monotonic())
            if budget <= 0:
                raise asyncio.TimeoutError()
            stream_ctx = client.stream("POST", target_url, content=body_bytes, headers=hdrs)
            resp = await asyncio.wait_for(stream_ctx.__aenter__(), timeout=budget)
            try:
                status = resp.status_code
                new_sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                if 300 <= status < 400:
                    return status, None, new_sid, 0, "redirect_blocked"
                if not (200 <= status < 300):
                    return status, None, new_sid, 0, f"http_{status}"
                if not expect_response:
                    return status, None, new_sid, 0, None
                rem = min(req_timeout, deadline - time.monotonic())
                if rem <= 0:
                    raise asyncio.TimeoutError()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in ctype:
                    try:
                        parsed, recv_len = await asyncio.wait_for(
                            _read_bounded_mcp_sse(resp, max_bytes=max_resp_bytes, expected_id=expected_id),
                            timeout=rem,
                        )
                    except ValueError as exc:
                        msg = str(exc)
                        if "exceeded maximum allowed size" in msg:
                            return status, None, new_sid, 0, "response_too_large"
                        if "malformed compression" in msg:
                            return status, None, new_sid, 0, "malformed_compression"
                        return status, None, new_sid, 0, "stream_truncated"
                    return status, parsed, new_sid, recv_len, None

                try:
                    raw_bytes = await asyncio.wait_for(
                        _read_bounded_body(resp, max_bytes=max_resp_bytes),
                        timeout=rem,
                    )
                except ValueError as exc:
                    msg = str(exc)
                    if "exceeded maximum allowed size" in msg:
                        return status, None, new_sid, 0, "response_too_large"
                    if "malformed compression" in msg:
                        return status, None, new_sid, 0, "malformed_compression"
                    return status, None, new_sid, 0, "invalid_response"
                recv_len = len(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    return status, None, new_sid, recv_len, "invalid_json"
                if not isinstance(parsed, dict):
                    return status, None, new_sid, recv_len, "invalid_json"
                if expected_id is not None:
                    if parsed.get("jsonrpc") != "2.0":
                        return status, parsed, new_sid, recv_len, "invalid_jsonrpc_envelope"
                    if "id" not in parsed or not _jsonrpc_ids_match(parsed.get("id"), expected_id):
                        return status, parsed, new_sid, recv_len, "jsonrpc_id_mismatch"
                return status, parsed, new_sid, recv_len, None
            finally:
                try:
                    await stream_ctx.__aexit__(None, None, None)
                except Exception:
                    pass

        async def _establish_session() -> tuple[Optional[str], Optional[str], Optional[str], int]:
            """Run initialize + notifications/initialized.

            Owns the assigned session ID until the full handshake succeeds and terminates it on any
            validation error, HTTP failure, transport exception, timeout, or cancellation.
            Return ``(session_id, negotiated_protocol_version, error_code, status_code)``.
            """
            nonlocal rpc_id_seq
            init_id = rpc_id_seq
            rpc_id_seq += 1
            init_payload = {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "jmeter-ai-agent", "version": "1.0.0"},
                },
            }
            owned_sid: Optional[str] = None
            negotiated_ver: Optional[str] = None
            handshake_ok = False
            try:
                status, parsed, sid, _, err = await _send_mcp_rpc(init_payload, session_id=None, expect_response=True)
                owned_sid = sid
                if err is not None:
                    return None, None, err, status
                ok_init, init_err = _validate_jsonrpc_envelope(parsed, expected_id=init_id, method="initialize")
                if not ok_init:
                    return None, None, init_err, status
                init_res = parsed.get("result") if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict) else {}
                raw_ver = init_res.get("protocolVersion")
                negotiated_ver = str(raw_ver).strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
                notif_payload = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
                try:
                    n_status, _, _, _, n_err = await _send_mcp_rpc(
                        notif_payload,
                        session_id=owned_sid,
                        mcp_protocol_version=negotiated_ver,
                        expect_response=False,
                    )
                except asyncio.TimeoutError as exc:
                    raise _HandshakeTimeoutError(time.monotonic()) from exc
                if n_err is not None:
                    return None, None, n_err, n_status
                handshake_ok = True
                return owned_sid, negotiated_ver, None, status
            finally:
                if not handshake_ok and owned_sid:
                    try:
                        await _terminate_session(owned_sid, negotiated_version=negotiated_ver)
                    except BaseException:
                        pass

        entry["active_vus"] += 1
        completed_iters = 0
        active_session_id: Optional[str] = None
        active_protocol_version: Optional[str] = None
        session_ready = False
        try:
            while not stop_event.is_set() and time.monotonic() < deadline:
                if iterations is not None and completed_iters >= iterations:
                    break
                tc = weighted_calls[(vu_idx + completed_iters) % len(weighted_calls)]
                tool_name = tc["name"]
                tool_args = tc["arguments"]
                label = f"mcp:{tool_name}"

                # Retire any unready/stale session before starting this iteration's latency clock.
                if (session_mode == "new_session_per_request" or not session_ready) and active_session_id:
                    await _terminate_session(active_session_id, negotiated_version=active_protocol_version)
                    active_session_id = None
                    active_protocol_version = None
                    session_ready = False

                start_ts_ms = int(time.time() * 1000)
                req_start = time.monotonic()
                req_end: Optional[float] = None
                sessions_to_cleanup: list[tuple[str, Optional[str]]] = []

                status_code = 0
                recv_bytes = 0
                sent_bytes = 0
                success = False
                interrupted = False
                protocol_error_code: Optional[str] = None
                failure_msg = ""

                try:
                    init_failed_as_lifecycle = False
                    if session_mode == "new_session_per_request" or not session_ready:
                        init_start_ts_ms = int(time.time() * 1000)
                        init_start_mono = time.monotonic()
                        init_status = 0
                        init_err: Optional[str] = None
                        init_deadline_cutoff = False
                        try:
                            active_session_id, active_protocol_version, init_err, init_status = await _establish_session()
                            init_end_mono = time.monotonic()
                        except asyncio.TimeoutError as init_exc:
                            init_end_mono = getattr(init_exc, "occurred_at", time.monotonic())
                            if init_end_mono >= deadline:
                                init_deadline_cutoff = True
                            else:
                                init_err = "request_timeout"
                        except ValueError as init_exc:
                            init_end_mono = time.monotonic()
                            msg = str(init_exc)
                            if "exceeded maximum allowed size" in msg:
                                init_err = "response_too_large"
                            elif "malformed compression" in msg:
                                init_err = "malformed_compression"
                            else:
                                init_err = "invalid_response"
                        except httpx.HTTPError as init_exc:
                            init_end_mono = time.monotonic()
                            init_err = type(init_exc).__name__.lower()

                        if init_deadline_cutoff:
                            cutoff_ms = round((init_end_mono - init_start_mono) * 1000.0, 3)
                            cutoff_label = "mcp-lifecycle:initialize" if session_mode == "new_session_per_request" else label
                            await record_sample(
                                None,
                                {
                                    "kind": "mcp",
                                    "label": cutoff_label,
                                    "protocol": "mcp_streamable_http",
                                    "start_ts_ms": init_start_ts_ms,
                                    "end_ts_ms": init_start_ts_ms + max(0, int(round(cutoff_ms))),
                                    "total_ms": cutoff_ms,
                                    "ttft_ms": None,
                                    "tpot_ms": None,
                                    "output_tokens": 0,
                                    "tokens_per_sec": 0.0,
                                    "stream_completed": False,
                                    "interrupted": False,
                                    "deadline_cutoff": True,
                                    "finish_reason": None,
                                    "protocol_error_code": "benchmark_deadline",
                                },
                            )
                            break

                        if session_mode == "new_session_per_request":
                            init_ms = round((init_end_mono - init_start_mono) * 1000.0, 3)
                            init_ok = init_err is None
                            init_label = "mcp-lifecycle:initialize"
                            init_active = max(1, entry["active_vus"])
                            await record_sample(
                                {
                                    "timeStamp": init_start_ts_ms,
                                    "elapsed": max(0, int(round(init_ms))),
                                    "label": init_label,
                                    "responseCode": str(init_status) if init_status else "0",
                                    "responseMessage": _safe_http_reason(init_status) if init_status else ("OK" if init_ok else str(init_err)),
                                    "threadName": thread_name,
                                    "dataType": "text",
                                    "success": "true" if init_ok else "false",
                                    "failureMessage": "" if init_ok else f"mcp_init_failed:{init_err}",
                                    "bytes": 0,
                                    "sentBytes": 0,
                                    "grpThreads": init_active,
                                    "allThreads": init_active,
                                    "URL": sanitized_url,
                                    "Latency": max(0, int(round(init_ms))),
                                    "IdleTime": 0,
                                    "Connect": 0,
                                },
                                {
                                    "kind": "mcp",
                                    "label": init_label,
                                    "protocol": "mcp_streamable_http",
                                    "start_ts_ms": init_start_ts_ms,
                                    "end_ts_ms": init_start_ts_ms + max(0, int(round(init_ms))),
                                    "total_ms": init_ms,
                                    "ttft_ms": None,
                                    "tpot_ms": None,
                                    "output_tokens": 0,
                                    "tokens_per_sec": 0.0,
                                    "stream_completed": init_ok,
                                    "interrupted": not init_ok,
                                    "finish_reason": None,
                                    "protocol_error_code": init_err,
                                },
                            )
                            # Reset clock so tools/call latency excludes handshake overhead
                            start_ts_ms = int(time.time() * 1000)
                            req_start = time.monotonic()
                            if init_err is not None:
                                init_failed_as_lifecycle = True
                                session_ready = False
                        if init_err is not None and not init_failed_as_lifecycle:
                            req_end = init_end_mono
                            status_code = init_status
                            protocol_error_code = init_err
                            failure_msg = f"mcp_init_failed:{init_err}"
                            session_ready = False
                        elif init_err is None:
                            session_ready = True

                    if init_failed_as_lifecycle:
                        completed_iters += 1
                        continue

                    if protocol_error_code is None:
                        call_id = rpc_id_seq
                        rpc_id_seq += 1
                        call_payload = {
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {"name": tool_name, "arguments": tool_args},
                        }
                        sent_bytes = len(json.dumps(call_payload, ensure_ascii=False).encode("utf-8"))
                        status_code, parsed, new_sid, recv_bytes, rpc_err_code = await _send_mcp_rpc(
                            call_payload,
                            session_id=active_session_id,
                            mcp_protocol_version=active_protocol_version,
                            expect_response=True,
                        )
                        req_end = time.monotonic()
                        if new_sid and session_mode == "reuse_session":
                            if active_session_id and active_session_id != new_sid:
                                sessions_to_cleanup.append((active_session_id, active_protocol_version))
                            active_session_id = new_sid
                        if rpc_err_code is not None:
                            protocol_error_code = rpc_err_code
                            failure_msg = rpc_err_code
                            if rpc_err_code == "stream_truncated":
                                interrupted = True
                            if status_code in (400, 404):
                                if active_session_id:
                                    sessions_to_cleanup.append((active_session_id, active_protocol_version))
                                session_ready = False
                                active_session_id = None
                                active_protocol_version = None
                        else:
                            ok_call, call_err = _validate_jsonrpc_envelope(
                                parsed, expected_id=call_id, method="tools/call"
                            )
                            if ok_call:
                                success = True
                            else:
                                protocol_error_code = call_err or "invalid_jsonrpc_envelope"
                                failure_msg = protocol_error_code
                except asyncio.TimeoutError as exc:
                    req_end = getattr(exc, "occurred_at", time.monotonic())
                    if req_end >= deadline:
                        cutoff_ms = round((req_end - req_start) * 1000.0, 3)
                        cutoff_row = {
                            "kind": "mcp",
                            "label": label,
                            "protocol": "mcp_streamable_http",
                            "start_ts_ms": start_ts_ms,
                            "end_ts_ms": start_ts_ms + max(0, int(round(cutoff_ms))),
                            "total_ms": cutoff_ms,
                            "ttft_ms": None,
                            "tpot_ms": None,
                            "output_tokens": 0,
                            "tokens_per_sec": 0.0,
                            "stream_completed": False,
                            "interrupted": False,
                            "deadline_cutoff": True,
                            "finish_reason": None,
                            "protocol_error_code": "benchmark_deadline",
                        }
                        await record_sample(None, cutoff_row)
                        break
                    interrupted = True
                    protocol_error_code = "request_timeout"
                    failure_msg = "request_timeout"
                except ValueError as exc:
                    req_end = time.monotonic()
                    if "exceeded maximum allowed size" in str(exc):
                        protocol_error_code = "response_too_large"
                        failure_msg = "response_too_large"
                    elif "malformed compression" in str(exc):
                        protocol_error_code = "malformed_compression"
                        failure_msg = "malformed_compression"
                    else:
                        protocol_error_code = "invalid_response"
                        failure_msg = "invalid_response"
                except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError, httpx.StreamError) as exc:
                    req_end = time.monotonic()
                    interrupted = True
                    protocol_error_code = "stream_truncated" if status_code == 200 else type(exc).__name__.lower()
                    failure_msg = protocol_error_code
                    session_ready = False
                except httpx.HTTPError as exc:
                    req_end = time.monotonic()
                    interrupted = True
                    protocol_error_code = type(exc).__name__.lower()
                    failure_msg = protocol_error_code
                    session_ready = False
                finally:
                    # Capture end time before any session DELETE cleanup so cleanup latency never pollutes tool metrics.
                    if req_end is None:
                        req_end = time.monotonic()
                    for old_sid, old_ver in sessions_to_cleanup:
                        await _terminate_session(old_sid, negotiated_version=old_ver)
                    if session_mode == "new_session_per_request":
                        if active_session_id:
                            await _terminate_session(active_session_id, negotiated_version=active_protocol_version)
                        active_session_id = None
                        active_protocol_version = None
                        session_ready = False

                total_ms = round((req_end - req_start) * 1000.0, 3)
                end_ts_ms = start_ts_ms + max(0, int(round(total_ms)))
                response_msg = _safe_http_reason(status_code) if status_code else ""
                active_now = max(1, entry["active_vus"])
                jtl_row = {
                    "timeStamp": start_ts_ms,
                    "elapsed": max(0, int(round(total_ms))),
                    "label": label,
                    "responseCode": str(status_code) if status_code else "0",
                    "responseMessage": response_msg or ("OK" if success else failure_msg),
                    "threadName": thread_name,
                    "dataType": "text",
                    "success": "true" if success else "false",
                    "failureMessage": "" if success else failure_msg,
                    "bytes": recv_bytes,
                    "sentBytes": sent_bytes,
                    "grpThreads": active_now,
                    "allThreads": active_now,
                    "URL": sanitized_url,
                    "Latency": max(0, int(round(total_ms))),
                    "IdleTime": 0,
                    "Connect": 0,
                }
                stream_rec = {
                    "kind": "mcp",
                    "label": label,
                    "protocol": "mcp_streamable_http",
                    "start_ts_ms": start_ts_ms,
                    "end_ts_ms": end_ts_ms,
                    "total_ms": total_ms,
                    "ttft_ms": None,
                    "tpot_ms": None,
                    "output_tokens": 0,
                    "tokens_per_sec": 0.0,
                    "stream_completed": bool(success),
                    "interrupted": bool(interrupted),
                    "finish_reason": None,
                    "protocol_error_code": protocol_error_code,
                }
                await record_sample(jtl_row, stream_rec)
                completed_iters += 1
        finally:
            if active_session_id:
                await _terminate_session(active_session_id, negotiated_version=active_protocol_version)
            entry["active_vus"] = max(0, entry["active_vus"] - 1)
