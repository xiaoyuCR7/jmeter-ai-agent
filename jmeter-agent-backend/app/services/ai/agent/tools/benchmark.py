"""MCP & Agent benchmark tools for zero-Java LLM Streaming (SSE) and MCP Server load testing."""

from __future__ import annotations

import asyncio
from datetime import datetime
import ipaddress
import math
import os
from pathlib import Path
import re
import uuid
from typing import Any, Optional
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.ids import validate_id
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
    seen_lower: dict[str, str] = {}
    if isinstance(headers, dict):
        for k, v in headers.items():
            key_s = str(k).strip()
            val_s = str(v)
            if not key_s or "\n" in key_s or "\r" in key_s or "\n" in val_s or "\r" in val_s:
                raise ValueError(f"Invalid header key/value for {key_s!r}")
            lk = key_s.lower()
            if lk == "host":
                raise ValueError("Custom Host header is not allowed")
            prev_key = seen_lower.get(lk)
            if prev_key is not None and prev_key != key_s:
                runtime_headers.pop(prev_key, None)
            runtime_headers[key_s] = val_s
            seen_lower[lk] = key_s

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



def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(val)
    except OverflowError:
        return False


def _validate_mcp_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list) or not tool_calls:
        raise ValueError("tool_calls must be a non-empty list of {'name': str, 'arguments'?: dict, 'weight'?: int}")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(tool_calls):
        if not isinstance(item, dict):
            raise ValueError(f"tool_calls[{idx}] must be an object")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"tool_calls[{idx}].name must be a non-empty string")
        args = item.get("arguments")
        if args is None:
            args = {}
        elif not isinstance(args, dict):
            raise ValueError(f"tool_calls[{idx}].arguments must be an object")
        raw_weight = item.get("weight", 1)
        if not _is_finite_number(raw_weight) or int(raw_weight) < 1:
            raise ValueError(f"tool_calls[{idx}].weight must be an integer >= 1")
        normalized.append({"name": name, "arguments": args, "weight": min(20, int(raw_weight))})
    return normalized


async def _submit_native_with_production_confirmation(
    tool_name: str,
    workload_spec: dict[str, Any],
    *,
    target_url: str,
    **submit_kwargs,
):
    """Submit a native workload, prompting for explicit production confirmation in local mode."""
    from app.services.confirmations import approved_details, confirmations
    from app.services.execution_lifecycle import execution_lifecycle
    from app.services.jmeter.environment import ProductionRunNeedsConfirmation

    headless_or_policy = settings.DEPLOY_MODE == "headless" or bool((settings.POLICY_FILE or "").strip())
    shown = approved_details.get() or {}
    submit_kwargs["confirm_production"] = bool(shown.get("production_approved"))
    try:
        return await execution_lifecycle.submit_native_workload(workload_spec, **submit_kwargs)
    except ProductionRunNeedsConfirmation as error:
        if headless_or_policy:
            raise ValueError(
                f"{error} Explicit approval ticket is required in headless/policy mode."
            ) from error
        from app.services.execution_lifecycle import active_environment
        from app.services.storage import store as _store

        _proj = _store.get_project(submit_kwargs.get("project_id") or "default")
        _env_id, _active = active_environment(_proj)
        prompted_env_fp = (
            {"id": _env_id, "kind": _active.kind, "base_url": _active.base_url or ""}
            if _active is not None
            else {"id": None, "kind": "none", "base_url": ""}
        )
        decision = await confirmations.ask(
            tool_name,
            {"target_url": target_url},
            {
                "production_environment": error.environment,
                "base_url": error.base_url,
                "threads": error.threads,
                "env_fingerprint": prompted_env_fp,
            },
        )
        if decision != "approved":
            reason = (
                "The user denied it; do not retry automatically."
                if decision == "denied"
                else "Nobody answered in the JMeter Agent window in time; ask the user to open it, then try again."
            )
            raise ValueError(f"{error} {reason}") from error
        submit_kwargs["confirm_production"] = True
        submit_kwargs["expected_env_fingerprint"] = prompted_env_fp
        return await execution_lifecycle.submit_native_workload(workload_spec, **submit_kwargs)


