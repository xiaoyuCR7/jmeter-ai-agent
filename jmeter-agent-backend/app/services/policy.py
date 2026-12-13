"""Deterministic policy-as-code evaluator for headless and MCP tool execution."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fnmatch
import ipaddress
import json
import logging
import math
import os
import stat
from pathlib import Path
import re
from typing import Any, Iterator, Literal
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PolicyDecision:
    action: Literal["auto_approve", "require_approval", "deny"]
    reason: str
    matched_rule: str


class PolicyConfig(BaseModel):
    allowed_hosts: list[str] = Field(default_factory=list)
    denied_hosts: list[str] = Field(default_factory=lambda: ["prod.*", "*.prod.*"])
    max_threads: int = Field(default=500, ge=1)
    max_duration_seconds: int = Field(default=3600, ge=1)
    # Opt-in. Omitting the key, leaving it null, or setting [] auto-approves no tool.
    # A name is eligible for auto_approve only when it is written in the file.
    auto_approve_tools: list[str] = Field(default_factory=list)
    allowed_api_key_envs: list[str] = Field(default_factory=list)
    require_script_approval: bool = True
    ticket_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    deny_windows: list[str] = Field(default_factory=list)

    @field_validator("deny_windows")
    @classmethod
    def _validate_deny_windows(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("deny_windows entries must be non-empty strings")
            _parse_deny_window(item.strip())
            cleaned.append(item.strip())
        return cleaned

    @field_validator("auto_approve_tools", mode="before")
    @classmethod
    def _blank_auto_approve_means_none(cls, value):
        if value is None:
            return []
        return value


@dataclass
class _PlanContext:
    hosts: list[str] = field(default_factory=list)
    has_unresolved_host: bool = False
    threads: int | None = None
    has_unresolved_threads: bool = False
    duration_seconds: int | None = None
    has_unbounded_duration: bool = False
    has_scripts: bool = False
    is_production_env: bool = False
    env_name: str | None = None
    api_key_env: str | None = None
    # Hosts named in the plan file before the active environment rewrites them.
    source_hosts: list[str] = field(default_factory=list)
    distributed_engine_count: int = 0
    has_unknown_thread_group: bool = False
    has_non_http_sampler: bool = False
    plan_oversized: bool = False
    plan_size_limit_bytes: int = 0


def _try_parse_ipv6(text: str) -> str | None:
    try:
        ip_obj = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip_obj, ipaddress.IPv6Address):
        return str(ip_obj).lower()
    return None


def _normalize_host(raw: str) -> str | None:
    text = raw.strip()
    if not text or "${" in text:
        return None
    # Preserve bare IPv6 literals before urlsplit, which would otherwise misparse colons as ports.
    if "://" not in text and "/" not in text:
        bare_v6 = _try_parse_ipv6(text)
        if bare_v6 is not None:
            return bare_v6
    candidate = text if "://" in text else f"//{text}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    v6 = _try_parse_ipv6(host)
    if v6 is not None:
        return v6
    return host or None


def _extract_hosts(arguments: dict[str, Any], details: dict[str, Any] | None) -> tuple[list[str], bool]:
    hosts: list[str] = []
    unresolved = False

    def _consume(raw: str) -> None:
        nonlocal unresolved
        text = raw.strip()
        if not text:
            return
        normalized = _normalize_host(text)
        if normalized:
            hosts.append(normalized)
        else:
            unresolved = True

    for key in ("target_url", "base_url", "url", "host", "server_name", "domain"):
        val = arguments.get(key)
        if isinstance(val, str):
            _consume(val)
    for key in ("hosts", "target_hosts"):
        vals = arguments.get(key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str):
                    _consume(item)
    if isinstance(details, dict):
        for key in ("target_host", "host", "base_url", "target_url"):
            val = details.get(key)
            if isinstance(val, str):
                _consume(val)
        for key in ("target_hosts", "hosts"):
            vals = details.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str):
                        _consume(item)
    return list(dict.fromkeys(hosts)), unresolved


def _is_finite_number(val: Any) -> bool:
    """Return True for non-bool ints (any magnitude) and finite floats without float-overflowing huge ints."""
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    if isinstance(val, float):
        return math.isfinite(val)
    return False


def _ceil_int(val: int | float) -> int:
    return math.ceil(val) if isinstance(val, float) else int(val)


def _extract_int(arguments: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    values: list[int] = []
    for key in keys:
        val = arguments.get(key)
        if _is_finite_number(val) and val >= 0:
            values.append(_ceil_int(val))
    return max(values) if values else None


def _has_unapproved_scripts(details: dict[str, Any] | None) -> bool:
    if not isinstance(details, dict):
        return False
    runs_scripts = details.get("runs_scripts_on_this_machine")
    if isinstance(runs_scripts, list) and len(runs_scripts) > 0:
        return True
    scripts = details.get("scripts")
    if not isinstance(scripts, list):
        return False
    for script in scripts:
        if isinstance(script, dict):
            if script.get("approved") is not True:
                return True
        else:
            return True
    return False


def _prop_text(element: ET.Element, name: str) -> str:
    for child in element:
        if child.get("name") == name:
            return (child.text or "").strip()
    return ""


_WEEKDAY_MAP = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
_DENY_WINDOW_RE = re.compile(
    r"^(?:(?P<days>[A-Za-z,\-]+)\s+)?"
    r"(?P<sh>\d{2}):(?P<sm>\d{2})-(?P<eh>\d{2}):(?P<em>\d{2})"
    r"(?:\s+(?P<tz>UTC|Z|[+-]\d{2}:\d{2}))?$",
    re.IGNORECASE,
)


def _parse_deny_window(spec: str) -> tuple[set[int] | None, int, int, timezone]:
    """Parse a deny_window string like ``09:00-18:00`` or ``Mon-Fri 09:00-18:00 +08:00``."""
    match = _DENY_WINDOW_RE.match(spec.strip())
    if not match:
        raise ValueError(
            f"Invalid deny_window '{spec}': expected '[Days ]HH:MM-HH:MM[ UTC|+HH:MM]'"
        )
    days_raw = match.group("days")
    days: set[int] | None = None
    if days_raw:
        days = set()
        for part in days_raw.split(","):
            part = part.strip().lower()
            if "-" in part:
                start_d, end_d = part.split("-", 1)
                if start_d not in _WEEKDAY_MAP or end_d not in _WEEKDAY_MAP:
                    raise ValueError(f"Invalid weekday range '{part}' in deny_window '{spec}'")
                s_idx, e_idx = _WEEKDAY_MAP[start_d], _WEEKDAY_MAP[end_d]
                idx = s_idx
                while True:
                    days.add(idx)
                    if idx == e_idx:
                        break
                    idx = (idx + 1) % 7
            else:
                if part not in _WEEKDAY_MAP:
                    raise ValueError(f"Invalid weekday '{part}' in deny_window '{spec}'")
                days.add(_WEEKDAY_MAP[part])

    sh, sm = int(match.group("sh")), int(match.group("sm"))
    eh, em = int(match.group("eh")), int(match.group("em"))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise ValueError(f"Invalid time bounds in deny_window '{spec}'")
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        raise ValueError(f"Empty deny_window '{spec}': start and end times are equal")

    tz_raw = (match.group("tz") or "UTC").strip().upper()
    if tz_raw in ("UTC", "Z"):
        tz = timezone.utc
    else:
        sign = 1 if tz_raw[0] == "+" else -1
        tz_h, tz_m = int(tz_raw[1:3]), int(tz_raw[4:6])
        if tz_h > 14 or tz_m > 59:
            raise ValueError(f"Invalid timezone offset '{tz_raw}' in deny_window '{spec}'")
        tz = timezone(timedelta(minutes=sign * (tz_h * 60 + tz_m)))
    return days, start_min, end_min, tz


def _matches_deny_window(windows: list[str], now_utc: datetime | None = None) -> str | None:
    """Return the first deny_window specification matching ``now_utc``, or None."""
    if not windows:
        return None
    current_utc = now_utc or datetime.now(timezone.utc)
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=timezone.utc)
    for spec in windows:
        days, start_min, end_min, tz = _parse_deny_window(spec)
        local_dt = current_utc.astimezone(tz)
        minute_of_day = local_dt.hour * 60 + local_dt.minute
        weekday = local_dt.weekday()
        if start_min < end_min:
            in_time = start_min <= minute_of_day < end_min
            in_day = days is None or weekday in days
            if in_time and in_day:
                return spec
        else:
            # Overnight wrap-around window (e.g., 22:00-06:00).
            if minute_of_day >= start_min:
                if days is None or weekday in days:
                    return spec
            elif minute_of_day < end_min:
                prev_day = (weekday - 1) % 7
                if days is None or prev_day in days:
                    return spec
    return None


_LOCAL_CONTROL_WRITE_TOOLS = frozenset({
    "propose_hypothesis",
    "decide_hypothesis",
    "save_experience",
    "cancel_execution",
    "cancel_capacity_search",
    "promote_execution_to_baseline",
    "save_performance_requirements",
    "create_watch_goal",
    "update_watch_goal_status",
})

_STANDARD_THREAD_GROUPS = frozenset({"ThreadGroup", "SetupThreadGroup", "PostThreadGroup"})
_HTTP_SAMPLER_TAGS = frozenset({"HTTPSamplerProxy", "HTTPSampler", "HTTPSampler2", "AjpSampler"})
_KNOWN_NON_HTTP_SAMPLERS = frozenset(
    {
        "JDBCSampler",
        "TCPSampler",
        "FTPSampler",
        "JMSSampler",
        "SMTPSampler",
        "LDAPSampler",
        "LDAPExtSampler",
        "JavaSampler",
        "JUnitSampler",
        "SystemSampler",
        "MailReaderSampler",
        "BoltSampler",
        "GraphQLHTTPSampler",
    }
)


def _local_tag(tag: str) -> str:
    """Strip XML namespace prefix and package prefix for element classification."""
    if "}" in tag:
        tag = tag.rsplit("}", 1)[-1]
    return tag.rsplit(".", 1)[-1]


def _iter_enabled_elements(element: ET.Element) -> Iterator[ET.Element]:
    """Yield enabled XML elements, propagating ``enabled="false"`` to descendants AND JMeter sibling ``<hashTree>``."""
    if (element.get("enabled") or "").strip().lower() == "false":
        return
    yield element
    children = list(element)
    idx = 0
    while idx < len(children):
        child = children[idx]
        if (child.get("enabled") or "").strip().lower() == "false":
            # In JMX XML, a disabled test element's children live in its immediately following <hashTree> sibling.
            if idx + 1 < len(children) and _local_tag(children[idx + 1].tag) == "hashTree":
                idx += 2
            else:
                idx += 1
            continue
        yield from _iter_enabled_elements(child)
        idx += 1


def _inspect_nonstandard_elements(root: ET.Element) -> tuple[bool, bool]:
    """Return ``(has_unknown_thread_group, has_non_http_sampler)`` across enabled JMX elements."""
    has_unknown_tg = False
    has_non_http = False
    for element in _iter_enabled_elements(root):
        short = _local_tag(element.tag)
        low = short.lower()
        if low.endswith("threadgroup") and short not in _STANDARD_THREAD_GROUPS:
            has_unknown_tg = True
        if short in _KNOWN_NON_HTTP_SAMPLERS:
            has_non_http = True
        elif low.endswith("sampler") and short not in _HTTP_SAMPLER_TAGS:
            # Exclude non-network helpers like TestAction / DebugSampler / DummySampler?
            # Fail-closed on any non-HTTP sampler (including WebSocket/gRPC/MQTT/JDBC/TCP plugins).
            if short not in ("DebugSampler", "DummySampler"):
                has_non_http = True
        elif "websocket" in low and "sampler" in low:
            has_non_http = True
    return has_unknown_tg, has_non_http


def _extract_jmx_hosts(root: ET.Element) -> tuple[list[str], bool]:
    hosts: list[str] = []
    unresolved = False
    for element in _iter_enabled_elements(root):
        domain = _prop_text(element, "HTTPSampler.domain")
        if domain:
            normalized = _normalize_host(domain)
            if normalized:
                hosts.append(normalized)
            else:
                unresolved = True
        path = _prop_text(element, "HTTPSampler.path")
        if "://" in path:
            normalized = _normalize_host(path)
            if normalized:
                hosts.append(normalized)
            else:
                unresolved = True
    return list(dict.fromkeys(hosts)), unresolved


def _parse_nonneg_int(text: str) -> int | None:
    if not text.isascii() or not text.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _inspect_thread_groups(root: ET.Element) -> tuple[int, bool, int | None, bool, int]:
    """Return (total_threads, has_unresolved_threads, max_scheduled_seconds, has_unbounded_duration, enabled_group_count)."""
    total_threads = 0
    has_unresolved_threads = False
    max_scheduled: int | None = None
    has_unbounded_duration = False
    enabled_groups = 0

    for group in _iter_enabled_elements(root):
        tag = _local_tag(group.tag)
        if tag not in _STANDARD_THREAD_GROUPS:
            continue
        if tag == "ThreadGroup":
            enabled_groups += 1
        threads_text = _prop_text(group, "ThreadGroup.num_threads")
        threads_val = _parse_nonneg_int(threads_text)
        if threads_val is not None:
            total_threads += threads_val
        else:
            has_unresolved_threads = True

        scheduler = _prop_text(group, "ThreadGroup.scheduler").lower()
        if scheduler == "true":
            duration_text = _prop_text(group, "ThreadGroup.duration")
            delay_text = _prop_text(group, "ThreadGroup.delay") or "0"
            duration_val = _parse_nonneg_int(duration_text)
            delay_val = _parse_nonneg_int(delay_text)
            if duration_val is not None and duration_val > 0 and delay_val is not None:
                group_seconds = delay_val + duration_val
                max_scheduled = max(max_scheduled or 0, group_seconds)
            else:
                has_unbounded_duration = True
        else:
            for sub in group.iter():
                if sub.get("name") == "LoopController.loops":
                    val = (sub.text or "").strip()
                    loops_val = _parse_nonneg_int(val)
                    if loops_val is None or loops_val <= 0:
                        has_unbounded_duration = True
                if sub.get("name") == "LoopController.continue_forever":
                    val = (sub.text or "").strip().lower()
                    if val != "false":
                        has_unbounded_duration = True

    return total_threads, has_unresolved_threads, max_scheduled, has_unbounded_duration, enabled_groups


def resolve_jmx_path(
    arguments: dict[str, Any],
    details: dict[str, Any] | None = None,
) -> tuple[str | None, Any | None]:
    """Resolve a safe on-disk .jmx path and optional TestPlan object from tool arguments or preview details."""
    from app.core.config import safe_path, settings
    from app.services.storage import store

    plan = None
    sources = (arguments, details) if isinstance(details, dict) else (arguments,)
    for src in sources:
        for key in ("plan_id", "test_plan_id"):
            pid = src.get(key)
            if isinstance(pid, str) and pid.strip():
                plan = store.get_test_plan(pid.strip())
                if plan is not None:
                    break
        if plan is not None:
            break

    raw_path = arguments.get("jmx_path")
    if (not isinstance(raw_path, str) or not raw_path.strip()) and isinstance(details, dict):
        raw_path = details.get("jmx_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = plan.jmx_path if plan is not None else None
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, plan

    allowed_dirs = [settings.TEST_PLANS_DIR, settings.TEST_PLANS_DIR_DEFAULT]
    try:
        resolved = safe_path(raw_path, allowed_dirs=allowed_dirs)
    except (ValueError, OSError):
        # Allow already-registered plans whose path lives outside the default test-plan roots
        # (matches execution_lifecycle._validate_source).
        try:
            candidate = Path(raw_path).expanduser().resolve(strict=True)
        except OSError:
            return None, plan
        def _safe_resolve(path: Any, *, expand: bool = False) -> Path | None:
            if not isinstance(path, str) or not path.strip():
                return None
            try:
                p_obj = Path(path).expanduser() if expand else Path(path)
                return p_obj.resolve()
            except OSError:
                return None

        matched = plan if (plan is not None and _safe_resolve(plan.jmx_path, expand=True) == candidate) else next(
            (p for p in store.test_plans.values() if _safe_resolve(p.jmx_path, expand=True) == candidate),
            None,
        )
        if matched is not None:
            return str(candidate), matched
        return None, plan

    if plan is None:
        def _safe_resolve_plain(path: Any) -> Path | None:
            if not isinstance(path, str) or not path.strip():
                return None
            try:
                return Path(path).resolve()
            except OSError:
                return None

        target = Path(resolved).resolve()
        plan = next(
            (p for p in store.test_plans.values() if _safe_resolve_plain(p.jmx_path) == target),
            None,
        )
    return resolved, plan



_EXECUTION_ENV_TOOLS = frozenset(
    {
        "execute_test",
        "execute_distributed",
        "trial_run_plan",
        "start_capacity_search",
        "start_verification_run",
        "run_llm_benchmark",
        "run_mcp_benchmark",
    }
)


def resolve_active_environment_fingerprint(
    arguments: dict[str, Any],
    details: dict[str, Any] | None = None,
    *,
    tool_name: str | None = None,
) -> dict[str, Any] | None:
    """Return canonical active environment identity (id, kind, base_url) for ticket binding."""
    from app.core.config import settings
    from app.services.execution_lifecycle import active_environment
    from app.services.storage import store

    resolved_path, plan = resolve_jmx_path(arguments, details)
    project_id = arguments.get("project_id")
    if (not isinstance(project_id, str) or not project_id.strip()) and isinstance(details, dict):
        project_id = details.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        project_id = plan.project_id if plan is not None else None
    if not project_id and resolved_path:
        try:
            rel = Path(resolved_path).resolve().relative_to(Path(settings.TEST_PLANS_DIR).resolve())
            if len(rel.parts) >= 2 and rel.parts[0] in store.projects:
                project_id = rel.parts[0]
        except ValueError:
            pass
    is_benchmark = tool_name in ("run_llm_benchmark", "run_mcp_benchmark")
    if (not isinstance(project_id, str) or not project_id.strip()) and (
        is_benchmark or tool_name in ("execute_test", "execute_distributed")
    ):
        project_id = "default"
    project = store.get_project(project_id) if isinstance(project_id, str) and project_id else None
    env_id, active_env = active_environment(project)
    if active_env is None:
        if is_benchmark or tool_name in _EXECUTION_ENV_TOOLS:
            return {"id": None, "kind": "none", "base_url": ""}
        return None
    return {
        "id": env_id,
        "kind": active_env.kind,
        "base_url": active_env.base_url or "",
    }


def _inspect_plan_context(
    tool_name: str,
    arguments: dict[str, Any],
    details: dict[str, Any] | None,
) -> _PlanContext:
    """Inspect real JMX file, active project environment, scripts, and load parameters."""
    from app.core.config import settings
    from app.services.execution_lifecycle import active_environment
    from app.services.jmeter import environment as jmeter_env
    from app.services.jmeter import jmx_lint, load_variants
    from app.services.jmeter.script_risk import scan as scan_scripts
    from app.services.storage import store

    extracted_hosts, arg_unresolved_host = _extract_hosts(arguments, details)
    ctx = _PlanContext(
        hosts=extracted_hosts,
        has_unresolved_host=arg_unresolved_host,
        threads=_extract_int(
            arguments,
            ("threads", "num_threads", "concurrency", "max_threads", "concurrent_users", "start_threads"),
        ),
        duration_seconds=_extract_int(arguments, ("duration", "duration_seconds", "hold_seconds")),
        has_scripts=_has_unapproved_scripts(details),
    )

    resolved_path, plan = resolve_jmx_path(arguments, details)

    project_id = arguments.get("project_id")
    if (not isinstance(project_id, str) or not project_id.strip()) and isinstance(details, dict):
        project_id = details.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        project_id = plan.project_id if plan is not None else None
    if not project_id and resolved_path:
        try:
            rel = Path(resolved_path).resolve().relative_to(Path(settings.TEST_PLANS_DIR).resolve())
            if len(rel.parts) >= 2 and rel.parts[0] in store.projects:
                project_id = rel.parts[0]
        except ValueError:
            pass

    if (not isinstance(project_id, str) or not project_id.strip()) and tool_name in ("run_llm_benchmark", "run_mcp_benchmark", "execute_test", "execute_distributed"):
        project_id = "default"
    project = store.get_project(project_id) if isinstance(project_id, str) and project_id else None
    _, active_env = active_environment(project)

    if active_env is not None:
        if active_env.kind == "production":
            ctx.is_production_env = True
            ctx.env_name = active_env.name
        if active_env.base_url:
            env_host = _normalize_host(active_env.base_url)
            if env_host:
                if env_host not in ctx.hosts:
                    ctx.hosts.append(env_host)
            else:
                ctx.has_unresolved_host = True

    effective_content: bytes | None = None
    if resolved_path and os.path.isfile(resolved_path):
        try:
            _max_plan_bytes = 20 * 1024 * 1024
            with open(resolved_path, "rb") as _fh:
                _data = _fh.read(_max_plan_bytes + 1)
            if len(_data) > _max_plan_bytes:
                raw_content = None
                ctx.plan_oversized = True
                ctx.plan_size_limit_bytes = _max_plan_bytes
                ctx.has_unresolved_host = True
                ctx.has_unresolved_threads = True
            else:
                raw_content = _data
        except OSError:
            raw_content = None

        if raw_content is not None and resolved_path.lower().endswith(".json"):
            try:
                spec = json.loads(raw_content.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                spec = None
            if not isinstance(spec, dict):
                ctx.has_unresolved_host = True
                ctx.has_unresolved_threads = True
            else:
                raw_target = spec.get("target_url")
                if isinstance(raw_target, str) and raw_target.strip():
                    norm_target = _normalize_host(raw_target)
                    if norm_target:
                        if norm_target not in ctx.source_hosts:
                            ctx.source_hosts.append(norm_target)
                        if norm_target not in ctx.hosts:
                            ctx.hosts.append(norm_target)
                    else:
                        ctx.has_unresolved_host = True
                else:
                    ctx.has_unresolved_host = True
                raw_conc = spec.get("concurrency")
                if not _is_finite_number(raw_conc) or raw_conc <= 0:
                    ctx.has_unresolved_threads = True
                else:
                    ctx.threads = max(ctx.threads or 0, _ceil_int(raw_conc))
                raw_dur = spec.get("duration_seconds")
                if not _is_finite_number(raw_dur) or raw_dur <= 0:
                    ctx.has_unbounded_duration = True
                else:
                    ctx.duration_seconds = max(ctx.duration_seconds or 0, _ceil_int(raw_dur))
                raw_env = spec.get("api_key_env")
                if isinstance(raw_env, str) and raw_env.strip() and not ctx.api_key_env:
                    ctx.api_key_env = raw_env.strip()
        elif raw_content is not None:
            # Keep the hosts the file actually names. apply() below may replace them
            # with the active environment, and that must not hide a denied host.
            try:
                source_hosts, source_unresolved = _extract_jmx_hosts(ET.fromstring(raw_content))
            except ET.ParseError:
                source_hosts, source_unresolved = [], True
            for host in source_hosts:
                if host not in ctx.source_hosts:
                    ctx.source_hosts.append(host)
            if source_unresolved:
                ctx.has_unresolved_host = True

            effective_content = raw_content
            if active_env is not None:
                other_urls = [
                    env.base_url
                    for env in (project.environments.environments if project and project.environments else [])
                    if env.id != active_env.id and env.base_url
                ]
                try:
                    effective_content, _ = jmeter_env.apply(raw_content, active_env.model_dump(), other_urls)
                except Exception as exc:
                    logger.warning("Failed to apply active environment during policy inspection: %s", exc)

            if scan_scripts(effective_content, os.path.dirname(resolved_path)):
                ctx.has_scripts = True

            enabled_groups = 1
            try:
                root = ET.fromstring(effective_content)
                jmx_hosts, jmx_unresolved_host = _extract_jmx_hosts(root)
                for host in jmx_hosts:
                    if host not in ctx.hosts:
                        ctx.hosts.append(host)
                if jmx_unresolved_host:
                    ctx.has_unresolved_host = True

                unknown_tg, non_http_sampler = _inspect_nonstandard_elements(root)
                if unknown_tg:
                    ctx.has_unknown_thread_group = True
                    ctx.has_unresolved_threads = True
                    ctx.has_unbounded_duration = True
                if non_http_sampler:
                    ctx.has_non_http_sampler = True
                    ctx.has_unresolved_host = True

                xml_threads, unresolved_threads, max_sched, unbounded_dur, enabled_groups = _inspect_thread_groups(root)
                if unresolved_threads:
                    ctx.has_unresolved_threads = True
                if xml_threads > 0:
                    ctx.threads = max(ctx.threads or 0, xml_threads)
                if unbounded_dur:
                    ctx.has_unbounded_duration = True
                if max_sched is not None:
                    ctx.duration_seconds = max(ctx.duration_seconds or 0, max_sched)
            except ET.ParseError:
                ctx.has_unresolved_host = True
                ctx.has_unresolved_threads = True

            try:
                jmx_threads = max(
                    load_variants.total_threads(effective_content),
                    sum(group["threads"] for group in jmx_lint.planned_load(effective_content)),
                )
                if jmx_threads > 0:
                    ctx.threads = max(ctx.threads or 0, jmx_threads)
            except Exception:
                pass

            raw_cu = arguments.get("concurrent_users")
            if tool_name == "update_jmx" and not isinstance(raw_cu, bool) and isinstance(raw_cu, (int, float)):
                if not _is_finite_number(raw_cu):
                    ctx.has_unresolved_threads = True
                else:
                    req_users = _ceil_int(raw_cu)
                    if req_users >= 0:
                        ctx.threads = max(ctx.threads or 0, req_users * max(1, enabled_groups))

            jmx_duration = load_variants.planned_seconds(effective_content)
            if jmx_duration is not None:
                ctx.duration_seconds = max(ctx.duration_seconds or 0, jmx_duration)

    # trial_run_plan always runs trial_copy() with 1 thread and 1 iteration (no scheduler/timers),
    # while still enforcing host blacklists/whitelists, production env, and script approval checks.
    if tool_name == "trial_run_plan":
        ctx.threads = 1
        ctx.has_unresolved_threads = False
        ctx.duration_seconds = None
        ctx.has_unbounded_duration = False

    # Native streaming/MCP benchmarks must always declare a positive finite duration_seconds
    # (fail-closed so huge iterations cannot bypass max_duration_seconds).
    if tool_name in ("run_llm_benchmark", "run_mcp_benchmark"):
        raw_dur = arguments.get("duration_seconds")
        if not _is_finite_number(raw_dur) or raw_dur <= 0:
            ctx.has_unbounded_duration = True
        else:
            ctx.duration_seconds = _ceil_int(raw_dur)
        raw_conc = arguments.get("concurrency", 2)
        if not _is_finite_number(raw_conc) or raw_conc <= 0:
            ctx.has_unresolved_threads = True
        else:
            ctx.threads = _ceil_int(raw_conc)
        raw_env = arguments.get("api_key_env")
        if isinstance(raw_env, str) and raw_env.strip():
            ctx.api_key_env = raw_env.strip()

    # start_capacity_search and start_verification_run scale ThreadGroup elements via
    # load_variants.scale_threads(), leaving unscaled SetupThreadGroup/PostThreadGroup intact.
    # Re-inspect the scaled JMX when available so total effective threads include all groups.
    scaled_threads: int | None = None
    if tool_name == "start_capacity_search":
        cand_threads = [
            v for v in (
                _extract_int(arguments, ("threads",)),
                _extract_int(arguments, ("max_threads",)),
                _extract_int(arguments, ("start_threads",)),
                _extract_int(arguments, ("step_threads",)),
            )
            if v is not None and v > 0
        ]
        scaled_threads = max(cand_threads) if cand_threads else None
        start_t = _extract_int(arguments, ("start_threads",)) or (scaled_threads or 10)
        max_t = _extract_int(arguments, ("max_threads",)) or max(start_t, scaled_threads or start_t)
        is_native_cap = effective_content is None and bool(resolved_path and resolved_path.lower().endswith(".json"))
        native_step_override = (
            _extract_int(arguments, ("step_duration_seconds", "hold_seconds", "duration_seconds", "duration"))
            if is_native_cap
            else None
        )
        per_step_dur = native_step_override or ctx.duration_seconds or 60
        raw_factor = arguments.get("factor")
        raw_step_threads = arguments.get("step_threads")
        if raw_factor is not None or raw_step_threads is None:
            if isinstance(raw_factor, (int, float)) and not isinstance(raw_factor, bool):
                try:
                    factor_val = float(raw_factor)
                except OverflowError:
                    factor_val = math.inf
            else:
                factor_val = 1.5
            if not math.isfinite(factor_val):
                ctx.has_unbounded_duration = True
                num_steps = 0
            else:
                try:
                    from app.services.experiments import capacity_steps
                    num_steps = len(capacity_steps(start_t, max_t, factor_val))
                except (ValueError, OverflowError):
                    ctx.has_unbounded_duration = True
                    num_steps = 0
        else:
            step_t = int(raw_step_threads) if _is_finite_number(raw_step_threads) else 0
            if step_t <= 0:
                ctx.has_unbounded_duration = True
                num_steps = 0
            else:
                num_steps = 1 if max_t <= start_t else ((max_t - start_t) // step_t + 1)
        if num_steps > 0:
            raw_confirm = arguments.get("confirm_stop", True)
            confirm_runs = 1 if bool(raw_confirm) else 0
            raw_refine = arguments.get("refine_steps", 2)
            if isinstance(raw_refine, bool) or not isinstance(raw_refine, int) or raw_refine < 0:
                refine_runs = 2
            else:
                refine_runs = raw_refine
            executed_runs = _extract_int(arguments, ("executed_runs",)) or 0
            planned_total_runs = max(int(num_steps) + confirm_runs + refine_runs, executed_runs + 1)
            cumulative_duration = int(planned_total_runs) * int(per_step_dur)
            if is_native_cap and native_step_override is not None and native_step_override > 0:
                ctx.duration_seconds = cumulative_duration
                ctx.has_unbounded_duration = False
            else:
                ctx.duration_seconds = max(ctx.duration_seconds or 0, cumulative_duration)
    elif tool_name == "start_verification_run" and isinstance(details, dict):
        scaled_threads = _extract_int(details, ("threads",))

    if scaled_threads is not None and scaled_threads > 0:
        if effective_content is not None:
            try:
                scaled_content = load_variants.scale_threads(effective_content, scaled_threads)
                scaled_root = ET.fromstring(scaled_content)
                xml_threads, unresolved_threads, _, _, _ = _inspect_thread_groups(scaled_root)
                lint_threads = max(
                    load_variants.total_threads(scaled_content),
                    sum(group["threads"] for group in jmx_lint.planned_load(scaled_content)),
                )
                ctx.threads = max(xml_threads, lint_threads, scaled_threads)
                ctx.has_unresolved_threads = unresolved_threads
            except Exception:
                ctx.threads = max(ctx.threads or 0, scaled_threads)
        elif tool_name == "start_capacity_search":
            ctx.threads = scaled_threads
            ctx.has_unresolved_threads = False
        else:
            ctx.threads = max(ctx.threads or 0, scaled_threads)

    if tool_name == "execute_distributed":
        raw_engines = arguments.get("remote_engines")
        engine_list: list[str] = []
        if isinstance(raw_engines, str) and raw_engines.strip():
            engine_list = [e.strip() for e in raw_engines.split(",") if e.strip()]
        else:
            try:
                from app.services.jmeter.distributed_executor import dist_executor

                engine_list = list(dist_executor.get_engines() or [])
            except Exception:
                ctx.has_unresolved_host = True
        ctx.distributed_engine_count = len(engine_list)
        if not engine_list:
            ctx.has_unresolved_host = True
            ctx.has_unresolved_threads = True
        else:
            if ctx.threads is not None:
                ctx.threads = ctx.threads * len(engine_list)
            else:
                ctx.has_unresolved_threads = True
        for engine in engine_list:
            worker_host = _normalize_host(engine)
            if worker_host:
                if worker_host not in ctx.hosts:
                    ctx.hosts.append(worker_host)
            else:
                ctx.has_unresolved_host = True

    return ctx


def _ipv6_match_candidates(host: str) -> tuple[str, ...]:
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        return (host,)
    if not isinstance(ip_obj, ipaddress.IPv6Address):
        return (host,)
    compressed = ip_obj.compressed.lower()
    exploded = ip_obj.exploded.lower()
    unpadded = ":".join(f"{int(part, 16):x}" for part in exploded.split(":"))
    return tuple(dict.fromkeys((compressed, unpadded, exploded)))


def _normalize_pattern(pattern: str) -> str:
    pat = pattern.strip()
    if not pat:
        return ""
    if "://" in pat:
        pat = pat.split("://", 1)[1]
    pat = pat.split("/", 1)[0].strip()
    if pat.startswith("[") and "]" in pat:
        close_idx = pat.index("]")
        inner = pat[1:close_idx]
        rest = pat[close_idx + 1:]
        v6 = _try_parse_ipv6(inner)
        valid_port_rest = not rest or (rest.startswith(":") and (rest[1:].isdigit() or rest[1:] == "*"))
        if v6 is not None and valid_port_rest:
            return v6
        if ":" in inner and valid_port_rest:
            return inner.strip().lower().rstrip(".")
        if ":" in rest:
            head, tail = pat.rsplit(":", 1)
            if tail.isdigit() or tail == "*":
                pat = head
    else:
        bare_v6 = _try_parse_ipv6(pat)
        if bare_v6 is not None:
            return bare_v6
        if pat.count(":") == 1:
            head, tail = pat.rsplit(":", 1)
            if tail.isdigit() or tail == "*":
                pat = head
    return pat.strip().lower().rstrip(".")


def _matches_patterns(host: str, patterns: list[str]) -> bool:
    norm_host = _normalize_host(host) or _normalize_pattern(host)
    if not norm_host:
        return False
    candidates = _ipv6_match_candidates(norm_host)
    for pat in patterns:
        if not isinstance(pat, str):
            continue
        norm_pat = _normalize_pattern(pat)
        if norm_pat and any(fnmatch.fnmatch(cand, norm_pat) for cand in candidates):
            return True
    return False


class PolicyEvaluator:
    def __init__(self, config: PolicyConfig | None, load_error: str | None = None):
        self.config = config
        self.load_error = load_error

    @property
    def ticket_ttl_seconds(self) -> int:
        return self.config.ticket_ttl_seconds if self.config else 86400

    @property
    def require_script_approval(self) -> bool:
        return self.config.require_script_approval if self.config else True

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        details: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        ctx = _inspect_plan_context(tool_name, arguments, details)

        # 1. Denied host blacklist (highest priority deny, enforced even when policy fails to load).
        # Check the plan's own hosts and the hosts traffic will actually use after an
        # environment rewrite. A rewrite to an allowed host must not bypass denied_hosts.
        denied_hosts = self.config.denied_hosts if self.config is not None else PolicyConfig().denied_hosts
        seen_hosts: set[str] = set()
        for host in (*ctx.source_hosts, *ctx.hosts):
            if host in seen_hosts:
                continue
            seen_hosts.add(host)
            if _matches_patterns(host, denied_hosts):
                return PolicyDecision(
                    action="deny",
                    reason=f"Target host '{host}' matches denied_hosts policy",
                    matched_rule="denied_host",
                )

        # 1b. Oversized plans cannot be safely inspected for denied_hosts;
        # hard-deny before ticket creation or consumption.
        if ctx.plan_oversized:
            return PolicyDecision(
                action="deny",
                reason=(
                    f"Test plan exceeds maximum inspectable size limit "
                    f"({ctx.plan_size_limit_bytes} bytes)"
                ),
                matched_rule="plan_exceeds_size_limit",
            )

        # 2. Fail-closed when no valid policy is loaded
        if self.config is None:
            return PolicyDecision(
                action="require_approval",
                reason=self.load_error or "No valid policy configured; manual approval required",
                matched_rule="policy_unavailable",
            )

        # 2b. Maintenance / peak-traffic deny_windows (high-priority deny)
        matched_window = _matches_deny_window(self.config.deny_windows)
        if matched_window:
            return PolicyDecision(
                action="deny",
                reason=f"Execution blocked by policy deny_windows ({matched_window})",
                matched_rule="deny_window",
            )

        # 2c. Distributed engine count cap (hard deny must precede require_approval rules)
        if ctx.distributed_engine_count > 0:
            from app.core.config import settings as _settings
            max_engines = int(getattr(_settings, 'JMETER_DISTRIBUTED_MAX_ENGINES', 4) or 4)
            if ctx.distributed_engine_count > max_engines:
                return PolicyDecision(
                    action='deny',
                    reason=(
                        f'Requested distributed engines ({ctx.distributed_engine_count}) exceeds '
                        f'JMETER_DISTRIBUTED_MAX_ENGINES ({max_engines})'
                    ),
                    matched_rule='distributed_engines_exceed_limit',
                )

        # 3. Active environment marked production always requires explicit approval
        if ctx.is_production_env:
            return PolicyDecision(
                action="require_approval",
                reason=f"Active project environment '{ctx.env_name or 'production'}' is marked as production",
                matched_rule="production_environment",
            )

        # 4. Unapproved Groovy/BeanShell/JSR223 scripts or file access
        if self.config.require_script_approval and ctx.has_scripts:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains unapproved Groovy/BeanShell scripts or file access",
                matched_rule="unapproved_script",
            )

        # 4b. Process-held environment variable credentials require explicit allowlist in policy
        if ctx.api_key_env and ctx.api_key_env not in self.config.allowed_api_key_envs:
            return PolicyDecision(
                action="require_approval",
                reason=f"Environment credential '{ctx.api_key_env}' is not in policy allowed_api_key_envs",
                matched_rule="api_key_env_not_allowed",
            )

        # 5. Tool allowlist
        if tool_name not in self.config.auto_approve_tools:
            return PolicyDecision(
                action="require_approval",
                reason=f"Tool '{tool_name}' is not in auto_approve_tools",
                matched_rule="tool_not_auto_approved",
            )

        # 5c. Fail-closed on unknown/plugin ThreadGroups and non-HTTP samplers
        if ctx.has_unknown_thread_group:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains a plugin or non-standard ThreadGroup whose load cannot be statically bounded",
                matched_rule="unknown_thread_group",
            )
        if ctx.has_non_http_sampler:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains a non-HTTP sampler whose target host cannot be verified against allowed_hosts",
                matched_rule="non_http_sampler",
            )

        # 6. Thread budget (fail-closed on unresolved expressions like ${__P(users,1000)})
        if ctx.has_unresolved_threads:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains unresolved or non-numeric thread count expressions",
                matched_rule="threads_exceed_budget",
            )
        if ctx.threads is not None and ctx.threads > self.config.max_threads:
            return PolicyDecision(
                action="require_approval",
                reason=f"Requested threads ({ctx.threads}) exceeds policy max_threads ({self.config.max_threads})",
                matched_rule="threads_exceed_budget",
            )

        # 7. Duration budget (including infinite loop without scheduler or unresolved duration)
        if ctx.has_unbounded_duration:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains an unbounded loop or unresolved duration without a finite scheduler bound",
                matched_rule="duration_exceed_budget",
            )
        if ctx.duration_seconds is not None and ctx.duration_seconds > self.config.max_duration_seconds:
            return PolicyDecision(
                action="require_approval",
                reason=(
                    f"Requested duration ({ctx.duration_seconds}s) exceeds policy "
                    f"max_duration_seconds ({self.config.max_duration_seconds}s)"
                ),
                matched_rule="duration_exceed_budget",
            )

        # 8. Target host whitelist (traffic/target-bearing tools require allowed_hosts;
        # local control/memory/requirements/monitoring write tools do not emit target traffic).
        is_local_control_tool = tool_name in _LOCAL_CONTROL_WRITE_TOOLS
        if not is_local_control_tool:
            if ctx.has_unresolved_host:
                return PolicyDecision(
                    action="require_approval",
                    reason="Test plan contains an unresolved target host expression that cannot be whitelist-verified",
                    matched_rule="host_not_whitelisted",
                )
            if not ctx.hosts:
                return PolicyDecision(
                    action="require_approval",
                    reason="No target host identified for whitelist verification",
                    matched_rule="host_not_whitelisted",
                )
            for host in ctx.hosts:
                if not _matches_patterns(host, self.config.allowed_hosts):
                    return PolicyDecision(
                        action="require_approval",
                        reason=f"Target host '{host}' is not in policy allowed_hosts",
                        matched_rule="host_not_whitelisted",
                    )

        # 9. All guardrails passed
        return PolicyDecision(
            action="auto_approve",
            reason="Matched policy auto_approve rules within budget and host whitelist",
            matched_rule="policy_allow",
        )


_POLICY_CACHE: dict[str, tuple[int, int, PolicyEvaluator]] = {}


def clear_policy_cache() -> None:
    _POLICY_CACHE.clear()


def load_policy(path: str | None) -> PolicyEvaluator:
    if not path or not path.strip():
        return PolicyEvaluator(None, load_error="POLICY_FILE is not configured")
    policy_path = Path(path)
    max_policy_bytes = 1 * 1024 * 1024
    try:
        with policy_path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return PolicyEvaluator(None, load_error=f"Policy file not found: {policy_path}")
            if st.st_size > max_policy_bytes:
                return PolicyEvaluator(
                    None,
                    load_error=f"Policy file exceeds size limit ({st.st_size} > {max_policy_bytes} bytes)",
                )
            cache_key = str(policy_path.resolve())
            cached = _POLICY_CACHE.get(cache_key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]
            raw_bytes = fh.read(max_policy_bytes + 1)
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, IsADirectoryError)):
            return PolicyEvaluator(None, load_error=f"Policy file not found: {policy_path}")
        logger.warning("Failed to read policy file %s: %s", policy_path, exc)
        return PolicyEvaluator(None, load_error=f"Invalid policy file: {exc}")
    if len(raw_bytes) > max_policy_bytes:
        return PolicyEvaluator(
            None,
            load_error=f"Policy file exceeds size limit (>{max_policy_bytes} bytes)",
        )
    try:
        loaded = yaml.safe_load(raw_bytes.decode("utf-8"))
        raw = {} if loaded is None else loaded
        if not isinstance(raw, dict):
            evaluator = PolicyEvaluator(None, load_error="Policy file must contain a YAML mapping")
        else:
            evaluator = PolicyEvaluator(PolicyConfig.model_validate(raw))
    except (UnicodeError, yaml.YAMLError, ValidationError) as exc:
        logger.warning("Failed to load policy file %s: %s", policy_path, exc)
        evaluator = PolicyEvaluator(None, load_error=f"Invalid policy file: {exc}")
    _POLICY_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, evaluator)
    return evaluator
