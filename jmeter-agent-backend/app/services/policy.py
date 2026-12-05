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
from pydantic import BaseModel, Field, ValidationError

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
    auto_approve_tools: list[str] = Field(
        default_factory=lambda: ["execute_test", "start_capacity_search", "update_jmx"]
    )
    require_script_approval: bool = True
    ticket_ttl_seconds: int = Field(default=86400, ge=60, le=604800)


@dataclass
class _PlanContext:
    hosts: list[str] = field(default_factory=list)
    threads: int | None = None
    duration_seconds: int | None = None
    has_unbounded_duration: bool = False
    has_scripts: bool = False
    is_production_env: bool = False
    env_name: str | None = None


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
    return parsed.hostname.lower()


def _extract_hosts(arguments: dict[str, Any], details: dict[str, Any] | None) -> list[str]:
    hosts: list[str] = []
    for key in ("target_url", "base_url", "url", "host", "server_name", "domain"):
        val = arguments.get(key)
        if isinstance(val, str):
            normalized = _normalize_host(val)
            if normalized:
                hosts.append(normalized)
    for key in ("hosts", "target_hosts"):
        vals = arguments.get(key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str):
                    normalized = _normalize_host(item)
                    if normalized:
                        hosts.append(normalized)
    if isinstance(details, dict):
        for key in ("target_host", "host", "base_url", "target_url"):
            val = details.get(key)
            if isinstance(val, str):
                normalized = _normalize_host(val)
                if normalized:
                    hosts.append(normalized)
        for key in ("target_hosts", "hosts"):
            vals = details.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str):
                        normalized = _normalize_host(item)
                        if normalized:
                            hosts.append(normalized)
    return list(dict.fromkeys(hosts))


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


def _extract_jmx_hosts(root: ET.Element) -> list[str]:
    hosts: list[str] = []
    for element in root.iter():
        if element.get("enabled") == "false":
            continue
        domain = _prop_text(element, "HTTPSampler.domain")
        if domain:
            normalized = _normalize_host(domain)
            if normalized:
                hosts.append(normalized)
        path = _prop_text(element, "HTTPSampler.path")
        if "://" in path:
            normalized = _normalize_host(path)
            if normalized:
                hosts.append(normalized)
    return list(dict.fromkeys(hosts))


def _has_unbounded_loop(root: ET.Element) -> bool:
    for group in root.iter("ThreadGroup"):
        if group.get("enabled") == "false":
            continue
        scheduler = _prop_text(group, "ThreadGroup.scheduler").lower()
        if scheduler == "true":
            continue
        for sub in group.iter():
            if sub.get("name") == "LoopController.loops" and (sub.text or "").strip() == "-1":
                return True
            if sub.get("name") == "LoopController.continue_forever" and (sub.text or "").strip().lower() == "true":
                return True
    return False


