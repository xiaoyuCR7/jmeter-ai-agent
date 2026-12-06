"""MCP & Agent benchmark tools for zero-Java LLM Streaming (SSE) and MCP Server load testing."""

from __future__ import annotations

import asyncio
import ipaddress
import os
from typing import Any, Optional
from urllib.parse import urlsplit

from app.services.ai.agent.tool_registry import Tool
from app.services.engines.async_stream_engine import MAX_WORKLOAD_CONCURRENCY

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_API_KEY_ENV_PREFIX = "BENCH_"


def _resolve_runtime_headers(
    *,
    protocol: str,
    api_key: Optional[str] = None,
    api_key_env: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Build in-memory HTTP headers for a native benchmark run; never persisted to disk."""
    runtime_headers: dict[str, str] = {}
    if isinstance(headers, dict):
        for k, v in headers.items():
            key_s = str(k).strip()
            val_s = str(v)
            if not key_s or "\n" in key_s or "\r" in key_s or "\n" in val_s or "\r" in val_s:
                raise ValueError(f"Invalid header key/value for {key_s!r}")
            if key_s.lower() == "host":
                raise ValueError("Custom Host header is not allowed")
            runtime_headers[key_s] = val_s

    resolved_key = (api_key or "").strip()
    if not resolved_key and api_key_env:
        env_name = str(api_key_env).strip()
        if not env_name.startswith(_API_KEY_ENV_PREFIX) or not env_name.replace("_", "").isalnum():
            raise ValueError(
                f"api_key_env must start with '{_API_KEY_ENV_PREFIX}' and contain only alphanumeric/underscore characters"
            )
        resolved_key = (os.environ.get(env_name) or "").strip()
        if not resolved_key:
            raise ValueError(f"Environment variable '{env_name}' is not set or empty")

    if resolved_key:
        if "\n" in resolved_key or "\r" in resolved_key:
            raise ValueError("API key contains invalid newline characters")
        lower_keys = {k.lower() for k in runtime_headers}
        if protocol == "anthropic_sse":
            if "x-api-key" not in lower_keys:
                runtime_headers["x-api-key"] = resolved_key
        else:
            if "authorization" not in lower_keys:
                runtime_headers["Authorization"] = f"Bearer {resolved_key}"

    return runtime_headers


async def run_llm_benchmark(
    target_url: str,
    model: str,
    protocol: str = "openai_sse",
    prompts: Optional[list[str]] = None,
    concurrency: int = 2,
    duration_seconds: int = 30,
    ramp_up_seconds: int = 0,
    max_tokens: int = 128,
    first_token_timeout_seconds: float = 15.0,
    request_timeout_seconds: float = 60.0,
    api_key: Optional[str] = None,
    api_key_env: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    project_id: str = "default",
    callback_url: Optional[str] = None,
    callback_tag: Optional[str] = None,
    git_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Run a zero-Java native async LLM SSE streaming load test measuring TTFT, TPOT, Tokens/s, and interruption rate."""
    from app.services.confirmations import approved_details
    from app.services.engines.async_stream_engine import resolve_and_validate_stream_target_url
    from app.services.execution_lifecycle import execution_lifecycle

    proto = (protocol or "openai_sse").strip().lower()
    if proto not in ("openai_sse", "anthropic_sse"):
        raise ValueError("protocol must be 'openai_sse' or 'anthropic_sse'")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    if isinstance(concurrency, bool) or int(concurrency) < 1 or int(concurrency) > MAX_WORKLOAD_CONCURRENCY:
        raise ValueError(f"concurrency must be between 1 and {MAX_WORKLOAD_CONCURRENCY}")
    if isinstance(duration_seconds, bool) or float(duration_seconds) <= 0:
        raise ValueError("duration_seconds must be > 0")

    validated_url, resolved_ips = await asyncio.to_thread(resolve_and_validate_stream_target_url, target_url)
    runtime_headers = _resolve_runtime_headers(
        protocol=proto,
        api_key=api_key,
        api_key_env=api_key_env,
        headers=headers,
    )

    parts = urlsplit(validated_url)
    all_loopback = bool(resolved_ips) and all(ipaddress.ip_address(ip).is_loopback for ip in resolved_ips)
    if parts.scheme.lower() == "http" and not all_loopback and (runtime_headers or bool(parts.query)):
        raise ValueError(
            "Refusing to transmit benchmark credentials, custom headers, or URL query parameters "
            "over plain HTTP to a non-loopback address; use HTTPS"
        )

    clean_prompts = [str(p) for p in (prompts or ["Reply with a concise greeting."]) if str(p).strip()]
    if not clean_prompts:
        clean_prompts = ["Reply with a concise greeting."]

    workload_spec = {
        "workload_kind": "llm_sse",
        "target_url": validated_url,
        "model": model.strip(),
        "label": model.strip(),
        "protocol": proto,
        "prompts": clean_prompts,
        "concurrency": int(concurrency),
        "duration_seconds": float(duration_seconds),
        "ramp_up_seconds": max(0.0, float(ramp_up_seconds or 0)),
        "max_tokens": max(1, int(max_tokens or 128)),
        "first_token_timeout_seconds": max(0.5, float(first_token_timeout_seconds or 15.0)),
        "request_timeout_seconds": max(1.0, float(request_timeout_seconds or 60.0)),
    }

    shown = approved_details.get() or {}
    execution = await execution_lifecycle.submit_native_workload(
        workload_spec,
        engine="async_stream",
        project_id=project_id or "default",
        runtime_headers=runtime_headers,
        runtime_target_url=validated_url,
        expected_env_fingerprint=shown.get("env_fingerprint"),
        callback_url=callback_url,
        callback_tag=callback_tag,
        git_context=git_context,
    )
    return {
        "execution_id": execution.id,
        "status": execution.status.value,
        "engine": "async_stream",
        "protocol": proto,
        "model": model.strip(),
        "note": (
            "LLM streaming benchmark started in the background. Poll get_execution_status at measured intervals, "
            "then call get_execution_evidence and verify_report_claims once completed."
        ),
    }


benchmark_tools = [
    Tool(
        name="run_llm_benchmark",
        description=(
            "Run a zero-Java native async LLM Streaming (SSE) load test against an OpenAI-compatible or "
            "Anthropic-compatible endpoint. Measures deterministic TTFT, TPOT, Tokens/s, and stream interruption rate, "
            "producing both result.jtl and stream_metrics.jsonl for FactLedger / FactValidator verification."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target_url": {"type": "string", "description": "Full http(s) endpoint URL (e.g. http://localhost:11434/v1/chat/completions)"},
                "model": {"type": "string", "description": "Model identifier sent in the request payload"},
                "protocol": {"type": "string", "enum": ["openai_sse", "anthropic_sse"], "default": "openai_sse"},
                "prompts": {"type": "array", "items": {"type": "string"}, "description": "List of prompts cycled across virtual users"},
                "concurrency": {"type": "integer", "minimum": 1, "maximum": MAX_WORKLOAD_CONCURRENCY, "default": 2},
                "duration_seconds": {"type": "integer", "minimum": 1, "default": 30, "description": "Required finite duration bound in seconds"},
                "ramp_up_seconds": {"type": "integer", "minimum": 0, "default": 0},
                "max_tokens": {"type": "integer", "minimum": 1, "default": 128},
                "first_token_timeout_seconds": {"type": "number", "minimum": 0.5, "default": 15},
                "request_timeout_seconds": {"type": "number", "minimum": 1, "default": 60},
                "api_key": {"type": "string", "description": "Optional API key (kept in memory only, redacted in approval tickets)"},
                "api_key_env": {"type": "string", "description": "Preferred: BENCH_* environment variable name holding the API key (e.g. BENCH_LLM_API_KEY)"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional extra HTTP headers (kept in memory only)"},
                "project_id": {"type": "string", "default": "default"},
                "callback_url": {"type": "string", "description": "Optional HTTPS webhook URL (must match WEBHOOK_ALLOWED_HOSTS)"},
                "callback_tag": {"type": "string", "description": "Optional correlation tag echoed in callback payload"},
                "git_context": {"type": "object", "description": "Optional Git commit/PR metadata for regression attribution"},
            },
            "required": ["target_url", "model", "duration_seconds"],
        },
        handler=run_llm_benchmark,
        risk="execute",
    ),
]
