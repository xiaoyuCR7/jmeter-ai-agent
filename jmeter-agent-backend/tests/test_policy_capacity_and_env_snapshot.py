"""Tests for PR-C: per-step capacity-search policy re-evaluation and environment snapshot TOCTOU guard."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.schemas import (
    EnvironmentConfig,
    ProjectEnvironments,
    ProjectInfo,
    TestConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
    TestSummary,
)
from app.services import experiments, trial_run
from app.services.ai.agent.tool_registry import ToolRegistry
from app.services.ai.agent.tools.jmeter import jmeter_tools
from app.services.confirmations import ConfirmationOutcome, confirmations
from app.services.execution_lifecycle import execution_lifecycle
from app.services.storage import store


MINIMAL_JMX = """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan testname="Test Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="Users" enabled="true">
        <stringProp name="ThreadGroup.num_threads">10</stringProp>
        <stringProp name="ThreadGroup.ramp_time">1</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">30</stringProp>
        <stringProp name="ThreadGroup.delay">0</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController">
          <boolProp name="LoopController.continue_forever">false</boolProp>
          <stringProp name="LoopController.loops">1</stringProp>
        </elementProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="GET /health" enabled="true">
          <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
          <stringProp name="HTTPSampler.path">/health</stringProp>
          <stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""


def _setup_project_and_plan(tmp_path: Path, monkeypatch, *, active_kind: str = "staging", base_url: str = "https://staging.example.com"):
    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "test_plans"))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    plans_dir = Path(settings.TEST_PLANS_DIR) / "proj_c"
    plans_dir.mkdir(parents=True, exist_ok=True)
    Path(settings.REPORTS_DIR).mkdir(parents=True, exist_ok=True)

    jmx_file = plans_dir / "plan_c.jmx"
    jmx_file.write_text(MINIMAL_JMX, encoding="utf-8")

    staging_env = EnvironmentConfig(
        id="env_staging",
        name="Staging",
        kind="staging",
        base_url="https://staging.example.com",
    )
    prod_env = EnvironmentConfig(
        id="env_prod",
        name="Production",
        kind="production",
        base_url="https://prod.example.com",
    )
    active_id = "env_prod" if active_kind == "production" else "env_staging"
    if active_kind == "staging" and base_url != "https://staging.example.com":
        staging_env.base_url = base_url

    project = ProjectInfo(
        id="proj_c",
        name="Project C",
        environments=ProjectEnvironments(
            environments=[staging_env, prod_env],
            active_id=active_id,
        ),
    )
    plan = TestPlanInfo(
        id="plan_c",
        project_id="proj_c",
        name="Plan C",
        jmx_path=str(jmx_file),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="concurrency"),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.projects, "proj_c", project)
    monkeypatch.setitem(store.test_plans, "plan_c", plan)
    return project, plan, jmx_file


def _write_policy(tmp_path: Path, *, max_threads: int = 100, denied_hosts: list[str] | None = None, allowed_hosts: list[str] | None = None) -> Path:
    policy_path = tmp_path / "policy.yaml"
    denied = denied_hosts if denied_hosts is not None else ["prod.*", "*.prod.*"]
    allowed = allowed_hosts if allowed_hosts is not None else ["staging.example.com"]
    lines = [
        f"max_threads: {max_threads}",
        "max_duration_seconds: 3600",
        "require_script_approval: true",
        "auto_approve_tools:",
        "  - execute_test",
        "  - start_capacity_search",
        "  - trial_run_plan",
        "allowed_hosts:",
        *[f"  - \"{h}\"" for h in allowed],
        "denied_hosts:",
        *[f"  - \"{h}\"" for h in denied],
    ]
    policy_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return policy_path


