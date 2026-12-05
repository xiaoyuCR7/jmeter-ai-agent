"""Deterministic policy.yaml evaluator: fail-closed, host normalization, script and budget gates."""
import pytest

from app.services.policy import PolicyEvaluator, load_policy


def _write_policy(tmp_path, content: str) -> str:
    p = tmp_path / "policy.yaml"
    p.write_text(content, encoding="utf-8")
    return str(p)


def test_auto_approve_whitelisted_staging_within_budget(tmp_path):
    path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
  - "*.test.internal"
denied_hosts:
  - "prod.*"
max_threads: 500
max_duration_seconds: 3600
auto_approve_tools:
  - execute_test
require_script_approval: true
""")
    evaluator = load_policy(path)
    decision = evaluator.evaluate(
        "execute_test",
        {"target_url": "https://staging.orders.internal:8443/api/v1/orders", "threads": 100, "duration": 600},
        details={"scripts": []},
    )
    assert decision.action == "auto_approve"


def test_deny_production_host_case_and_port_insensitive(tmp_path):
    path = _write_policy(tmp_path, """
allowed_hosts:
  - "*"
denied_hosts:
  - "prod.*"
  - "*.prod.internal"
auto_approve_tools:
  - execute_test
""")
    evaluator = load_policy(path)
    decision = evaluator.evaluate(
        "execute_test",
        {"base_url": "https://PROD.example.com:443/checkout", "threads": 10, "duration": 30},
    )
    assert decision.action == "deny"
    assert decision.matched_rule == "denied_host"


def test_downgrade_to_require_approval_when_unapproved_script_present(tmp_path):
    path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
max_threads: 500
max_duration_seconds: 3600
auto_approve_tools:
  - execute_test
require_script_approval: true
""")
    evaluator = load_policy(path)
    decision = evaluator.evaluate(
        "execute_test",
        {"target_url": "https://staging.api.local/ping", "threads": 10, "duration": 60},
        details={"scripts": [{"name": "JSR223 PreProcessor", "sha256": "abc123", "approved": False}]},
    )
    assert decision.action == "require_approval"
    assert decision.matched_rule == "unapproved_script"


def test_budget_exceeded_requires_approval(tmp_path):
    path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
max_threads: 200
max_duration_seconds: 600
auto_approve_tools:
  - execute_test
""")
    evaluator = load_policy(path)
    decision = evaluator.evaluate(
        "execute_test",
        {"target_url": "https://staging.api.local/ping", "threads": 500, "duration": 60},
    )
    assert decision.action == "require_approval"
    assert decision.matched_rule == "threads_exceed_budget"


def test_fail_closed_on_missing_or_corrupt_policy_file(tmp_path):
    missing = load_policy(str(tmp_path / "does_not_exist.yaml"))
    assert missing.evaluate("execute_test", {"target_url": "https://staging.local"}).action == "require_approval"

    corrupt = _write_policy(tmp_path, "allowed_hosts: [unclosed")
    assert load_policy(corrupt).evaluate("execute_test", {"target_url": "https://staging.local"}).action == "require_approval"