def resolve_jmx_path(arguments: dict[str, Any]) -> tuple[str | None, Any | None]:
    """Resolve a safe on-disk .jmx path and optional TestPlan object from tool arguments."""
    from app.core.config import safe_path, settings
    from app.services.storage import store

    plan = None
    for key in ("plan_id", "test_plan_id"):
        pid = arguments.get(key)
        if isinstance(pid, str) and pid.strip():
            plan = store.get_test_plan(pid.strip())
            if plan is not None:
                break

    raw_path = arguments.get("jmx_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = plan.jmx_path if plan is not None else None
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, plan

    try:
        resolved = safe_path(raw_path, allowed_dirs=[settings.TEST_PLANS_DIR])
    except (ValueError, OSError):
        return None, plan

    if plan is None:
        target = Path(resolved).resolve()
        plan = next(
            (p for p in store.test_plans.values() if Path(p.jmx_path).resolve() == target),
            None,
        )
    return resolved, plan


def _inspect_plan_context(arguments: dict[str, Any], details: dict[str, Any] | None) -> _PlanContext:
    """Inspect real JMX file, active project environment, scripts, and load parameters."""
    from app.core.config import settings
    from app.services.execution_lifecycle import active_environment
    from app.services.jmeter import environment as jmeter_env
    from app.services.jmeter import jmx_lint, load_variants
    from app.services.jmeter.script_risk import scan as scan_scripts
    from app.services.storage import store

    ctx = _PlanContext(
        hosts=_extract_hosts(arguments, details),
        threads=_extract_int(
            arguments,
            ("threads", "num_threads", "concurrency", "max_threads", "concurrent_users", "start_threads"),
        ),
        duration_seconds=_extract_int(arguments, ("duration", "duration_seconds", "hold_seconds")),
        has_scripts=_has_unapproved_scripts(details),
    )

    resolved_path, plan = resolve_jmx_path(arguments)

    project_id = arguments.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        project_id = plan.project_id if plan is not None else None
    if not project_id and resolved_path:
        try:
            rel = Path(resolved_path).resolve().relative_to(Path(settings.TEST_PLANS_DIR).resolve())
            if len(rel.parts) >= 2 and rel.parts[0] in store.projects:
                project_id = rel.parts[0]
        except ValueError:
            pass

    project = store.get_project(project_id) if isinstance(project_id, str) and project_id else None
    _, active_env = active_environment(project)

    if active_env is not None:
        if active_env.kind == "production":
            ctx.is_production_env = True
            ctx.env_name = active_env.name
        if active_env.base_url:
            env_host = _normalize_host(active_env.base_url)
            if env_host and env_host not in ctx.hosts:
                ctx.hosts.append(env_host)

    if resolved_path and os.path.isfile(resolved_path):
        try:
            raw_content = Path(resolved_path).read_bytes()
        except OSError:
            raw_content = None

        if raw_content is not None:
            effective_content = raw_content
            if active_env is not None:
                other_urls = [
                    env.base_url
                    for env in (project.environments.environments if project and project.environments else [])
                    if env.id != active_env.id and env.base_url
                ]
                try:
                    effective_content, _ = jmeter_env.apply(raw_content, active_env, other_urls)
                except Exception as exc:
                    logger.warning("Failed to apply active environment during policy inspection: %s", exc)

            if scan_scripts(effective_content, os.path.dirname(resolved_path)):
                ctx.has_scripts = True

            try:
                root = ET.fromstring(effective_content)
                for host in _extract_jmx_hosts(root):
                    if host not in ctx.hosts:
                        ctx.hosts.append(host)
                if _has_unbounded_loop(root):
                    ctx.has_unbounded_duration = True
            except ET.ParseError:
                pass

            try:
                jmx_threads = max(
                    load_variants.total_threads(effective_content),
                    sum(group["threads"] for group in jmx_lint.planned_load(effective_content)),
                )
                if jmx_threads > 0:
                    ctx.threads = max(ctx.threads or 0, jmx_threads)
            except Exception:
                pass

            jmx_duration = load_variants.planned_seconds(effective_content)
            if jmx_duration is not None:
                ctx.duration_seconds = max(ctx.duration_seconds or 0, jmx_duration)

    return ctx


def _matches_patterns(host: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(host, pat.strip().lower()) for pat in patterns if isinstance(pat, str) and pat.strip())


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

        ctx = _inspect_plan_context(arguments, details)

        # 2. Denied host blacklist (highest priority deny)
        for host in ctx.hosts:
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

        # 5. Tool allowlist
        if tool_name not in self.config.auto_approve_tools:
            return PolicyDecision(
                action="require_approval",
                reason=f"Tool '{tool_name}' is not in auto_approve_tools",
                matched_rule="tool_not_auto_approved",
            )

        # 6. Thread budget
        if ctx.threads is not None and ctx.threads > self.config.max_threads:
            return PolicyDecision(
                action="require_approval",
                reason=f"Requested threads ({ctx.threads}) exceeds policy max_threads ({self.config.max_threads})",
                matched_rule="threads_exceed_budget",
            )

        # 7. Duration budget (including infinite loop without scheduler)
        if ctx.has_unbounded_duration:
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains an unbounded loop without a finite scheduler duration",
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

        # 8. Target host whitelist (fail-closed when no host can be identified)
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
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        logger.warning("Failed to load policy file %s: %s", policy_path, exc)
        return PolicyEvaluator(None, load_error=f"Invalid policy file: {exc}")