@pytest.mark.asyncio
async def test_capacity_search_re_evaluates_policy_per_step_and_stops_on_budget_drop(tmp_path, monkeypatch):
    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=100)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))
    monkeypatch.setattr(settings, "AUTO_ANALYSIS_ENABLED", False)

    executed_threads: list[int] = []
    prepared_map: dict[str, TestExecutionInfo] = {}

    async def fake_prepare(jmx_path, execution_id="", *, test_plan_id=None, threads=None, **kwargs):
        eid = f"exec_{len(prepared_map)}"
        info = TestExecutionInfo(
            id=eid,
            project_id=plan.project_id,
            test_plan_id=plan.id,
            status=TestExecutionStatus.PENDING,
            jmx_path=jmx_path,
            source_jmx_path=jmx_path,
            report_dir=str(tmp_path / "reports" / eid),
            log_path=str(tmp_path / "reports" / eid / "jmeter.log"),
        )
        prepared_map[eid] = info
        info._threads = threads  # type: ignore[attr-defined]
        return info

    def fake_submit_prepared(prepared, **kwargs):
        executed_threads.append(prepared._threads)  # type: ignore[attr-defined]

    async def fake_wait(eid):
        info = prepared_map[eid]
        threads = info._threads  # type: ignore[attr-defined]
        # After step 0 (10 threads) completes, tighten policy max_threads to 15 before step 1 (20 threads)
        if threads == 10:
            _write_policy(tmp_path, max_threads=15)
        info.status = TestExecutionStatus.COMPLETED
        info.summary = TestSummary(
            total_requests=100,
            error_count=0,
            error_rate=0.0,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            throughput=float(threads * 5),
            percentiles={"p95": 80.0},
            received_bytes_per_sec=1024.0,
            sent_bytes_per_sec=512.0,
        )
        return info

    monkeypatch.setattr(execution_lifecycle, "prepare", fake_prepare)
    monkeypatch.setattr(execution_lifecycle, "submit_prepared", fake_submit_prepared)
    monkeypatch.setattr(execution_lifecycle, "wait", fake_wait)

    async def fake_req_verdict(_exec):
        return "pass"

    monkeypatch.setattr(experiments, "requirement_verdict", fake_req_verdict)
    monkeypatch.setattr("app.services.evidence.load_generator_saturated", lambda _exec: False)

    search = await experiments.start_capacity_search(
        plan.id,
        start_threads=10,
        max_threads=40,
        factor=2.0,
        confirm_stop=False,
        refine_steps=0,
    )
    task = experiments._running.get(search.id)
    if task is not None:
        await task

    loaded = experiments.load_search(search.id)
    assert loaded is not None
    assert executed_threads == [10]
    assert loaded.status == "finished"
    assert loaded.capacity_threads == 10
    assert loaded.steps[0].status == "passed"
    assert loaded.steps[1].status == "stopped"
    assert "Policy blocked step (20 threads)" in loaded.steps[1].note
    assert "Policy blocked step (20 threads)" in loaded.stop_reason
    assert loaded.steps[2].status == "skipped"


@pytest.mark.asyncio
async def test_capacity_search_ticket_approved_still_blocks_denied_host_mid_search(tmp_path, monkeypatch):
    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    # Policy max_threads=20, but search is ticket-approved up to 40
    policy_path = _write_policy(tmp_path, max_threads=20)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))
    monkeypatch.setattr(settings, "AUTO_ANALYSIS_ENABLED", False)

    executed_threads: list[int] = []
    prepared_map: dict[str, TestExecutionInfo] = {}

    async def fake_prepare(jmx_path, execution_id="", *, test_plan_id=None, threads=None, **kwargs):
        eid = f"exec_t_{len(prepared_map)}"
        info = TestExecutionInfo(
            id=eid,
            project_id=plan.project_id,
            test_plan_id=plan.id,
            status=TestExecutionStatus.PENDING,
            jmx_path=jmx_path,
            source_jmx_path=jmx_path,
            report_dir=str(tmp_path / "reports" / eid),
            log_path=str(tmp_path / "reports" / eid / "jmeter.log"),
        )
        prepared_map[eid] = info
        info._threads = threads  # type: ignore[attr-defined]
        return info

    def fake_submit_prepared(prepared, **kwargs):
        executed_threads.append(prepared._threads)  # type: ignore[attr-defined]

    async def fake_wait(eid):
        info = prepared_map[eid]
        threads = info._threads  # type: ignore[attr-defined]
        # Step 0 (20) passes, step 1 (30 > policy 20, allowed by ticket 40) passes,
        # then target host is added to denied_hosts before step 2 (40).
        if threads == 30:
            _write_policy(tmp_path, max_threads=20, denied_hosts=["staging.example.com"])
        info.status = TestExecutionStatus.COMPLETED
        info.summary = TestSummary(
            total_requests=100,
            error_count=0,
            error_rate=0.0,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            throughput=float(threads * 5),
            percentiles={"p95": 80.0},
            received_bytes_per_sec=1024.0,
            sent_bytes_per_sec=512.0,
        )
        return info

    monkeypatch.setattr(execution_lifecycle, "prepare", fake_prepare)
    monkeypatch.setattr(execution_lifecycle, "submit_prepared", fake_submit_prepared)
    monkeypatch.setattr(execution_lifecycle, "wait", fake_wait)

    async def fake_req_verdict(_exec):
        return "pass"

    monkeypatch.setattr(experiments, "requirement_verdict", fake_req_verdict)
    monkeypatch.setattr("app.services.evidence.load_generator_saturated", lambda _exec: False)

    search = await experiments.start_capacity_search(
        plan.id,
        start_threads=20,
        max_threads=40,
        factor=1.5,
        confirm_stop=False,
        refine_steps=0,
        via_ticket=True,
        approved_max_threads=40,
    )
    task = experiments._running.get(search.id)
    if task is not None:
        await task

    loaded = experiments.load_search(search.id)
    assert loaded is not None
    assert executed_threads == [20, 30]
    assert loaded.status == "finished"
    assert loaded.capacity_threads == 30
    assert loaded.steps[2].status == "stopped"
    assert "Policy denied step (40 threads)" in loaded.steps[2].note
    assert "denied_hosts" in loaded.stop_reason


