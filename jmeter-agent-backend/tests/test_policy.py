"""Deterministic policy.yaml evaluator: fail-closed, real JMX & environment inspection, script and budget gates."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.config import settings
from app.models.schemas import (
    APIEndpoint,
    EnvironmentConfig,
    ProjectInfo,
    ProjectEnvironments,
    TestConfig as LoadConfig,
    TestPlanInfo,
)
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.policy import PolicyConfig, load_policy
from app.services.storage import store


def _write_policy(tmp_path: Path, content: str) -> str:
    p = tmp_path / "policy.yaml"
    p.write_text(content, encoding="utf-8")
    return str(p)


def _write_real_jmx(
    plans_dir: Path,
    name: str,
    base_url: str,
    *,
    users: int = 20,
    duration: int = 60,
    inject_script: bool = False,
    unbounded_loop: bool = False,
) -> Path:
    xml_text = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name="health", method="GET", path="/api/health")],
        LoadConfig(test_type="baseline", concurrent_users=users, duration_seconds=duration),
        base_url,
    )
    if inject_script:
        script_xml = (
            '<JSR223PreProcessor guiclass="TestBeanGUI" testclass="JSR223PreProcessor" '
            'testname="Groovy Signer" enabled="true">'
            '<stringProp name="scriptLanguage">groovy</stringProp>'
            '<stringProp name="script">vars.put("sig", "ok")</stringProp>'
            '</JSR223PreProcessor><hashTree/>'
        )
        xml_text = xml_text.replace("</hashTree>\n  </hashTree>", f"{script_xml}</hashTree>\n  </hashTree>", 1)
    if unbounded_loop:
        xml_text = xml_text.replace(
            '<boolProp name="ThreadGroup.scheduler">true</boolProp>',
            '<boolProp name="ThreadGroup.scheduler">false</boolProp>',
        )
        xml_text = xml_text.replace(
            '<stringProp name="LoopController.loops">1</stringProp>',
            '<stringProp name="LoopController.loops">-1</stringProp>',
        )
        xml_text = xml_text.replace(
            '<intProp name="LoopController.loops">-1</intProp>',
            '<stringProp name="LoopController.loops">-1</stringProp>',
        )
    jmx_path = plans_dir / name
    jmx_path.parent.mkdir(parents=True, exist_ok=True)
    jmx_path.write_text(xml_text, encoding="utf-8")
    return jmx_path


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
        details={"runs_scripts_on_this_machine": [{"kind": "JSR223PreProcessor", "name": "Groovy"}]},
    )
    assert decision.action == "require_approval"
    assert decision.matched_rule == "unapproved_script"


def test_omitted_and_empty_auto_approve_tools_approve_no_tool(tmp_path):
    """Omitting the key, a null value, and [] all mean no tool is auto-approved."""
    omitted = tmp_path / "omitted.yaml"
    omitted.write_text(
        "allowed_hosts:\n  - '*'\nmax_threads: 100\nmax_duration_seconds: 600\n",
        encoding="utf-8",
    )
    omitted_decision = load_policy(str(omitted)).evaluate(
        "execute_test",
        {"target_url": "https://staging.example.com", "threads": 1, "duration": 10},
    )
    assert omitted_decision.action == "require_approval"
    assert omitted_decision.matched_rule == "tool_not_auto_approved"
    assert PolicyConfig().auto_approve_tools == []

    blank = tmp_path / "blank.yaml"
    blank.write_text("allowed_hosts:\n  - '*'\nauto_approve_tools:\n", encoding="utf-8")
    blank_evaluator = load_policy(str(blank))
    assert blank_evaluator.config is not None
    assert blank_evaluator.config.auto_approve_tools == []
    blank_decision = blank_evaluator.evaluate(
        "trial_run_plan",
        {"target_url": "https://staging.example.com", "threads": 1, "duration": 10},
    )
    assert blank_decision.action == "require_approval"
    assert blank_decision.matched_rule == "tool_not_auto_approved"

    empty = tmp_path / "empty.yaml"
    empty.write_text("allowed_hosts:\n  - '*'\nauto_approve_tools: []\n", encoding="utf-8")
    empty_decision = load_policy(str(empty)).evaluate(
        "execute_test",
        {"target_url": "https://staging.example.com", "threads": 1, "duration": 10},
    )
    assert empty_decision.action == "require_approval"
    assert empty_decision.matched_rule == "tool_not_auto_approved"

    explicit = tmp_path / "explicit.yaml"
    explicit.write_text(
        "allowed_hosts:\n  - '*'\nauto_approve_tools:\n  - execute_test\n",
        encoding="utf-8",
    )
    explicit_decision = load_policy(str(explicit)).evaluate(
        "execute_test",
        {"target_url": "https://staging.example.com", "threads": 1, "duration": 10},
    )
    assert explicit_decision.action == "auto_approve"


def test_environment_rewrite_cannot_hide_a_denied_host(tmp_path, monkeypatch):
    """A plan that names a denied host stays denied when the active environment rewrites that host."""
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))
    policy_path = _write_policy(tmp_path, """
