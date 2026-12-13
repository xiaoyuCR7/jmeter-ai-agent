"""Native asyncio streaming load engine (zero-Java) for LLM SSE & MCP workloads."""

from __future__ import annotations

import asyncio
import csv
import ipaddress
import json
import logging
import math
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
from app.services.engines.sse_parser import (
    MAX_SSE_EVENT_BYTES,
    MAX_SSE_LINE_BYTES,
    _ALLOWED_ANTHROPIC_ERROR_TYPES,
    _ALLOWED_FINISH_REASONS,
    _SSEFrameTooLarge,
    _UnsupportedContentEncoding,
    _bound_finish_reason,
    _iter_bounded_sse_lines,
    _parse_anthropic_sse_chunk,
    _parse_openai_sse_chunk,
    _safe_http_reason,
    merge_headers_ci,
    read_bounded_error_summary,
    sanitize_error_snippet,
)
from app.services.engines.stream_writer import (
    AsyncBufferedStreamWriter,
    JTL_FIELDNAMES,
)
from app.services.http_safety import (
    _PinnedNetworkBackend,
    _build_pinned_transport,
    _ip_is_blocked,
    build_benchmark_ssl_verify,
    drain_response_bounded,
    resolve_validated_env_proxy,
    sanitize_url,
)

logger = logging.getLogger(__name__)

MAX_WORKLOAD_CONCURRENCY = 500
PROGRESS_TICK_SECONDS = 1.0
DEADLINE_GRACE_SECONDS = 2.0


def sanitize_target_url(url: str) -> str:
    """Return scheme://host[:port]/path with query, fragment, and userinfo stripped."""
    return sanitize_url(url)


def resolve_and_validate_stream_target_url(
    url: str,
    *,
    allow_proxy_resolution: bool = False,
) -> tuple[str, tuple[str, ...]]:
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

    # Block literal cloud metadata IPs even before DNS/proxy resolution.
    try:
        literal_ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal_ip = None
    if literal_ip is not None and _ip_is_blocked(literal_ip, allow_private=True):
        raise ValueError(f"Target host '{host}' resolved to a blocked cloud metadata IP address")

    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        if allow_proxy_resolution and resolve_validated_env_proxy(cleaned) is not None:
            return cleaned, ()
        raise ValueError(f"Target host '{host}' could not be resolved") from exc
    if not addrinfos:
        if allow_proxy_resolution and resolve_validated_env_proxy(cleaned) is not None:
            return cleaned, ()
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
    target_url: Optional[str] = None,
    allow_proxy: bool = True,
) -> httpx.AsyncHTTPTransport:
    """Pin TCP dialing to DNS-validated IPs, or route via validated env proxy/custom CA when opted in."""
    verify = build_benchmark_ssl_verify()
    proxy = resolve_validated_env_proxy(target_url) if (target_url and allow_proxy) else None
    return _build_pinned_transport(
        expected_host,
        pinned_ips,
        limits=limits,
        fail_closed=False,
        verify=verify,
        proxy=proxy,
    )


def _parse_finite_float(raw: Any, field_name: str, *, default: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a finite number")
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field_name} must be a finite number") from None
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number")
    return value