def test_check_step_policy_enforces_approved_max_threads(tmp_path, monkeypatch):
    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=50)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    assert experiments._check_step_policy(plan, 80, via_ticket=True, approved_max_threads=100) is None
    err = experiments._check_step_policy(plan, 120, via_ticket=True, approved_max_threads=100)
    assert err is not None
    assert "exceeds ticket-approved max_threads (100)" in err


@pytest.mark.asyncio
async def test_execution_lifecycle_prepare_rejects_env_fingerprint_drift(tmp_path, monkeypatch):
    project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="staging")
    monkeypatch.setattr(settings, "JMETER_EXECUTION_MODE", "local")

    # Avoid real DB persistence during unit test
    async def fake_get_exec(_eid):
        return None

    async def fake_get_plan(_pid):
        return plan.model_dump()

    async def fake_register_plan(p):
        return p

    monkeypatch.setattr("app.services.execution_lifecycle.db_store.get_execution", fake_get_exec)
    monkeypatch.setattr("app.services.execution_lifecycle.db_store.get_test_plan", fake_get_plan)
    monkeypatch.setattr(execution_lifecycle, "register_plan", fake_register_plan)

    expected_staging_fp = {
        "id": "env_staging",
        "kind": "staging",
        "base_url": "https://staging.example.com",
    }

    # Switch active environment to production after approval (TOCTOU drift)
    project.environments.active_id = "env_prod"

    with pytest.raises(ValueError, match="Active project environment changed after approval"):
        await execution_lifecycle.prepare(
            str(jmx_file),
            test_plan_id=plan.id,
            expected_env_fingerprint=expected_staging_fp,
        )


@pytest.mark.asyncio
async def test_prepare_records_hosts_from_the_bytes_it_read(tmp_path, monkeypatch):
    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="staging")
    jmx_file.write_text(MINIMAL_JMX.replace("staging.example.com", "prod.example.com"), encoding="utf-8")
    monkeypatch.setattr(settings, "JMETER_EXECUTION_MODE", "local")

    async def fake_get_exec(_eid):
        return None

    async def fake_get_plan(_pid):
        return plan.model_dump()

    async def fake_register_plan(p):
        return p

    async def fake_persist(execution, create=False):
        return execution

    from app.services import execution_lifecycle as el_mod
    monkeypatch.setattr(el_mod.db_store, "get_execution", fake_get_exec)
    monkeypatch.setattr(el_mod.db_store, "get_test_plan", fake_get_plan)
    monkeypatch.setattr(el_mod.execution_lifecycle, "register_plan", fake_register_plan)
    monkeypatch.setattr(el_mod, "persist_execution", fake_persist)

    prepared = await el_mod.execution_lifecycle.prepare(str(jmx_file), test_plan_id=plan.id)
    assert prepared.context_snapshot["policy_source_hosts"] == ["prod.example.com"]
    jmx_file.write_text(MINIMAL_JMX.replace("staging.example.com", "other.example.com"), encoding="utf-8")
    assert prepared.context_snapshot["policy_source_hosts"] == ["prod.example.com"]


@pytest.mark.asyncio
async def test_trial_run_rejects_env_fingerprint_drift(tmp_path, monkeypatch):
    project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="staging")
    monkeypatch.setattr(settings, "JMETER_EXECUTION_MODE", "local")

    expected_staging_fp = {
        "id": "env_staging",
        "kind": "staging",
        "base_url": "https://staging.example.com",
    }
    # Drift: change active environment base_url after approval
    project.environments.environments[0].base_url = "https://other.example.com"

    with pytest.raises(ValueError, match="Active project environment changed after approval"):
        await trial_run.run(plan, expected_env_fingerprint=expected_staging_fp)