allowed_hosts:
  - "jsonplaceholder.typicode.com"
  - "staging.example.com"
denied_hosts:
  - "prod.*"
max_threads: 500
max_duration_seconds: 3600
auto_approve_tools:
  - execute_test
require_script_approval: true
""")
    evaluator = load_policy(policy_path)
    now = datetime.now(timezone.utc)
    project_id = "proj_rewrite_deny"
    plan_id = "plan_rewrite_deny"
    jmx = _write_real_jmx(plans_dir / project_id, "prod.jmx", "https://prod.example.com", users=10, duration=30)
    store.projects[project_id] = ProjectInfo(
        id=project_id,
        name="Rewrite",
        environments=ProjectEnvironments(
            active_id="env_staging",
            environments=[
                EnvironmentConfig(
                    id="env_staging",
                    name="Staging",
                    base_url="https://jsonplaceholder.typicode.com",
                    kind="testing",
                )
            ],
        ),
        created_at=now,
        updated_at=now,
    )
    store.test_plans[plan_id] = TestPlanInfo(
        id=plan_id,
        project_id=project_id,
        name="Prod plan",
        jmx_path=str(jmx),
        test_config=LoadConfig(test_type="baseline"),
        endpoints_count=1,
        created_at=now,
        updated_at=now,
    )
    allowed_id = "plan_rewrite_allowed"
    allowed_jmx = _write_real_jmx(
        plans_dir / project_id, "other.jmx", "https://api.example.com", users=10, duration=30,
    )
    store.test_plans[allowed_id] = TestPlanInfo(
        id=allowed_id,
        project_id=project_id,
        name="Other plan",
        jmx_path=str(allowed_jmx),
        test_config=LoadConfig(test_type="baseline"),
        endpoints_count=1,
        created_at=now,
        updated_at=now,
    )
    try:
        denied = evaluator.evaluate("execute_test", {"jmx_path": str(jmx), "plan_id": plan_id})
        assert denied.action == "deny", denied.reason
        assert denied.matched_rule == "denied_host"
        assert "prod.example.com" in denied.reason

        # A host that is not denied may still be rewritten onto an allowed environment host.
        allowed = evaluator.evaluate("execute_test", {"jmx_path": str(allowed_jmx), "plan_id": allowed_id})
        assert allowed.action == "auto_approve", allowed.reason
    finally:
        store.projects.pop(project_id, None)
        store.test_plans.pop(plan_id, None)
        store.test_plans.pop(allowed_id, None)


def test_fail_closed_on_missing_or_corrupt_policy_file(tmp_path):
    missing = load_policy(str(tmp_path / "does_not_exist.yaml"))
    assert missing.evaluate("execute_test", {"target_url": "https://staging.local"}).action == "require_approval"

    corrupt = _write_policy(tmp_path, "allowed_hosts: [unclosed")
    assert load_policy(corrupt).evaluate("execute_test", {"target_url": "https://staging.local"}).action == "require_approval"


def test_real_jmx_staging_auto_approves_and_prod_host_denies(tmp_path, monkeypatch):
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    policy_path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
denied_hosts:
  - "prod.*"
max_threads: 500
max_duration_seconds: 3600
auto_approve_tools:
  - execute_test
  - start_capacity_search
  - update_jmx
require_script_approval: true
""")
    evaluator = load_policy(policy_path)

    staging_jmx = _write_real_jmx(plans_dir, "staging_ok.jmx", "https://staging.orders.internal:8443", users=50, duration=120)
    ok_decision = evaluator.evaluate("execute_test", {"jmx_path": str(staging_jmx)})
    assert ok_decision.action == "auto_approve"
    assert ok_decision.matched_rule == "policy_allow"

    prod_jmx = _write_real_jmx(plans_dir, "prod_blocked.jmx", "https://prod.orders.internal", users=10, duration=30)
    deny_decision = evaluator.evaluate("execute_test", {"jmx_path": str(prod_jmx)})
    assert deny_decision.action == "deny"
    assert deny_decision.matched_rule == "denied_host"


