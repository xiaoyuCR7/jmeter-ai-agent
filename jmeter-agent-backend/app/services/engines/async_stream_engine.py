"""Native asyncio streaming load engine (zero-Java) for LLM SSE & MCP workloads."""

from __future__ import annotations

import asyncio
import csv
import ipaddress
import json
import logging
import os
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.core.ids import validate_id
from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services.engines.base import STREAM_METRICS_FILE
from app.services.notifications import _ip_is_blocked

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


def validate_stream_target_url(url: str) -> str:
    """Validate target URL scheme/host and reject cloud metadata IPs via DNS resolution."""
    if not isinstance(url, str):
        raise ValueError("Target URL must be a string")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048:
        raise ValueError("Target URL is empty or exceeds maximum length")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Target URL contains invalid control characters")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Target URL must use http or https")
    if parts.username or parts.password:
        raise ValueError("Target URL must not contain embedded credentials")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Target URL must include a valid hostname")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("Target URL has an invalid port") from exc

    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Target host '{host}' could not be resolved") from exc
    if not addrinfos:
        raise ValueError(f"Target host '{host}' resolved to no addresses")

    for _fam, _st, _proto, _canon, sockaddr in addrinfos:
        try:
            ip_obj = ipaddress.ip_address(sockaddr[0])
        except ValueError as exc:
            raise ValueError(f"Target host '{host}' resolved to invalid IP address") from exc
        # Cloud metadata IPs are always blocked even when private/loopback targets are allowed by policy.
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError(f"Target host '{host}' resolved to a blocked cloud metadata IP address")

    return cleaned