def _parse_strict_int(raw: Any, field_name: str, *, default: Optional[int] = None, zero_uses_default: bool = False) -> Optional[int]:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"{field_name} must be a finite integer")
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field_name} must be an integer") from None
    if zero_uses_default and value == 0 and default is not None:
        return default
    return value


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

        def _load_workload_spec() -> tuple[Path, Any]:
            resolved = Path(plan_path).resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"Workload specification not found: {plan_path}")
            max_spec_bytes = 5 * 1024 * 1024
            size_bytes = resolved.stat().st_size
            if size_bytes > max_spec_bytes:
                raise ValueError(
                    f"Workload specification exceeds size limit ({size_bytes} > {max_spec_bytes} bytes)"
                )
            return resolved, json.loads(resolved.read_text(encoding="utf-8"))

        workload_path, spec = await asyncio.to_thread(_load_workload_spec)
        if not isinstance(spec, dict):
            raise ValueError("Workload specification must be a JSON object")

        workload_kind = str(spec.get("workload_kind") or "llm_sse").strip().lower()
        if workload_kind not in ("llm_sse", "mcp"):
            raise ValueError(f"Unsupported workload_kind: {workload_kind}")

        raw_target_url = str(runtime_target_url or spec.get("target_url") or "")
        target_url, pinned_ips = await asyncio.to_thread(
            resolve_and_validate_stream_target_url,
            raw_target_url,
            allow_proxy_resolution=True,
        )
        httpx_url = httpx.URL(target_url)
        has_sensitive_http_payload = bool(runtime_headers) or bool(httpx_url.query)
        is_plain_http = httpx_url.scheme.lower() == "http"
        if is_plain_http and has_sensitive_http_payload:
            if not (pinned_ips and all(ipaddress.ip_address(ip).is_loopback for ip in pinned_ips)):
                raise ValueError(
                    "Refusing to transmit credentials, custom headers, or URL query parameters "
                    "over plain HTTP to a non-loopback address; use HTTPS"
                )
        target_host = (httpx_url.raw_host or b"").decode("ascii", errors="ignore").strip().lower()
        sanitized_url = sanitize_target_url(target_url)

        raw_concurrency = _parse_strict_int(
            spec.get("concurrency"), "concurrency", default=1, zero_uses_default=True
        )
        concurrency = max(1, min(raw_concurrency or 1, MAX_WORKLOAD_CONCURRENCY))
        duration_seconds = _parse_finite_float(spec.get("duration_seconds"), "duration_seconds", default=0.0)
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be a positive finite number")
        raw_ramp_up = _parse_finite_float(spec.get("ramp_up_seconds"), "ramp_up_seconds", default=0.0)
        ramp_up_seconds = max(0.0, raw_ramp_up)
        raw_iterations = _parse_strict_int(spec.get("iterations"), "iterations", default=None)
        iterations = max(1, raw_iterations) if raw_iterations is not None else None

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
        raw_request_timeout = _parse_finite_float(
            spec.get("request_timeout_seconds"), "request_timeout_seconds", default=60.0
        )
        request_timeout = max(1.0, raw_request_timeout)
        if spec.get("first_token_timeout_seconds") is not None:
            _parse_finite_float(
                spec.get("first_token_timeout_seconds"), "first_token_timeout_seconds", default=15.0
            )
        if spec.get("max_tokens") is not None:
            _parse_strict_int(spec.get("max_tokens"), "max_tokens", default=128, zero_uses_default=True)
        parsed_max_conn = _parse_strict_int(
            spec.get("max_connections"),
            "max_connections",
            default=max(concurrency * 2, 20),
            zero_uses_default=True,
        )
        max_connections = max(
            1,
            min(parsed_max_conn or max(concurrency * 2, 20), MAX_WORKLOAD_CONCURRENCY * 4),
        )
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
        )
        transport = await asyncio.to_thread(
            _build_pinned_stream_transport,
            target_host,
            pinned_ips,
            limits=limits,
            target_url=target_url,
            allow_proxy=not (is_plain_http and has_sensitive_http_payload),
        )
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

        log_file = None
        progress_task: Optional[asyncio.Task] = None
        stream_writer = AsyncBufferedStreamWriter(jtl_path, stream_path, stop_event)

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
            stream_writer.start()
            _record_sample = stream_writer.record_sample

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
            elif stream_writer.writer_errors:
                info.status = TestExecutionStatus.FAILED
                info.error_message = f"Sample writer error: {stream_writer.writer_errors[0]}"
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
            cleanup_cancel: Optional[asyncio.CancelledError] = None
            try:
                if progress_task is not None:
                    progress_task.cancel()
                    try:
                        await asyncio.gather(progress_task, return_exceptions=True)
                    except asyncio.CancelledError as exc:
                        cleanup_cancel = cleanup_cancel or exc
                for task in entry["tasks"]:
                    if not task.done():
                        task.cancel()
                if entry["tasks"]:
                    try:
                        await asyncio.gather(*entry["tasks"], return_exceptions=True)
                    except asyncio.CancelledError as exc:
                        cleanup_cancel = cleanup_cancel or exc
                try:
                    await stream_writer.close()
                except asyncio.CancelledError as exc:
                    cleanup_cancel = cleanup_cancel or exc
                except Exception:
                    logger.warning("stream_writer.close failed for %s", execution_id, exc_info=True)
                if stream_writer.writer_errors and info.status == TestExecutionStatus.COMPLETED:
                    info.status = TestExecutionStatus.FAILED
                    info.error_message = f"Sample writer error: {stream_writer.writer_errors[0]}"
                if not client.is_closed:
                    try:
                        await client.aclose()
                    except asyncio.CancelledError as exc:
                        cleanup_cancel = cleanup_cancel or exc
                    except Exception:
                        logger.warning("client.aclose failed for %s", execution_id, exc_info=True)
            finally:
                _append_log(
                    f"END execution_id={execution_id} status={info.status.value} "
                    f"samples={stream_writer.sample_count} error={info.error_message or 'none'}"
                )
                if log_file is not None:
                    try:
                        log_file.close()
                    except Exception:
                        pass
                info.end_time = datetime.now()
                self._running.pop(execution_id, None)
            if cleanup_cancel is not None:
                raise cleanup_cancel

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
        max_tokens = _parse_strict_int(
            spec.get("max_tokens"), "max_tokens", default=128, zero_uses_default=True
        ) or 128
        include_usage = bool(spec.get("include_usage", True))
        raw_ft_timeout = spec.get("first_token_timeout_seconds")
        ft_timeout = max(0.2, float(15.0 if raw_ft_timeout is None else raw_ft_timeout))
        raw_req_timeout = spec.get("request_timeout_seconds")
        req_timeout = max(ft_timeout, float(60.0 if raw_req_timeout is None else raw_req_timeout))
        extra_body = spec.get("extra_body") if isinstance(spec.get("extra_body"), dict) else {}
        label = str(spec.get("label") or model)
        thread_name = f"async-vu-{vu_idx + 1}"

        base_headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "Accept-Encoding": "identity"}
        if protocol == "anthropic_sse":
            base_headers["anthropic-version"] = "2023-06-01"
        headers = merge_headers_ci(base_headers, runtime_headers)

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
                if "max_completion_tokens" in extra_body:
                    body.pop("max_tokens", None)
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
                    "error_detail": "",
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
                        await drain_response_bounded(resp)
                    elif not (200 <= status_code < 300):
                        state["protocol_error_code"] = f"http_{status_code}"
                        err_summary = await read_bounded_error_summary(resp)
                        failure_msg = f"HTTP {status_code}: {err_summary}" if err_summary else f"HTTP {status_code}"
                    else:
                        ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                        if ctype and ctype != "text/event-stream":
                            err_summary = await read_bounded_error_summary(resp)
                            stream_end_mono = time.monotonic()
                            state["interrupted"] = True
                            state["protocol_error_code"] = "unexpected_content_type"
                            failure_msg = (
                                f"unexpected_content_type ({ctype}): {err_summary}"
                                if err_summary
                                else f"unexpected_content_type ({ctype})"
                            )
                        else:
                            current_event = ""
                            event_data_lines: list[str] = []
                            event_bytes = 0

                            def _next_timeout() -> float:
                                now_t = time.monotonic()
                                if state["ttft_ms"] is None:
                                    return min(ft_deadline, req_deadline) - now_t
                                return req_deadline - now_t

                            sse_raw_iter = resp.aiter_raw()
                            sse_broke_early = False
                            async for line in _iter_bounded_sse_lines(
                                resp, get_timeout=_next_timeout, stop_event=stop_event, raw_iter=sse_raw_iter
                            ):
                                recv_bytes += len(line.encode("utf-8")) + 1
                                stripped = line.strip()
                                if not stripped:
                                    done = _dispatch_event(current_event, event_data_lines)
                                    current_event = ""
                                    event_data_lines = []
                                    event_bytes = 0
                                    if done:
                                        sse_broke_early = True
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
                                            sse_broke_early = True
                                            break

                            stream_end_mono = time.monotonic()
                            # Drain small trailing bytes (e.g. final CRLF / chunked 0-terminator) on the
                            # same raw iterator so HTTP/1.1 Keep-Alive connections return to IDLE.
                            if sse_broke_early:
                                await drain_response_bounded(resp, raw_iter=sse_raw_iter)
                            # Per SSE spec, discard any trailing unterminated frame at EOF without dispatching.
                            if stop_event.is_set() and not (state["stream_completed"] or state["has_finish_reason"]):
                                state["interrupted"] = True
                                state["protocol_error_code"] = "cancelled"
                                failure_msg = "cancelled"
                            elif state["interrupted"]:
                                err_code = state["protocol_error_code"] or "stream_error"
                                err_detail = state.get("error_detail") or ""
                                failure_msg = f"{err_code}: {err_detail}" if err_detail else err_code
                            else:
                                if state["stream_completed"] or state["has_finish_reason"]:
                                    state["stream_completed"] = True
                                    success = True
                                else:
                                    state["interrupted"] = True
                                    state["protocol_error_code"] = "stream_truncated"
                                    failure_msg = "stream_truncated"
                except _UnsupportedContentEncoding as exc:
                    state["interrupted"] = True
                    state["protocol_error_code"] = "unsupported_content_encoding"
                    failure_msg = f"unsupported_content_encoding: {exc.encoding}"
                    await drain_response_bounded(resp)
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
            raw_weight = item.get("weight")
            if isinstance(raw_weight, bool):
                weight = 1
            else:
                try:
                    weight = max(1, min(20, int(raw_weight or 1)))
                except (TypeError, ValueError, OverflowError):
                    weight = 1
            for _ in range(weight):
                weighted_calls.append({"name": name, "arguments": args})
        if not weighted_calls:
            raise ValueError("MCP workload requires at least one valid tool_calls entry")

        session_mode = str(spec.get("session_mode") or "reuse_session").strip().lower()
        if session_mode not in ("reuse_session", "new_session_per_request"):
            session_mode = "reuse_session"
        protocol_version = str(spec.get("protocol_version") or "2025-03-26").strip() or "2025-03-26"
        raw_mcp_timeout = spec.get("request_timeout_seconds")
        req_timeout = max(1.0, float(30.0 if raw_mcp_timeout is None else raw_mcp_timeout))
        max_resp_bytes = 2 * 1024 * 1024
        thread_name = f"async-mcp-vu-{vu_idx + 1}"

        base_headers = merge_headers_ci(
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Accept-Encoding": "identity",
            },
            runtime_headers,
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
                async with client.stream("DELETE", target_url, headers=del_hdrs) as del_resp:
                    await drain_response_bounded(del_resp)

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
        ) -> tuple[int, dict[str, Any] | None, Optional[str], int, Optional[str], str, float]:
            """Return (status_code, parsed_jsonrpc, new_session_id, recv_bytes, error_code, error_detail, done_mono)."""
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
                raw_sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                new_sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
                if new_sid is not None and any(ord(ch) < 32 or ord(ch) >= 127 for ch in new_sid):
                    await drain_response_bounded(resp)
                    return status, None, None, 0, "invalid_response", "Invalid Mcp-Session-Id header value", time.monotonic()
                if 300 <= status < 400:
                    await drain_response_bounded(resp)
                    return status, None, new_sid, 0, "redirect_blocked", "", time.monotonic()
                if not (200 <= status < 300):
                    err_detail = await read_bounded_error_summary(resp)
                    return status, None, new_sid, 0, f"http_{status}", err_detail, time.monotonic()
                if not expect_response or status in (202, 204):
                    await drain_response_bounded(resp)
                    return status, None, new_sid, 0, None, "", time.monotonic()
                rem = min(req_timeout, deadline - time.monotonic())
                if rem <= 0:
                    raise asyncio.TimeoutError()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in ctype:
                    mcp_raw_iter = resp.aiter_raw()
                    try:
                        parsed, recv_len = await asyncio.wait_for(
                            _read_bounded_mcp_sse(
                                resp, max_bytes=max_resp_bytes, expected_id=expected_id, raw_iter=mcp_raw_iter
                            ),
                            timeout=rem,
                        )
                    except ValueError as exc:
                        msg = str(exc)
                        await drain_response_bounded(resp, raw_iter=mcp_raw_iter)
                        if "Unsupported MCP response Content-Encoding" in msg:
                            return status, None, new_sid, 0, "unsupported_content_encoding", sanitize_error_snippet(msg), time.monotonic()
                        if "exceeded maximum allowed size" in msg:
                            return status, None, new_sid, 0, "response_too_large", "", time.monotonic()
                        if "malformed compression" in msg:
                            return status, None, new_sid, 0, "malformed_compression", "", time.monotonic()
                        return status, None, new_sid, 0, "stream_truncated", "", time.monotonic()
                    done_mono = time.monotonic()
                    await drain_response_bounded(resp, raw_iter=mcp_raw_iter)
                    return status, parsed, new_sid, recv_len, None, "", done_mono

                try:
                    raw_bytes = await asyncio.wait_for(
                        _read_bounded_body(resp, max_bytes=max_resp_bytes),
                        timeout=rem,
                    )
                except ValueError as exc:
                    msg = str(exc)
                    await drain_response_bounded(resp)
                    if "Unsupported MCP response Content-Encoding" in msg:
                        return status, None, new_sid, 0, "unsupported_content_encoding", sanitize_error_snippet(msg), time.monotonic()
                    if "exceeded maximum allowed size" in msg:
                        return status, None, new_sid, 0, "response_too_large", "", time.monotonic()
                    if "malformed compression" in msg:
                        return status, None, new_sid, 0, "malformed_compression", "", time.monotonic()
                    return status, None, new_sid, 0, "invalid_response", "", time.monotonic()
                recv_len = len(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    return status, None, new_sid, recv_len, "invalid_json", "", time.monotonic()
                if not isinstance(parsed, dict):
                    return status, None, new_sid, recv_len, "invalid_json", "", time.monotonic()
                if expected_id is not None:
                    if parsed.get("jsonrpc") != "2.0":
                        return status, parsed, new_sid, recv_len, "invalid_jsonrpc_envelope", "", time.monotonic()
                    if "id" not in parsed or not _jsonrpc_ids_match(parsed.get("id"), expected_id):
                        return status, parsed, new_sid, recv_len, "jsonrpc_id_mismatch", "", time.monotonic()
                return status, parsed, new_sid, recv_len, None, "", time.monotonic()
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
                status, parsed, sid, _, err, _, _ = await _send_mcp_rpc(init_payload, session_id=None, expect_response=True)
                owned_sid = sid
                if err is not None:
                    return None, None, err, status
                ok_init, init_err = _validate_jsonrpc_envelope(parsed, expected_id=init_id, method="initialize")
                if not ok_init:
                    return None, None, init_err, status
                init_res = parsed.get("result") if isinstance(parsed, dict) and isinstance(parsed.get("result"), dict) else {}
                raw_ver = init_res.get("protocolVersion")
                negotiated_ver = str(raw_ver).strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
                if negotiated_ver is not None and any(ord(ch) < 32 or ord(ch) >= 127 for ch in negotiated_ver):
                    negotiated_ver = None
                    return None, None, "invalid_response", status
                notif_payload = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
                try:
                    n_status, _, _, _, n_err, _, _ = await _send_mcp_rpc(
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
                    except Exception:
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
                        status_code, parsed, new_sid, recv_bytes, rpc_err_code, rpc_err_detail, rpc_done_mono = await _send_mcp_rpc(
                            call_payload,
                            session_id=active_session_id,
                            mcp_protocol_version=active_protocol_version,
                            expect_response=True,
                        )
                        req_end = rpc_done_mono
                        if new_sid and session_mode == "reuse_session":
                            if active_session_id and active_session_id != new_sid:
                                sessions_to_cleanup.append((active_session_id, active_protocol_version))
                            active_session_id = new_sid
                        if rpc_err_code is not None:
                            protocol_error_code = rpc_err_code
                            failure_msg = f"{rpc_err_code}: {rpc_err_detail}" if rpc_err_detail else rpc_err_code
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
                                detail_txt = ""
                                if isinstance(parsed, dict):
                                    if isinstance(parsed.get("error"), dict):
                                        detail_txt = sanitize_error_snippet(parsed["error"].get("message") or "")
                                    elif isinstance(parsed.get("result"), dict):
                                        c_list = parsed["result"].get("content")
                                        if isinstance(c_list, list) and c_list and isinstance(c_list[0], dict):
                                            detail_txt = sanitize_error_snippet(c_list[0].get("text") or "")
                                failure_msg = (
                                    f"{protocol_error_code}: {detail_txt}" if detail_txt else protocol_error_code
                                )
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