def test_real_jmx_budget_unbounded_loop_and_script_detection(tmp_path, monkeypatch):
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    policy_path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
max_threads: 100
max_duration_seconds: 600
auto_approve_tools:
  - execute_test
  - update_jmx
require_script_approval: true
""")
    evaluator = load_policy(policy_path)

    over_threads = _write_real_jmx(plans_dir, "over_threads.jmx", "https://staging.api.local", users=250, duration=60)
    d_threads = evaluator.evaluate("execute_test", {"jmx_path": str(over_threads)})
    assert d_threads.action == "require_approval"
    assert d_threads.matched_rule == "threads_exceed_budget"

    over_duration = _write_real_jmx(plans_dir, "over_duration.jmx", "https://staging.api.local", users=20, duration=900)
    d_dur = evaluator.evaluate("execute_test", {"jmx_path": str(over_duration)})
    assert d_dur.action == "require_approval"
    assert d_dur.matched_rule == "duration_exceed_budget"

    unbounded = _write_real_jmx(plans_dir, "unbounded.jmx", "https://staging.api.local", users=20, duration=60, unbounded_loop=True)
    d_loop = evaluator.evaluate("execute_test", {"jmx_path": str(unbounded)})
    assert d_loop.action == "require_approval"
    assert d_loop.matched_rule == "duration_exceed_budget"

    scripted = _write_real_jmx(plans_dir, "scripted.jmx", "https://staging.api.local", users=20, duration=60, inject_script=True)
    d_script = evaluator.evaluate("execute_test", {"jmx_path": str(scripted)})
    assert d_script.action == "require_approval"
    assert d_script.matched_rule == "unapproved_script"

    # update_jmx concurrent_users exceeding budget must also trigger threads_exceed_budget
    small_jmx = _write_real_jmx(plans_dir, "small.jmx", "https://staging.api.local", users=10, duration=60)
    d_update = evaluator.evaluate("update_jmx", {"jmx_path": str(small_jmx), "concurrent_users": 300})
    assert d_update.action == "require_approval"
    assert d_update.matched_rule == "threads_exceed_budget"


def test_real_jmx_production_environment_and_capacity_search_plan_id(tmp_path, monkeypatch):
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    policy_path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
  - "canary.example.internal"
max_threads: 100
max_duration_seconds: 600
auto_approve_tools:
  - execute_test
  - start_capacity_search
""")
    evaluator = load_policy(policy_path)

    now = datetime.now(timezone.utc)
    prod_proj_id = "proj_policy_prod_env"
    prod_plan_id = "plan_policy_prod_env"
    prod_jmx = _write_real_jmx(plans_dir / prod_proj_id, "canary.jmx", "https://staging.api.local", users=10, duration=60)

    store.projects[prod_proj_id] = ProjectInfo(
        id=prod_proj_id,
        name="ProdEnvProj",
        environments=ProjectEnvironments(
            active_id="env_prod",
            environments=[
                EnvironmentConfig(
                    id="env_prod",
                    name="Production Canary",
                    base_url="https://canary.example.internal",
                    kind="production",
                )
            ],
        ),
        created_at=now,
        updated_at=now,
    )
    store.test_plans[prod_plan_id] = TestPlanInfo(
        id=prod_plan_id,
        project_id=prod_proj_id,
        name="Canary Plan",
        jmx_path=str(prod_jmx),
        test_config=LoadConfig(test_type="baseline"),
        endpoints_count=1,
        created_at=now,
        updated_at=now,
    )

    try:
        # Even though canary.example.internal is whitelisted, active env kind='production' must require approval
        d_prod_env = evaluator.evaluate("execute_test", {"jmx_path": str(prod_jmx)})
        assert d_prod_env.action == "require_approval"
        assert d_prod_env.matched_rule == "production_environment"

        # start_capacity_search passes plan_id (no jmx_path); verify it resolves the real plan & env
        d_cap = evaluator.evaluate("start_capacity_search", {"plan_id": prod_plan_id, "start_threads": 20, "max_threads": 80})
        assert d_cap.action == "require_approval"
        assert d_cap.matched_rule == "production_environment"
    finally:
        store.projects.pop(prod_proj_id, None)
        store.test_plans.pop(prod_plan_id, None)