async def _submit_jmeter_with_production_confirmation(
    tool_name: str,
    jmx_path: str,
    *,
    target_url: str,
    **submit_kwargs,
):
    """Submit a JMeter run, prompting for explicit production confirmation in local mode."""
    from app.services.confirmations import approved_details, confirmations
    from app.services.execution_lifecycle import execution_lifecycle
    from app.services.jmeter.environment import ProductionRunNeedsConfirmation

    import hashlib
    from pathlib import Path

    headless_or_policy = settings.DEPLOY_MODE == "headless" or bool((settings.POLICY_FILE or "").strip())
    shown = approved_details.get() or {}
    submit_kwargs["confirm_production"] = bool(shown.get("production_approved"))
    def _file_sha256(target: Path) -> str | None:
        if not target.is_file():
            return None
        digest = hashlib.sha256()
        with target.open("rb") as fh:
            while chunk := fh.read(65536):
                digest.update(chunk)
        return digest.hexdigest()

    jmx_file = Path(jmx_path)
    approved_digest = await asyncio.to_thread(_file_sha256, jmx_file)
    try:
        return await execution_lifecycle.submit(jmx_path, **submit_kwargs)
    except ProductionRunNeedsConfirmation as error:
        if headless_or_policy:
            raise ValueError(
                f"{error} Explicit approval ticket is required in headless/policy mode."
            ) from error
        from app.services.execution_lifecycle import active_environment
        from app.services.storage import store as _store

        _proj = _store.get_project(submit_kwargs.get("project_id") or "default")
        _env_id, _active = active_environment(_proj)
        prompted_env_fp = (
            {"id": _env_id, "kind": _active.kind, "base_url": _active.base_url or ""}
            if _active is not None
            else {"id": None, "kind": "none", "base_url": ""}
        )
        effective_project_id = submit_kwargs.get("project_id") or "default"
        decision = await confirmations.ask(
            tool_name,
            {"target_url": target_url, "project_id": effective_project_id},
            {
                "production_environment": error.environment,
                "base_url": error.base_url,
                "threads": error.threads,
                "env_fingerprint": prompted_env_fp,
            },
        )
        if decision != "approved":
            reason = (
                "The user denied it; do not retry automatically."
                if decision == "denied"
                else "Nobody answered in the JMeter Agent window in time; ask the user to open it, then try again."
            )
            raise ValueError(f"{error} {reason}") from error
        if approved_digest is not None:
            current_digest = await asyncio.to_thread(_file_sha256, jmx_file)
            if current_digest is None:
                raise ValueError(
                    "Test plan file disappeared while awaiting production confirmation; re-approval is required."
                ) from error
            if current_digest != approved_digest:
                raise ValueError(
                    "Test plan content changed while awaiting production confirmation; re-approval is required."
                ) from error
        submit_kwargs["confirm_production"] = True
        submit_kwargs["expected_env_fingerprint"] = prompted_env_fp
        return await execution_lifecycle.submit(jmx_path, **submit_kwargs)