@pytest.mark.asyncio
async def test_tool_registry_binds_env_fingerprint_and_scopes_production_approval(tmp_path, monkeypatch):
    project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="staging")
    policy_path = _write_policy(tmp_path, max_threads=100)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))
    monkeypatch.setattr(settings, "JMETER_EXECUTION_MODE", "local")

    registry = ToolRegistry(source="mcp")
    registry.register_many(jmeter_tools)

    captured_kwargs: dict = {}

    async def fake_submit(jmx_path, execution_id="", **kwargs):
        captured_kwargs.update(kwargs)
        # Simulate TOCTOU drift right before execution_lifecycle.prepare checks live env
        project.environments.active_id = "env_prod"
        env_id, active = ("env_prod", project.environments.environments[1])
        live_fp = {"id": env_id, "kind": active.kind, "base_url": active.base_url}
        if kwargs.get("expected_env_fingerprint") != live_fp:
            raise ValueError("Active project environment changed after approval; re-approval is required.")
        return SimpleNamespace(id="e1", test_plan_id=plan.id, status=TestExecutionStatus.PENDING)

    monkeypatch.setattr(execution_lifecycle, "submit", fake_submit)

    result = await registry.execute("execute_test", {"jmx_path": str(jmx_file)})
    assert not result.success
    assert "Active project environment changed after approval" in (result.error or "")
    assert captured_kwargs["expected_env_fingerprint"] == {
        "id": "env_staging",
        "kind": "staging",
        "base_url": "https://staging.example.com",
    }

    # Verify via_ticket on staging does NOT grant production_approved
    async def fake_ask_ticket(tool_name, args, details, approval_ticket_id=None):
        return ConfirmationOutcome(
            status="approved",
            ticket_id="t1",
            via_ticket=True,
            env_fingerprint={"id": "env_staging", "kind": "staging", "base_url": "https://staging.example.com"},
        )

    monkeypatch.setattr(confirmations, "ask_with_policy", fake_ask_ticket)
    project.environments.active_id = "env_prod"

    async def fake_trial_run(plan_obj, **kwargs):
        # Verify production_approved was NOT granted by a staging ticket and env_fingerprint mismatch triggers
        assert kwargs.get("confirm_production") is not True
        assert kwargs.get("expected_env_fingerprint") == {
            "id": "env_staging",
            "kind": "staging",
            "base_url": "https://staging.example.com",
        }
        raise ValueError("Active project environment changed after approval; re-approval is required.")

    monkeypatch.setattr(trial_run, "run", fake_trial_run)
    res2 = await registry.execute("trial_run_plan", {"plan_id": plan.id}, approval_ticket_id="t1")
    assert not res2.success
    assert "Active project environment changed after approval" in (res2.error or "")


def test_capacity_step_policy_uses_scaled_step_threads_not_saved_plan_threads(tmp_path, monkeypatch):
    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    # Saved plan has 100 threads, policy budget drops to 50, scaled step is 20 -> must pass
    jmx_file.write_text(MINIMAL_JMX.replace(">10<", ">100<"), encoding="utf-8")
    policy_path = _write_policy(tmp_path, max_threads=50)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    assert experiments._check_step_policy(plan, 20, via_ticket=False) is None
    err = experiments._check_step_policy(plan, 60, via_ticket=False)
    assert err is not None
    assert "Policy blocked step (60 threads)" in err


def test_resolve_jmx_path_and_env_fingerprint_for_registered_plan_outside_root(tmp_path, monkeypatch):
    from app.services.policy import resolve_active_environment_fingerprint, resolve_jmx_path

    project, _plan, _jmx = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="production")
    external_dir = tmp_path / "external_plans"
    external_dir.mkdir(parents=True, exist_ok=True)
    ext_jmx = external_dir / "legacy.jmx"
    ext_jmx.write_text(MINIMAL_JMX, encoding="utf-8")

    ext_plan = TestPlanInfo(
        id="plan_ext",
        project_id=project.id,
        name="External Plan",
        jmx_path=str(ext_jmx),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="concurrency"),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, "plan_ext", ext_plan)

    resolved, found_plan = resolve_jmx_path({"jmx_path": str(ext_jmx)})
    assert resolved == str(ext_jmx.resolve())
    assert found_plan is not None and found_plan.id == "plan_ext"
    fp = resolve_active_environment_fingerprint({"jmx_path": str(ext_jmx)})
    assert fp == {"id": "env_prod", "kind": "production", "base_url": "https://prod.example.com"}


