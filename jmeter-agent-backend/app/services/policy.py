"""Deterministic policy-as-code evaluator for headless and MCP tool execution."""
from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import logging
import os
from pathlib import Path
from typing import Any, Literal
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


def _normalize_host(raw: str) -> str | None:
    text = raw.strip()
    if not text or "${" in text:
        return None
    candidate = text if "://" in text else f"//{text}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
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


def _extract_int(arguments: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    values: list[int] = []
    for key in keys:
        val = arguments.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and val >= 0:
            values.append(int(val))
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


def _extract_jmx_hosts(root: ET.Element) -> tuple[list[str], bool]:
    hosts: list[str] = []
    unresolved = False
    for element in root.iter():
        if element.get("enabled") == "false":
            continue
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


def _inspect_thread_groups(root: ET.Element) -> tuple[int, bool, int | None, bool, int]:
    """Return (total_threads, has_unresolved_threads, max_scheduled_seconds, has_unbounded_duration, enabled_group_count)."""
    total_threads = 0
    has_unresolved_threads = False
    max_scheduled: int | None = None
    has_unbounded_duration = False
    enabled_groups = 0

    for group in root.iter("ThreadGroup"):
        if group.get("enabled") == "false":
            continue
        enabled_groups += 1
        threads_text = _prop_text(group, "ThreadGroup.num_threads")
        if threads_text.isdigit():
            total_threads += int(threads_text)
        else:
            has_unresolved_threads = True

        scheduler = _prop_text(group, "ThreadGroup.scheduler").lower()
        if scheduler == "true":
            duration_text = _prop_text(group, "ThreadGroup.duration")
            delay_text = _prop_text(group, "ThreadGroup.delay") or "0"
            if duration_text.isdigit() and delay_text.isdigit():
                group_seconds = int(delay_text) + int(duration_text)
                max_scheduled = max(max_scheduled or 0, group_seconds)
            else:
                has_unbounded_duration = True
        else:
            for sub in group.iter():
                if sub.get("name") == "LoopController.loops":
                    val = (sub.text or "").strip()
                    if not val.isdigit() or int(val) <= 0:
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
        matched = plan if (plan is not None and Path(plan.jmx_path).expanduser().resolve() == candidate) else next(
            (p for p in store.test_plans.values() if Path(p.jmx_path).expanduser().resolve() == candidate),
            None,
        )
        if matched is not None:
            return str(candidate), matched
        return None, plan

    if plan is None:
        target = Path(resolved).resolve()
        plan = next(
            (p for p in store.test_plans.values() if Path(p.jmx_path).resolve() == target),
            None,
        )
    return resolved, plan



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
    if (not isinstance(project_id, str) or not project_id.strip()) and is_benchmark:
        project_id = "default"
    project = store.get_project(project_id) if isinstance(project_id, str) and project_id else None
    env_id, active_env = active_environment(project)
    if active_env is None:
        if is_benchmark:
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

    if (not isinstance(project_id, str) or not project_id.strip()) and tool_name in ("run_llm_benchmark", "run_mcp_benchmark"):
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
            raw_content = Path(resolved_path).read_bytes()
        except OSError:
            raw_content = None

        if raw_content is not None:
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

            if tool_name == "update_jmx" and isinstance(arguments.get("concurrent_users"), (int, float)):
                req_users = int(arguments["concurrent_users"])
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
        if isinstance(raw_dur, bool) or not isinstance(raw_dur, (int, float)) or raw_dur <= 0:
            ctx.has_unbounded_duration = True
        else:
            ctx.duration_seconds = int(raw_dur)
        raw_conc = arguments.get("concurrency", 2)
        if isinstance(raw_conc, bool) or not isinstance(raw_conc, (int, float)) or raw_conc <= 0:
            ctx.has_unresolved_threads = True
        else:
            ctx.threads = int(raw_conc)
        raw_env = arguments.get("api_key_env")
        if isinstance(raw_env, str) and raw_env.strip():
            ctx.api_key_env = raw_env.strip()

    # start_capacity_search and start_verification_run scale ThreadGroup elements via
    # load_variants.scale_threads(), leaving unscaled SetupThreadGroup/PostThreadGroup intact.
    # Re-inspect the scaled JMX when available so total effective threads include all groups.
    scaled_threads: int | None = None
    if tool_name == "start_capacity_search":
        scaled_threads = _extract_int(arguments, ("start_threads", "step_threads", "max_threads", "threads"))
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


def _matches_patterns(host: str, patterns: list[str]) -> bool:
    norm_host = host.strip().lower().rstrip(".")
    return any(
        fnmatch.fnmatch(norm_host, pat.strip().lower().rstrip("."))
        for pat in patterns
        if isinstance(pat, str) and pat.strip().rstrip(".")
    )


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
        # 1. Fail-closed when no valid policy is loaded
        if self.config is None:
            return PolicyDecision(
                action="require_approval",
                reason=self.load_error or "No valid policy configured; manual approval required",
                matched_rule="policy_unavailable",
            )

        ctx = _inspect_plan_context(tool_name, arguments, details)

        # 2. Denied host blacklist (highest priority deny).
        # Check the plan's own hosts and the hosts traffic will actually use after an
        # environment rewrite. A rewrite to an allowed host must not bypass denied_hosts.
        seen_hosts: set[str] = set()
        for host in (*ctx.source_hosts, *ctx.hosts):
            if host in seen_hosts:
                continue
            seen_hosts.add(host)
            if _matches_patterns(host, self.config.denied_hosts):
                return PolicyDecision(
                    action="deny",
                    reason=f"Target host '{host}' matches denied_hosts policy",
                    matched_rule="denied_host",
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

        # 5b. Distributed engine count cap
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

        # 8. Target host whitelist (fail-closed when any host is unresolved or none identified)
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


def load_policy(path: str | None) -> PolicyEvaluator:
    if not path or not path.strip():
        return PolicyEvaluator(None, load_error="POLICY_FILE is not configured")
    policy_path = Path(path)
    if not policy_path.is_file():
        return PolicyEvaluator(None, load_error=f"Policy file not found: {policy_path}")
    try:
        raw = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            return PolicyEvaluator(None, load_error="Policy file must contain a YAML mapping")
        return PolicyEvaluator(PolicyConfig.model_validate(raw))
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as exc:
        logger.warning("Failed to load policy file %s: %s", policy_path, exc)
        return PolicyEvaluator(None, load_error=f"Invalid policy file: {exc}")