async def run_llm_benchmark(
    target_url: str,
    model: str,
    protocol: str = "openai_sse",
    prompts: Optional[list[str]] = None,
    concurrency: int = 2,
    duration_seconds: int = 30,
    ramp_up_seconds: int = 0,
    max_tokens: int = 128,
    include_usage: bool = True,
    extra_body: Optional[dict[str, Any]] = None,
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

    proto = (protocol or "openai_sse").strip().lower()
    if proto not in ("openai_sse", "anthropic_sse"):
        raise ValueError("protocol must be 'openai_sse' or 'anthropic_sse'")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    if not _is_finite_number(concurrency) or int(concurrency) < 1 or int(concurrency) > MAX_WORKLOAD_CONCURRENCY:
        raise ValueError(f"concurrency must be between 1 and {MAX_WORKLOAD_CONCURRENCY}")
    if not _is_finite_number(duration_seconds) or float(duration_seconds) <= 0:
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

    if extra_body is not None and not isinstance(extra_body, dict):
        raise ValueError("extra_body must be a JSON object")
    for param_name, param_val in (
        ("ramp_up_seconds", ramp_up_seconds),
        ("max_tokens", max_tokens),
        ("first_token_timeout_seconds", first_token_timeout_seconds),
        ("request_timeout_seconds", request_timeout_seconds),
    ):
        if param_val is not None and not _is_finite_number(param_val):
            raise ValueError(f"{param_name} must be a finite number")

    workload_spec: dict[str, Any] = {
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
        "include_usage": bool(include_usage),
        "first_token_timeout_seconds": max(0.5, float(first_token_timeout_seconds or 15.0)),
        "request_timeout_seconds": max(1.0, float(request_timeout_seconds or 60.0)),
    }
    if extra_body:
        workload_spec["extra_body"] = dict(extra_body)
    if api_key_env and str(api_key_env).strip():
        workload_spec["api_key_env"] = str(api_key_env).strip()

    shown = approved_details.get() or {}
    execution = await _submit_native_with_production_confirmation(
        "run_llm_benchmark",
        workload_spec,
        target_url=validated_url,
        engine="async_stream",
        project_id=project_id or "default",
        runtime_headers=runtime_headers,
        runtime_target_url=validated_url,
        expected_env_fingerprint=shown.get("env_fingerprint"),
        approved_by_ticket=bool(shown.get("via_ticket")),
        callback_url=callback_url,
        callback_tag=callback_tag,
        git_context=git_context,
    )
    return {
        "execution_id": execution.id,
        "test_plan_id": execution.test_plan_id,
        "status": execution.status.value,
        "engine": "async_stream",
        "protocol": proto,
        "model": model.strip(),
        "note": (
            "LLM streaming benchmark started in the background. Poll get_execution_status at measured intervals, "
            "then call get_execution_evidence and verify_report_claims once completed."
        ),
    }


async def inspect_mcp_server(
    target_url: str,
    api_key: Optional[str] = None,
    api_key_env: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    timeout_seconds: float = 15.0,
    include_schemas: bool = False,
    max_tools: int = 50,
) -> dict[str, Any]:
    """Read-only discovery of a Streamable-HTTP MCP server (initialize + tools/list); never invokes tools."""
    from app.services.mcp_benchmark import discover_mcp_server

    # Enforce policy allowed_api_key_envs before reading process credentials (inspect_mcp_server is risk='read').
    if api_key_env is not None and str(api_key_env).strip():
        env_name = str(api_key_env).strip()
        policy_path = (settings.POLICY_FILE or "").strip()
        if policy_path or settings.DEPLOY_MODE == "headless":
            from app.services.policy import load_policy

            evaluator = load_policy(policy_path)
            if evaluator.config is None:
                raise ValueError(evaluator.load_error or "Policy file could not be loaded (fail-closed)")
            if env_name not in evaluator.config.allowed_api_key_envs:
                raise ValueError(
                    f"Environment credential '{env_name}' is not in policy allowed_api_key_envs"
                )

    runtime_headers = _resolve_runtime_headers(
        protocol="mcp_streamable_http",
        api_key=api_key,
        api_key_env=api_key_env,
        headers=headers,
    )
    if timeout_seconds is not None and not _is_finite_number(timeout_seconds):
        raise ValueError("timeout_seconds must be a finite number")
    if max_tools is not None and not _is_finite_number(max_tools):
        raise ValueError("max_tools must be a finite number")
    result = await discover_mcp_server(
        target_url,
        headers=runtime_headers,
        timeout_seconds=max(1.0, float(timeout_seconds or 15.0)),
    )
    cap = max(1, min(int(max_tools or 50), 200))
    raw_tools = result.get("tools") or []
    tools_truncated = len(raw_tools) > cap
    sliced_tools = raw_tools[:cap]
    if not include_schemas:
        slimmed_tools = []
        for entry in sliced_tools:
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            schema = item.pop("inputSchema", None)
            if isinstance(schema, dict):
                props = schema.get("properties")
                item["param_names"] = list(props.keys())[:30] if isinstance(props, dict) else []
                req = schema.get("required")
                item["required_params"] = list(req)[:30] if isinstance(req, list) else []
            slimmed_tools.append(item)
        result["tools"] = slimmed_tools
        result["schemas_omitted"] = True
    else:
        result["tools"] = sliced_tools
        result["schemas_omitted"] = False
    if tools_truncated:
        result["tools_truncated"] = True
        result["safe_skeleton"] = (result.get("safe_skeleton") or [])[:cap]
    return result


async def generate_mcp_test_plan(
    target_url: str,
    tool_calls: list[dict[str, Any]],
    concurrency: int = 5,
    duration_seconds: int = 30,
    ramp_up_seconds: int = 5,
    session_mode: str = "reuse_session",
    protocol_version: str = "2025-03-26",
    headers: Optional[dict[str, str]] = None,
    project_id: str = "default",
    name: Optional[str] = None,
    *,
    _skip_host_allowlist: bool = False,
) -> dict[str, Any]:
    """Generate a zero-Groovy, jmx_lint-clean JMeter JMX test plan for an MCP Streamable-HTTP server."""
    from app.models.schemas import TestConfig, TestPlanInfo
    from app.services.engines.async_stream_engine import sanitize_target_url
    from app.services.execution_lifecycle import execution_lifecycle
    from app.services.jmeter import jmx_lint, script_risk
    from app.services.jmeter.mcp_template import generate_mcp_jmx
    from app.services.mcp_benchmark import resolve_and_validate_mcp_target_url

    if not _is_finite_number(concurrency) or int(concurrency) < 1 or int(concurrency) > MAX_WORKLOAD_CONCURRENCY:
        raise ValueError(f"concurrency must be between 1 and {MAX_WORKLOAD_CONCURRENCY}")
    if not _is_finite_number(duration_seconds) or int(duration_seconds) < 1:
        raise ValueError("duration_seconds must be >= 1")
    if ramp_up_seconds is not None and not _is_finite_number(ramp_up_seconds):
        raise ValueError("ramp_up_seconds must be a finite number")
    clean_calls = _validate_mcp_tool_calls(tool_calls)
    validated_url, resolved_ips = await asyncio.to_thread(
        resolve_and_validate_mcp_target_url, target_url, skip_host_allowlist=_skip_host_allowlist
    )
    sanitized_url = sanitize_target_url(validated_url)
    pid = validate_id(project_id or "default")

    plan_name = (name or f"MCP Load Test ({len(clean_calls)} tools)").strip()
    xml_text = generate_mcp_jmx(
        sanitized_url,
        clean_calls,
        concurrency=int(concurrency),
        duration_seconds=int(duration_seconds),
        ramp_up_seconds=max(0, int(ramp_up_seconds or 0)),
        session_mode=session_mode,
        protocol_version=protocol_version,
        headers=headers,
        pinned_ips=resolved_ips,
        test_name=plan_name,
    )
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", plan_name).strip("_")[:40] or "mcp_plan"
    plan_id = uuid.uuid4().hex

    def _validate_and_write_mcp_jmx() -> Path:
        lint_issues = jmx_lint.lint(xml_text)
        if lint_issues:
            raise ValueError(f"Generated MCP JMX failed jmx_lint: {lint_issues[:3]}")
        if script_risk.scan(xml_text.encode("utf-8")):
            raise ValueError("Generated MCP JMX must remain zero-Groovy / zero-script")
        plan_dir = Path(settings.TEST_PLANS_DIR).resolve() / pid
        plan_dir.mkdir(parents=True, exist_ok=True)
        out_path = plan_dir / f"mcp_{slug}_{plan_id[:8]}.jmx"
        out_path.write_text(xml_text, encoding="utf-8")
        return out_path

    jmx_path = await asyncio.to_thread(_validate_and_write_mcp_jmx)

    plan = await execution_lifecycle.register_plan(
        TestPlanInfo(
            id=plan_id,
            project_id=pid,
            name=plan_name,
            jmx_path=str(jmx_path),
            created_at=datetime.now(),
            test_config=TestConfig(
                test_type="custom",
                concurrent_users=int(concurrency),
                duration_seconds=int(duration_seconds),
                ramp_up_seconds=max(0, int(ramp_up_seconds or 0)),
            ),
            endpoints_count=len(clean_calls),
        )
    )
    return {
        "test_plan_id": plan.id,
        "project_id": plan.project_id,
        "jmx_path": plan.jmx_path,
        "tool_count": len(clean_calls),
        "session_mode": session_mode,
        "target_url": sanitized_url,
    }


async def run_mcp_benchmark(
    target_url: str,
    tool_calls: list[dict[str, Any]],
    engine: str = "async_stream",
    concurrency: int = 2,
    duration_seconds: int = 30,
    ramp_up_seconds: int = 0,
    session_mode: str = "reuse_session",
    protocol_version: str = "2025-03-26",
    request_timeout_seconds: float = 30.0,
    api_key: Optional[str] = None,
    api_key_env: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    project_id: str = "default",
    callback_url: Optional[str] = None,
    callback_tag: Optional[str] = None,
    git_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Run an MCP Streamable-HTTP load test via native async_stream (default, zero-Java) or JMeter."""
    from app.services.confirmations import approved_details
    from app.services.mcp_benchmark import resolve_and_validate_mcp_target_url

    eng = (engine or "async_stream").strip().lower()
    if eng not in ("async_stream", "jmeter"):
        raise ValueError("engine must be 'async_stream' or 'jmeter'")
    mode = (session_mode or "reuse_session").strip().lower()
    if mode not in ("reuse_session", "new_session_per_request"):
        raise ValueError("session_mode must be 'reuse_session' or 'new_session_per_request'")
    if not _is_finite_number(concurrency) or int(concurrency) < 1 or int(concurrency) > MAX_WORKLOAD_CONCURRENCY:
        raise ValueError(f"concurrency must be between 1 and {MAX_WORKLOAD_CONCURRENCY}")
    if not _is_finite_number(duration_seconds) or float(duration_seconds) <= 0:
        raise ValueError("duration_seconds must be > 0")
    if ramp_up_seconds is not None and not _is_finite_number(ramp_up_seconds):
        raise ValueError("ramp_up_seconds must be a finite number")
    if request_timeout_seconds is not None and not _is_finite_number(request_timeout_seconds):
        raise ValueError("request_timeout_seconds must be a finite number")

    shown = approved_details.get() or {}
    via_ticket = bool(shown.get("via_ticket"))
    clean_calls = _validate_mcp_tool_calls(tool_calls)
    validated_url, resolved_ips = await asyncio.to_thread(
        resolve_and_validate_mcp_target_url, target_url, skip_host_allowlist=via_ticket
    )
    runtime_headers = _resolve_runtime_headers(
        protocol="mcp_streamable_http",
        api_key=api_key,
        api_key_env=api_key_env,
        headers=headers,
    )

    parts = urlsplit(validated_url)
    all_loopback = bool(resolved_ips) and all(ipaddress.ip_address(ip).is_loopback for ip in resolved_ips)
    if parts.scheme.lower() == "http" and not all_loopback and (runtime_headers or bool(parts.query)):
        raise ValueError(
            "Refusing to transmit MCP credentials, custom headers, or URL query parameters "
            "over plain HTTP to a non-loopback address; use HTTPS"
        )
    pid = project_id or "default"

    if eng == "jmeter":
        if runtime_headers:
            raise ValueError(
                "JMeter MCP engine does not pass runtime credentials/headers in-memory; "
                "use engine='async_stream' for authenticated MCP benchmarks"
            )
        if parts.query:
            raise ValueError(
                "JMeter MCP engine cannot forward URL query parameters without persisting them; "
                "use engine='async_stream' for query-bearing MCP endpoints"
            )
        off_allowlist = False
        if via_ticket:
            try:
                await asyncio.to_thread(
                    resolve_and_validate_mcp_target_url, target_url, skip_host_allowlist=False
                )
            except ValueError:
                off_allowlist = True
            if off_allowlist:
                from app.services.execution_lifecycle import active_environment
                from app.services.storage import store
                _, active_env = active_environment(store.get_project(pid))
                if active_env is not None:
                    revealed = active_env.revealed()
                    if revealed.get("headers") or getattr(active_env, "secret_keys", None):
                        raise ValueError(
                            "Refusing to run JMeter MCP benchmark against an off-allowlist target "
                            "while the active project environment defines headers or secrets; "
                            "add the host to the configured policy's allowed_hosts or use engine='async_stream'."
                        )
        plan_info = await generate_mcp_test_plan(
            target_url=validated_url,
            tool_calls=clean_calls,
            concurrency=int(concurrency),
            duration_seconds=max(1, int(duration_seconds)),
            ramp_up_seconds=max(0, int(ramp_up_seconds or 0)),
            session_mode=mode,
            protocol_version=protocol_version,
            project_id=pid,
            _skip_host_allowlist=via_ticket,
        )
        execution = await _submit_jmeter_with_production_confirmation(
            "run_mcp_benchmark",
            plan_info["jmx_path"],
            target_url=validated_url,
            test_plan_id=plan_info["test_plan_id"],
            project_id=pid,
            expected_env_fingerprint=shown.get("env_fingerprint"),
            callback_url=callback_url,
            callback_tag=callback_tag,
            git_context=git_context,
            forbid_environment_credentials=off_allowlist,
        )
        return {
            "execution_id": execution.id,
            "test_plan_id": plan_info["test_plan_id"],
            "status": execution.status.value,
            "engine": "jmeter",
            "session_mode": mode,
            "tool_count": len(clean_calls),
            "note": "JMeter MCP benchmark started in the background. Poll get_execution_status to monitor progress.",
        }

    workload_spec = {
        "workload_kind": "mcp",
        "target_url": validated_url,
        "protocol": "mcp_streamable_http",
        "protocol_version": (protocol_version or "2025-03-26").strip() or "2025-03-26",
        "session_mode": mode,
        "tool_calls": clean_calls,
        "concurrency": int(concurrency),
        "duration_seconds": float(duration_seconds),
        "ramp_up_seconds": max(0.0, float(ramp_up_seconds or 0)),
        "request_timeout_seconds": max(1.0, float(request_timeout_seconds or 30.0)),
    }
    if api_key_env and str(api_key_env).strip():
        workload_spec["api_key_env"] = str(api_key_env).strip()
    execution = await _submit_native_with_production_confirmation(
        "run_mcp_benchmark",
        workload_spec,
        target_url=validated_url,
        engine="async_stream",
        project_id=pid,
        runtime_headers=runtime_headers,
        runtime_target_url=validated_url,
        expected_env_fingerprint=shown.get("env_fingerprint"),
        approved_by_ticket=via_ticket,
        callback_url=callback_url,
        callback_tag=callback_tag,
        git_context=git_context,
    )
    return {
        "execution_id": execution.id,
        "test_plan_id": execution.test_plan_id,
        "status": execution.status.value,
        "engine": "async_stream",
        "session_mode": mode,
        "tool_count": len(clean_calls),
        "note": (
            "MCP Streamable-HTTP benchmark started in the background. Poll get_execution_status at measured intervals, "
            "then call get_execution_evidence and verify_report_claims once completed."
        ),
    }


_MCP_TOOL_CALL_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "MCP tool name to invoke via tools/call"},
            "arguments": {"type": "object", "description": "JSON arguments object passed to the tool"},
            "weight": {"type": "integer", "minimum": 1, "maximum": 20, "default": 1},
        },
        "required": ["name"],
    },
    "minItems": 1,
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
                "include_usage": {"type": "boolean", "default": True, "description": "Request stream_options.include_usage=true for OpenAI-compatible SSE (set False if gateway rejects stream_options)"},
                "extra_body": {"type": "object", "description": "Optional extra JSON fields merged into the LLM request body (e.g. max_completion_tokens, reasoning_effort, temperature)"},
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
    Tool(
        name="inspect_mcp_server",
        description=(
            "Read-only discovery of a Streamable-HTTP MCP server. Executes initialize -> notifications/initialized -> "
            "tools/list and returns discovered tools, input schemas, and skeleton argument templates without calling any tool."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target_url": {"type": "string", "description": "Full http(s) MCP Streamable-HTTP endpoint URL (e.g. http://127.0.0.1:8080/mcp)"},
                "api_key": {"type": "string", "description": "Optional API key (kept in memory only)"},
                "api_key_env": {"type": "string", "description": "Preferred: BENCH_* environment variable name holding the API key"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional extra HTTP headers (kept in memory only)"},
                "timeout_seconds": {"type": "number", "minimum": 1, "default": 15},
                "include_schemas": {"type": "boolean", "default": False, "description": "Include full JSON inputSchema per tool (default False to keep payload compact)"},
                "max_tools": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50, "description": "Maximum number of tools to return"},
            },
            "required": ["target_url"],
        },
        handler=inspect_mcp_server,
        risk="read",
    ),
    Tool(
        name="generate_mcp_test_plan",
        description=(
            "Generate a zero-Groovy, jmx_lint-clean JMeter JMX test plan for an MCP Streamable-HTTP server "
            "returning application/json responses (with JSON-RPC 2.0 session initialization, Mcp-Session-Id and "
            "MCP-Protocol-Version handling, and JSONPath envelope/isError assertions). For SSE-streaming or "
            "authenticated remote MCP endpoints, use run_mcp_benchmark with engine='async_stream'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target_url": {"type": "string", "description": "Full http(s) MCP Streamable-HTTP endpoint URL"},
                "tool_calls": _MCP_TOOL_CALL_SCHEMA,
                "concurrency": {"type": "integer", "minimum": 1, "maximum": MAX_WORKLOAD_CONCURRENCY, "default": 5},
                "duration_seconds": {"type": "integer", "minimum": 1, "default": 30},
                "ramp_up_seconds": {"type": "integer", "minimum": 0, "default": 5},
                "session_mode": {"type": "string", "enum": ["reuse_session", "new_session_per_request"], "default": "reuse_session"},
                "protocol_version": {"type": "string", "default": "2025-03-26"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional header names (values parameterized via JMeter properties, never written to disk)"},
                "project_id": {"type": "string", "default": "default"},
                "name": {"type": "string", "description": "Optional human-readable test plan name"},
            },
            "required": ["target_url", "tool_calls"],
        },
        handler=generate_mcp_test_plan,
        risk="write",
    ),
    Tool(
        name="run_mcp_benchmark",
        description=(
            "Run a load test against a Streamable-HTTP MCP server using the zero-Java native async_stream engine (default) "
            "or JMeter. Detects HTTP 200 JSON-RPC error objects and result.isError=true as real failures."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target_url": {"type": "string", "description": "Full http(s) MCP Streamable-HTTP endpoint URL"},
                "tool_calls": _MCP_TOOL_CALL_SCHEMA,
                "engine": {
                    "type": "string",
                    "enum": ["async_stream", "jmeter"],
                    "default": "async_stream",
                    "description": (
                        "Execution engine: 'async_stream' (default, zero-Java, supports JSON and SSE responses plus "
                        "authenticated/query-bearing remote MCP targets) or 'jmeter' (zero-Groovy JMX plan for "
                        "unauthenticated application/json MCP responses only; SSE-streaming servers require 'async_stream')."
                    ),
                },
                "concurrency": {"type": "integer", "minimum": 1, "maximum": MAX_WORKLOAD_CONCURRENCY, "default": 2},
                "duration_seconds": {"type": "integer", "minimum": 1, "default": 30},
                "ramp_up_seconds": {"type": "integer", "minimum": 0, "default": 0},
                "session_mode": {"type": "string", "enum": ["reuse_session", "new_session_per_request"], "default": "reuse_session"},
                "protocol_version": {"type": "string", "default": "2025-03-26"},
                "request_timeout_seconds": {"type": "number", "minimum": 1, "default": 30},
                "api_key": {"type": "string", "description": "Optional API key (kept in memory only, redacted in approval tickets)"},
                "api_key_env": {"type": "string", "description": "Preferred: BENCH_* environment variable name holding the API key"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional extra HTTP headers (kept in memory only)"},
                "project_id": {"type": "string", "default": "default"},
                "callback_url": {"type": "string", "description": "Optional HTTPS webhook URL (must match WEBHOOK_ALLOWED_HOSTS)"},
                "callback_tag": {"type": "string", "description": "Optional correlation tag echoed in callback payload"},
                "git_context": {"type": "object", "description": "Optional Git commit/PR metadata for regression attribution"},
            },
            "required": ["target_url", "tool_calls", "duration_seconds"],
        },
        handler=run_mcp_benchmark,
        risk="execute",
    ),
]