@pytest.mark.asyncio
async def test_local_confirmation_captures_env_fingerprint_before_await(tmp_path, monkeypatch):
    project, _plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="staging")
    monkeypatch.setattr(settings, "DEPLOY_MODE", "local")
    monkeypatch.setattr(settings, "POLICY_FILE", "")

    async def fake_ask(tool_name, arguments, details=None):
        # Environment switches while waiting for user click
        project.environments.active_id = "env_prod"
        return "approved"

    monkeypatch.setattr(confirmations, "ask", fake_ask)
    outcome = await confirmations.ask_with_policy("execute_test", {"jmx_path": str(jmx_file)})
    assert outcome.status == "approved"
    # Must capture the staging environment active at request time, NOT the drifted production env
    assert outcome.env_fingerprint == {
        "id": "env_staging",
        "kind": "staging",
        "base_url": "https://staging.example.com",
    }


@pytest.mark.asyncio
async def test_verification_run_preview_binds_production_env_fingerprint(tmp_path, monkeypatch):
    from app.services.ai.agent.tools.evidence import verification_run_preview
    from app.services.policy import resolve_active_environment_fingerprint

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="production")

    async def fake_get_hyp(hyp_id):
        return SimpleNamespace(id=hyp_id, module=plan.id)

    monkeypatch.setattr("app.services.ai.memory.hypothesis_ledger.get", fake_get_hyp)
    details = await verification_run_preview({"hypothesis_id": "hyp_1"})
    assert details is not None
    assert details["plan_id"] == plan.id
    fp = resolve_active_environment_fingerprint({"hypothesis_id": "hyp_1"}, details)
    assert fp == {"id": "env_prod", "kind": "production", "base_url": "https://prod.example.com"}


@pytest.mark.asyncio
async def test_policy_stopped_prepared_step_scrubs_snapshot_secrets(tmp_path, monkeypatch):
    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=10, denied_hosts=["staging.example.com"])
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    run_dir = Path(settings.REPORTS_DIR) / "exec_policy_scrub"
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "snapshot.jmx"
    snap.write_text(MINIMAL_JMX, encoding="utf-8")

    prepared = TestExecutionInfo(
        id="exec_policy_scrub",
        project_id=plan.project_id,
        test_plan_id=plan.id,
        status=TestExecutionStatus.PENDING,
        jmx_path=str(snap),
        source_jmx_path=plan.jmx_path,
        report_dir=str(run_dir),
        log_path=str(run_dir / "jmeter.log"),
    )
    scrubbed: list[str] = []
    cancelled: list[str] = []
    monkeypatch.setattr("app.services.jmeter.environment.scrub", lambda p: scrubbed.append(p))

    async def fake_cancel(eid):
        cancelled.append(eid)
        return True

    monkeypatch.setattr(execution_lifecycle, "cancel", fake_cancel)

    step = experiments.CapacityStep(threads=10)
    search = experiments.CapacitySearch(
        id="search_scrub",
        plan_id=plan.id,
        project_id=plan.project_id,
        max_error_rate=1.0,
        steps=[step],
    )
    ok = await experiments._run_step(search, plan, step, {}, prepared=prepared)
    assert ok is False
    assert step.status == "stopped"
    assert scrubbed == [str(snap)]
    assert cancelled == ["exec_policy_scrub"]



@pytest.mark.asyncio
async def test_rest_capacity_search_does_not_bypass_policy_without_ticket(tmp_path, monkeypatch):
    """REST POST /capacity-searches must not set via_ticket=True without a verified ticket."""
    from fastapi import HTTPException
    from app.api.experiment_routes import CapacitySearchRequest, start_capacity_search as rest_start_capacity

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=20)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    req = CapacitySearchRequest(start_threads=30, max_threads=50, factor=1.5)
    with pytest.raises(HTTPException) as exc_info:
        await rest_start_capacity(plan.id, req, approved_sha256=None, confirm_production=False, approval_ticket_id=None)
    assert exc_info.value.status_code == 409
    assert "Policy" in exc_info.value.detail


