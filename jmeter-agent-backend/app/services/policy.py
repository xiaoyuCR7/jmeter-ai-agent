"""Deterministic policy-as-code evaluator for headless and MCP tool execution."""
from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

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
        default_factory=lambda: ["execute_test", "trial_run", "start_capacity_search", "update_jmx"]
    )
    require_script_approval: bool = True
    ticket_ttl_seconds: int = Field(default=86400, ge=60, le=604800)


def _normalize_host(raw: str) -> str | None:
    text = raw.strip()
    if not text:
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
    for key in keys:
        val = arguments.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and val >= 0:
            return int(val)
    return None


def _has_unapproved_scripts(details: dict[str, Any] | None) -> bool:
    if not isinstance(details, dict):
        return False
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


def _matches_patterns(host: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(host, pat.strip().lower()) for pat in patterns if isinstance(pat, str) and pat.strip())


class PolicyEvaluator:
    def __init__(self, config: PolicyConfig | None, load_error: str | None = None):
        self.config = config
        self.load_error = load_error

    @property
    def ticket_ttl_seconds(self) -> int:
        return self.config.ticket_ttl_seconds if self.config else 86400

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        details: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        if self.config is None:
            return PolicyDecision(
                action="require_approval",
                reason=self.load_error or "No valid policy configured; manual approval required",
                matched_rule="policy_unavailable",
            )

        hosts = _extract_hosts(arguments, details)
        for host in hosts:
            if _matches_patterns(host, self.config.denied_hosts):
                return PolicyDecision(
                    action="deny",
                    reason=f"Target host '{host}' matches denied_hosts policy",
                    matched_rule="denied_host",
                )

        if self.config.require_script_approval and _has_unapproved_scripts(details):
            return PolicyDecision(
                action="require_approval",
                reason="Test plan contains unapproved Groovy/BeanShell scripts",
                matched_rule="unapproved_script",
            )

        if tool_name not in self.config.auto_approve_tools:
            return PolicyDecision(
                action="require_approval",
                reason=f"Tool '{tool_name}' is not in auto_approve_tools",
                matched_rule="tool_not_auto_approved",
            )

        threads = _extract_int(arguments, ("threads", "num_threads", "concurrency", "max_threads"))
        if threads is not None and threads > self.config.max_threads:
            return PolicyDecision(
                action="require_approval",
                reason=f"Requested threads ({threads}) exceeds policy max_threads ({self.config.max_threads})",
                matched_rule="threads_exceed_budget",
            )

        duration = _extract_int(arguments, ("duration", "duration_seconds", "hold_seconds"))
        if duration is not None and duration > self.config.max_duration_seconds:
            return PolicyDecision(
                action="require_approval",
                reason=f"Requested duration ({duration}s) exceeds policy max_duration_seconds ({self.config.max_duration_seconds}s)",
                matched_rule="duration_exceed_budget",
            )

        if not hosts:
            return PolicyDecision(
                action="require_approval",
                reason="No target host identified for whitelist verification",
                matched_rule="host_not_whitelisted",
            )

        for host in hosts:
            if not _matches_patterns(host, self.config.allowed_hosts):
                return PolicyDecision(
                    action="require_approval",
                    reason=f"Target host '{host}' is not in policy allowed_hosts",
                    matched_rule="host_not_whitelisted",
                )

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