def test_fail_closed_on_unresolved_host_threads_and_invalid_utf8(tmp_path, monkeypatch):
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    bad_utf8 = tmp_path / "bad_utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    assert load_policy(str(bad_utf8)).evaluate("execute_test", {"target_url": "https://staging.local"}).action == "require_approval"

    policy_path = _write_policy(tmp_path, """
allowed_hosts:
  - "staging.*"
max_threads: 500
max_duration_seconds: 3600
auto_approve_tools:
  - execute_test
""")
    evaluator = load_policy(policy_path)

    # Plan with a whitelisted host PLUS an unresolved ${extra_host} sampler must NOT auto-approve
    base_jmx = _write_real_jmx(plans_dir, "mixed_hosts.jmx", "https://staging.api.local", users=10, duration=60)
    mixed_xml = base_jmx.read_text(encoding="utf-8").replace(
        "</HTTPSamplerProxy>",
        '</HTTPSamplerProxy><HTTPSamplerProxy enabled="true"><stringProp name="HTTPSampler.domain">${extra_host}</stringProp></HTTPSamplerProxy>',
        1,
    )
    base_jmx.write_text(mixed_xml, encoding="utf-8")
    d_host = evaluator.evaluate("execute_test", {"jmx_path": str(base_jmx)})
    assert d_host.action == "require_approval"
    assert d_host.matched_rule == "host_not_whitelisted"

    # Plan with unresolved ${__P(users,1000)} thread count must NOT auto-approve
    var_threads_jmx = _write_real_jmx(plans_dir, "var_threads.jmx", "https://staging.api.local", users=10, duration=60)
    var_xml = var_threads_jmx.read_text(encoding="utf-8").replace(
        '<stringProp name="ThreadGroup.num_threads">10</stringProp>',
        '<stringProp name="ThreadGroup.num_threads">${__P(users,1000)}</stringProp>',
    ).replace(
        '<intProp name="ThreadGroup.num_threads">10</intProp>',
        '<stringProp name="ThreadGroup.num_threads">${__P(users,1000)}</stringProp>',
    )
    var_threads_jmx.write_text(var_xml, encoding="utf-8")
    d_threads = evaluator.evaluate("execute_test", {"jmx_path": str(var_threads_jmx)})
    assert d_threads.action == "require_approval"
    assert d_threads.matched_rule == "threads_exceed_budget"


def test_execute_distributed_checks_remote_worker_hosts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    jmx_path = _write_real_jmx(
        tmp_path,
        "dist.jmx",
        "https://api.staging.internal/health",
        users=20,
        duration=30,
    )
    p = _write_policy(
        tmp_path,
        """
auto_approve_tools:
  - execute_distributed
allowed_hosts:
  - "*.staging.internal"
denied_hosts:
  - "*.prod.internal"
max_threads: 100
max_duration_seconds: 300
""",
    )
    evaluator = load_policy(p)

    # Disallowed remote worker must fail-closed even though JMX target host is allowed.
    d_bad_worker = evaluator.evaluate(
        "execute_distributed",
        {"jmx_path": str(jmx_path), "remote_engines": "evil-worker.external:1099"},
    )
    assert d_bad_worker.action == "require_approval"
    assert "allowed_hosts" in d_bad_worker.reason

    # Allowed remote worker + allowed JMX target host may auto-approve.
    d_good_worker = evaluator.evaluate(
        "execute_distributed",
        {"jmx_path": str(jmx_path), "remote_engines": "worker1.staging.internal:1099"},
    )
    assert d_good_worker.action == "auto_approve"