def test_capacity_policy_preserves_unscaled_setup_thread_group(tmp_path, monkeypatch):
    """Scaling ThreadGroup in capacity search must not drop SetupThreadGroup threads from policy."""
    from app.services.policy import load_policy

    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    jmx_xml = """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="Setup Plan" enabled="true"/>
    <hashTree>
      <SetupThreadGroup guiclass="SetupThreadGroupGui" testclass="SetupThreadGroup" testname="Setup" enabled="true">
        <stringProp name="ThreadGroup.num_threads">50</stringProp>
        <stringProp name="ThreadGroup.ramp_time">1</stringProp>
      </SetupThreadGroup>
      <hashTree/>
      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="Main" enabled="true">
        <stringProp name="ThreadGroup.num_threads">5</stringProp>
        <stringProp name="ThreadGroup.ramp_time">1</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">30</stringProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="GET" enabled="true">
          <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
          <stringProp name="HTTPSampler.path">/health</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""
    jmx_file.write_text(jmx_xml, encoding="utf-8")
    policy_path = _write_policy(tmp_path, max_threads=50)

    evaluator = load_policy(str(policy_path))
    decision = evaluator.evaluate(
        "start_capacity_search",
        {"plan_id": plan.id, "step_threads": 10, "max_threads": 10},
    )
    assert decision.action == "require_approval"
    assert "60" in decision.reason


@pytest.mark.asyncio
async def test_verification_run_preview_and_policy_evaluate_effective_threads(tmp_path, monkeypatch):
    """verification_run_preview surfaces prediction threads and policy evaluates the scaled load."""
    from unittest.mock import AsyncMock
    from app.services.ai.agent.tools.evidence import verification_run_preview
    from app.services.ai.memory import hypothesis_ledger
    from app.services.policy import load_policy

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """max_threads: 50
max_duration_seconds: 600
require_script_approval: false
auto_approve_tools:
  - start_verification_run
allowed_hosts:
  - "staging.example.com"