def _parse_openai_sse_chunk(
    data_str: str,
    *,
    now_mono: float,
    req_start_mono: float,
    state: dict[str, Any],
) -> bool:
    """Parse one OpenAI SSE `data:` line. Returns True if stream reached [DONE]."""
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
        token_text = delta.get("content") or delta.get("reasoning_content")
        if isinstance(token_text, str) and len(token_text) > 0:
            if state["ttft_ms"] is None:
                state["ttft_ms"] = round((now_mono - req_start_mono) * 1000.0, 3)
            state["chunk_tokens"] += 1
        finish_reason = choice0.get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason.strip():
            state["finish_reason"] = finish_reason.strip()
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
    """Parse one Anthropic SSE `data:` line. Returns True if stream reached message_stop."""
    try:
        payload = json.loads(data_str)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False

    ev_type = (event_name or str(payload.get("type") or "")).strip()
    if ev_type == "content_block_delta":
        delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
        token_text = delta.get("text") or delta.get("thinking")
        if isinstance(token_text, str) and len(token_text) > 0:
            if state["ttft_ms"] is None:
                state["ttft_ms"] = round((now_mono - req_start_mono) * 1000.0, 3)
            state["chunk_tokens"] += 1
    elif ev_type == "message_delta":
        delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
        stop_reason = delta.get("stop_reason")
        if isinstance(stop_reason, str) and stop_reason.strip():
            state["finish_reason"] = stop_reason.strip()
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
        state["protocol_error_code"] = str(err.get("type") or "anthropic_stream_error")
        state["interrupted"] = True
        return True
    return False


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

        target_url = await asyncio.to_thread(validate_stream_target_url, str(spec.get("target_url") or ""))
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
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(request_timeout, connect=min(10.0, request_timeout)),
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_connections,
            ),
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
        write_lock = asyncio.Lock()
        start_mono = time.monotonic()
        deadline = start_mono + duration_seconds

        jtl_file = jtl_path.open("w", encoding="utf-8", newline="")
        stream_file = stream_path.open("w", encoding="utf-8")
        jtl_writer = csv.DictWriter(jtl_file, fieldnames=JTL_FIELDNAMES)
        jtl_writer.writeheader()
        jtl_file.flush()

        async def _record_sample(jtl_row: dict[str, Any], stream_rec: dict[str, Any]) -> None:
            async with write_lock:
                jtl_writer.writerow(jtl_row)
                jtl_file.flush()
                stream_file.write(json.dumps(stream_rec, ensure_ascii=False) + "\n")
                stream_file.flush()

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
        try:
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
                else:
                    raise ValueError(f"Unsupported workload_kind: {workload_kind}")
                vu_tasks.append(asyncio.create_task(coro))
            entry["tasks"] = vu_tasks
            await asyncio.gather(*vu_tasks, return_exceptions=True)

            if entry["cancel_requested"]:
                info.status = TestExecutionStatus.CANCELLED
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
            await asyncio.gather(*entry["tasks"], return_exceptions=True)
            info.status = TestExecutionStatus.CANCELLED
            raise
        except Exception as exc:
            info.status = TestExecutionStatus.FAILED
            info.error_message = str(exc)
        finally:
            stop_event.set()
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
            if not client.is_closed:
                await client.aclose()
            jtl_file.close()
            stream_file.close()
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
        record_sample: Callable[[dict[str, Any], dict[str, Any]], Any],
    ) -> None:
        if start_delay > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=start_delay)
                return
            except asyncio.TimeoutError:
                pass

        protocol = str(spec.get("protocol") or "openai_sse").strip().lower()
        model = str(spec.get("model") or "default-model")
        prompts = [str(p) for p in (spec.get("prompts") or ["Say hello."]) if str(p).strip()]
        if not prompts:
            prompts = ["Say hello."]
        max_tokens = int(spec.get("max_tokens") or 128)
        include_usage = bool(spec.get("include_usage", True))
        ft_timeout = max(0.2, float(spec.get("first_token_timeout_seconds") or 15.0))
        extra_body = spec.get("extra_body") if isinstance(spec.get("extra_body"), dict) else {}
        label = str(spec.get("label") or model)
        thread_name = f"async-vu-{vu_idx + 1}"

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if protocol == "anthropic_sse":
            headers["anthropic-version"] = "2023-06-01"
        headers.update(runtime_headers)

        entry["active_vus"] += 1
        completed_iters = 0
        try:
            while not stop_event.is_set() and time.monotonic() < deadline:
                if iterations is not None and completed_iters >= iterations:
                    break
                prompt = prompts[(vu_idx + completed_iters) % len(prompts)]
                if protocol == "anthropic_sse":
                    body: dict[str, Any] = {
                        "model": model,
                        "max_tokens": max_tokens,
                        "stream": True,
                        "messages": [{"role": "user", "content": prompt}],
                        **extra_body,
                    }
                else:
                    body = {
                        "model": model,
                        "max_tokens": max_tokens,
                        "stream": True,
                        "messages": [{"role": "user", "content": prompt}],
                        **extra_body,
                    }
                    if include_usage and "stream_options" not in body:
                        body["stream_options"] = {"include_usage": True}

                body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
                start_ts_ms = int(time.time() * 1000)
                req_start = time.monotonic()
                state: dict[str, Any] = {
                    "ttft_ms": None,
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

                try:
                    async with client.stream("POST", target_url, content=body_bytes, headers=headers) as resp:
                        status_code = resp.status_code
                        response_msg = resp.reason_phrase or ""
                        if 300 <= status_code < 400:
                            state["protocol_error_code"] = "redirect_blocked"
                            failure_msg = f"redirect_blocked (HTTP {status_code})"
                        elif not (200 <= status_code < 300):
                            state["protocol_error_code"] = f"http_{status_code}"
                            failure_msg = f"HTTP {status_code}"
                        else:
                            current_event = ""
                            line_iter = resp.aiter_lines()
                            while True:
                                if stop_event.is_set():
                                    state["interrupted"] = True
                                    state["protocol_error_code"] = "cancelled"
                                    failure_msg = "cancelled"
                                    break
                                try:
                                    if state["ttft_ms"] is None:
                                        rem = ft_timeout - (time.monotonic() - req_start)
                                        if rem <= 0:
                                            raise asyncio.TimeoutError()
                                        line = await asyncio.wait_for(line_iter.__anext__(), timeout=rem)
                                    else:
                                        line = await line_iter.__anext__()
                                except StopAsyncIteration:
                                    break
                                except asyncio.TimeoutError:
                                    state["interrupted"] = True
                                    state["protocol_error_code"] = "ttft_timeout"
                                    failure_msg = "ttft_timeout"
                                    break

                                recv_bytes += len(line.encode("utf-8")) + 1
                                stripped = line.strip()
                                if not stripped:
                                    current_event = ""
                                    continue
                                if stripped.startswith(":"):
                                    continue
                                if stripped.startswith("event:"):
                                    current_event = stripped[6:].strip()
                                    continue
                                if stripped.startswith("data:"):
                                    data_str = stripped[5:].strip()
                                    now_m = time.monotonic()
                                    if protocol == "anthropic_sse":
                                        done = _parse_anthropic_sse_chunk(
                                            current_event,
                                            data_str,
                                            now_mono=now_m,
                                            req_start_mono=req_start,
                                            state=state,
                                        )
                                    else:
                                        done = _parse_openai_sse_chunk(
                                            data_str,
                                            now_mono=now_m,
                                            req_start_mono=req_start,
                                            state=state,
                                        )
                                    if done:
                                        break

                            if not state["interrupted"]:
                                if state["stream_completed"] or state["has_finish_reason"]:
                                    state["stream_completed"] = True
                                    success = True
                                else:
                                    state["interrupted"] = True
                                    state["protocol_error_code"] = "stream_truncated"
                                    failure_msg = "stream_truncated"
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

                total_ms = round((time.monotonic() - req_start) * 1000.0, 3)
                end_ts_ms = start_ts_ms + max(0, int(round(total_ms)))
                output_tokens = (
                    state["usage_tokens"] if state["usage_tokens"] is not None else state["chunk_tokens"]
                )
                ttft_ms = state["ttft_ms"]
                tpot_ms: Optional[float] = None
                if output_tokens >= 2 and ttft_ms is not None and total_ms >= ttft_ms:
                    tpot_ms = round((total_ms - ttft_ms) / (output_tokens - 1), 3)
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