denied_hosts: []
""",
        encoding="utf-8",
    )
    hyp = SimpleNamespace(
        id="hyp-1",
        module=plan.id,
        prediction={"threads": 200},
        testable_prediction="At 200 threads p95 > 500ms",
        source_execution_id="exec-src",
    )
    monkeypatch.setattr(hypothesis_ledger, "get", AsyncMock(return_value=hyp))

    details = await verification_run_preview({"hypothesis_id": "hyp-1"})
    assert details is not None
    assert details["threads"] == 200

    evaluator = load_policy(str(policy_path))
    decision = evaluator.evaluate("start_verification_run", {"hypothesis_id": "hyp-1"}, details)
    assert decision.action == "require_approval"
    assert "200" in decision.reason


@pytest.mark.asyncio
async def test_policy_stopped_step_cancels_even_when_scrub_fails(tmp_path, monkeypatch):
    """If environment.scrub fails during policy stop, execution_lifecycle.cancel must still run."""
    from unittest.mock import AsyncMock
    from app.services.jmeter import environment as jmeter_env

    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=20)
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))
    monkeypatch.setattr(experiments, "_save", lambda s: None)

    def _boom(_path):
        raise OSError("disk read-only")

    cancel_mock = AsyncMock()
    monkeypatch.setattr(jmeter_env, "scrub", _boom)
    monkeypatch.setattr(execution_lifecycle, "cancel", cancel_mock)

    step = experiments.CapacityStep(threads=40)
    search = experiments.CapacitySearch(
        id="s-scrub", plan_id=plan.id, project_id=plan.project_id,
        max_error_rate=1.0, steps=[step],
    )
    prepared = SimpleNamespace(id="exec-scrub-1", jmx_path=str(jmx_file))

    ok = await experiments._run_step(search, plan, step, {}, prepared=prepared, policy_ctx={"via_ticket": False})
    assert ok is False
    assert step.status == "stopped"
    cancel_mock.assert_awaited_once_with("exec-scrub-1")


@pytest.mark.asyncio
async def test_rest_capacity_search_ticket_redemption_derives_production_approval(tmp_path, monkeypatch):
    """REST POST /capacity-searches with an approved ticket derives confirm_production from env_fingerprint."""
    from unittest.mock import AsyncMock
    from app.api.experiment_routes import CapacitySearchRequest, start_capacity_search as rest_start_capacity

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch, active_kind="production")
    captured: dict = {}

    async def fake_ask_with_policy(tool_name, arguments, details=None, approval_ticket_id=None):
        assert tool_name == "start_capacity_search"
        assert "confirm_stop" not in arguments
        assert "refine_steps" not in arguments
        assert approval_ticket_id == "tkt-prod-1"
        return ConfirmationOutcome(
            status="approved",
            ticket_id="tkt-prod-1",
            via_ticket=True,
            plan_sha256="sha-abc",
            env_fingerprint={"id": "env_prod", "kind": "production", "base_url": "https://prod.example.com"},
        )

    async def fake_start_cap(plan_id, **kwargs):
        captured.update(kwargs)
        return experiments.CapacitySearch(
            id="search-ok", plan_id=plan_id, project_id=plan.project_id,
            max_error_rate=1.0, steps=[experiments.CapacityStep(threads=10)],
        )

    monkeypatch.setattr(confirmations, "ask_with_policy", fake_ask_with_policy)
    monkeypatch.setattr(experiments, "start_capacity_search", fake_start_cap)

    req = CapacitySearchRequest(start_threads=10, max_threads=30, factor=1.5)
    res = await rest_start_capacity(
        plan.id, req, approved_sha256=None, confirm_production=False, approval_ticket_id="tkt-prod-1"
    )
    assert res.id == "search-ok"
    assert captured["via_ticket"] is True
    assert captured["approved_max_threads"] == 30
    assert captured["confirm_production"] is True
    assert captured["approved_sha256"] == "sha-abc"


@pytest.mark.asyncio
async def test_consume_ticket_blocks_newly_denied_host(tmp_path, monkeypatch):
    """Even an unexpired approved ticket must be rejected if target host is now in denied_hosts."""
    _project, _plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=100, denied_hosts=["staging.example.com"])
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    outcome = await confirmations.ask_with_policy(
        "execute_test", {"jmx_path": str(jmx_file)}, approval_ticket_id="tkt-denied"
    )
    assert outcome.status == "denied"
    assert "denied_hosts" in outcome.reason


@pytest.mark.asyncio
async def test_execution_lifecycle_blocks_denied_host_at_launch_after_queue_wait(tmp_path, monkeypatch):
    """If a host is added to denied_hosts after prepare/queueing, _run must refuse before launching JMeter."""
    import hashlib
    from unittest.mock import AsyncMock
    from app.services import execution_lifecycle as el_mod

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    policy_path = _write_policy(tmp_path, max_threads=100, denied_hosts=["prod.*"])
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    run_dir = Path(settings.REPORTS_DIR) / "exec_launch_deny"
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "snapshot.jmx"
    snap.write_text(MINIMAL_JMX, encoding="utf-8")
    snap_sha = hashlib.sha256(snap.read_bytes()).hexdigest()

    execution = TestExecutionInfo(
        id="exec_launch_deny",
        project_id=plan.project_id,
        test_plan_id=plan.id,
        status=TestExecutionStatus.PENDING,
        jmx_path=str(snap),
        source_jmx_path=plan.jmx_path,
        source_sha256=snap_sha,
        report_dir=str(run_dir),
        log_path=str(run_dir / "jmeter.log"),
    )

    # Host is newly denied right before launch (e.g., during queue/resource wait)
    _write_policy(tmp_path, max_threads=100, denied_hosts=["staging.example.com"])

    fake_executor = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(el_mod, "persist_execution", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "_persist_owned_state", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "emit", AsyncMock())

    monkeypatch.setitem(store.executions, execution.id, execution)
    with pytest.raises(ValueError, match="denied_hosts"):
        await execution_lifecycle.run(
            execution.id,
            wait_for_resources=False,
            executor=fake_executor,
        )
    fake_executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_still_denies_a_host_the_environment_rewrote_away(tmp_path, monkeypatch):
    """The snapshot may point at an allowed host; hosts recorded at prepare time still block launch.

    A later edit of the plan file must not change that decision.
    """
    import hashlib
    from unittest.mock import AsyncMock
    from app.services import execution_lifecycle as el_mod

    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    jmx_file.write_text(MINIMAL_JMX.replace("staging.example.com", "allowed.example.com"), encoding="utf-8")
    policy_path = _write_policy(
        tmp_path, max_threads=100, denied_hosts=["prod.*"], allowed_hosts=["jsonplaceholder.typicode.com"],
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))

    run_dir = Path(settings.REPORTS_DIR) / "exec_rewrite_deny"
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "snapshot.jmx"
    snap.write_text(MINIMAL_JMX.replace("staging.example.com", "jsonplaceholder.typicode.com"), encoding="utf-8")
    snap_sha = hashlib.sha256(snap.read_bytes()).hexdigest()
    execution = TestExecutionInfo(
        id="exec_rewrite_deny",
        project_id=plan.project_id,
        test_plan_id=plan.id,
        status=TestExecutionStatus.PENDING,
        jmx_path=str(snap),
        source_jmx_path=str(jmx_file),
        source_sha256=snap_sha,
        context_snapshot={"policy_source_hosts": ["prod.example.com"]},
        report_dir=str(run_dir),
        log_path=str(run_dir / "jmeter.log"),
    )
    fake_executor = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(el_mod, "persist_execution", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "_persist_owned_state", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "emit", AsyncMock())
    monkeypatch.setitem(store.executions, execution.id, execution)
    with pytest.raises(ValueError, match="prod.example.com"):
        await execution_lifecycle.run(execution.id, wait_for_resources=False, executor=fake_executor)
    fake_executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_ignores_a_denied_host_written_into_the_plan_after_prepare(tmp_path, monkeypatch):
    """The live plan file is not the launch input. A later edit must not deny a queued run."""
    import hashlib
    from unittest.mock import AsyncMock
    from app.services import execution_lifecycle as el_mod

    _project, plan, jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    jmx_file.write_text(MINIMAL_JMX.replace("staging.example.com", "prod.example.com"), encoding="utf-8")
    policy_path = _write_policy(
        tmp_path, max_threads=100, denied_hosts=["prod.*"], allowed_hosts=["jsonplaceholder.typicode.com"],
    )
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_path))
    run_dir = Path(settings.REPORTS_DIR) / "exec_rewrite_live_edit"
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "snapshot.jmx"
    snap.write_text(MINIMAL_JMX.replace("staging.example.com", "jsonplaceholder.typicode.com"), encoding="utf-8")
    execution = TestExecutionInfo(
        id="exec_rewrite_live_edit",
        project_id=plan.project_id,
        test_plan_id=plan.id,
        status=TestExecutionStatus.PENDING,
        jmx_path=str(snap),
        source_jmx_path=str(jmx_file),
        source_sha256=hashlib.sha256(snap.read_bytes()).hexdigest(),
        context_snapshot={"policy_source_hosts": ["jsonplaceholder.typicode.com"]},
        report_dir=str(run_dir),
        log_path=str(run_dir / "jmeter.log"),
    )
    fake_executor = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("launched")))
    monkeypatch.setattr(el_mod, "persist_execution", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "_persist_owned_state", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "emit", AsyncMock())
    monkeypatch.setitem(store.executions, execution.id, execution)
    with pytest.raises(RuntimeError, match="launched"):
        await execution_lifecycle.run(execution.id, wait_for_resources=False, executor=fake_executor)
    fake_executor.execute.assert_awaited()


@pytest.mark.asyncio
async def test_launch_gate_fails_closed_when_policy_file_is_invalid(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.models.schemas import TestExecutionInfo, TestExecutionStatus
    from app.services import execution_lifecycle as el_mod
    from app.services.execution_lifecycle import execution_lifecycle

    _project, plan, _jmx_file = _setup_project_and_plan(tmp_path, monkeypatch)
    bad_policy = tmp_path / "bad-policy.yaml"
    bad_policy.write_text("denied_hosts: [unclosed", encoding="utf-8")
    monkeypatch.setattr(settings, "POLICY_FILE", str(bad_policy))

    run_dir = Path(settings.REPORTS_DIR) / "exec_bad_policy"
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "snapshot.jmx"
    snap.write_text(MINIMAL_JMX, encoding="utf-8")
    snap_sha = hashlib.sha256(snap.read_bytes()).hexdigest()

    execution = TestExecutionInfo(
        id="exec_bad_policy",
        project_id=plan.project_id,
        test_plan_id=plan.id,
        status=TestExecutionStatus.PENDING,
        jmx_path=str(snap),
        source_jmx_path=plan.jmx_path,
        source_sha256=snap_sha,
        report_dir=str(run_dir),
        log_path=str(run_dir / "jmeter.log"),
    )

    fake_executor = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(el_mod, "persist_execution", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "_persist_owned_state", AsyncMock())
    monkeypatch.setattr(execution_lifecycle, "emit", AsyncMock())

    monkeypatch.setitem(store.executions, execution.id, execution)
    with pytest.raises(ValueError, match="Policy denied execution"):
        await execution_lifecycle.run(
            execution.id,
            wait_for_resources=False,
            executor=fake_executor,
        )
    fake_executor.execute.assert_not_awaited()
