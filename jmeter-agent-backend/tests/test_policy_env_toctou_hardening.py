"""Regression tests for environment-fingerprint TOCTOU hardening in policy and trial_run."""
from __future__ import annotations

import pytest

from app.models.schemas import EnvironmentConfig, ProjectEnvironments, ProjectInfo, TestPlanInfo
from app.services import trial_run
from app.services.policy import resolve_active_environment_fingerprint
from app.services.storage import store


@pytest.mark.parametrize(
    "tool_name",
    [
        "execute_test",
        "execute_distributed",
        "trial_run_plan",
        "start_capacity_search",
        "start_verification_run",
        "run_llm_benchmark",
        "run_mcp_benchmark",
    ],
)
def test_execution_tools_bind_none_environment_sentinel(tool_name):
    project_id = "proj_no_env_sentinel"
    store.projects[project_id] = ProjectInfo(id=project_id, name="No Env")
    try:
        fp = resolve_active_environment_fingerprint(
            {"project_id": project_id},
            tool_name=tool_name,
        )
        assert fp == {"id": None, "kind": "none", "base_url": ""}
    finally:
        store.projects.pop(project_id, None)


def test_non_execution_tool_keeps_none_fingerprint_when_no_active_env():
    project_id = "proj_non_exec_none"
    store.projects[project_id] = ProjectInfo(id=project_id, name="No Env")
    try:
        assert (
            resolve_active_environment_fingerprint(
                {"project_id": project_id},
                tool_name="read_test_plan",
            )
            is None
        )
        assert resolve_active_environment_fingerprint({"project_id": project_id}) is None
    finally:
        store.projects.pop(project_id, None)


@pytest.mark.asyncio
async def test_trial_run_rejects_env_added_after_none_approval(tmp_path):
    jmx = tmp_path / "plan.jmx"
    jmx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><jmeterTestPlan version="1.2"><hashTree><TestPlan testname="T" enabled="true"/><hashTree><ThreadGroup testname="TG" enabled="true"><stringProp name="ThreadGroup.num_threads">1</stringProp><stringProp name="ThreadGroup.ramp_time">1</stringProp><elementProp name="ThreadGroup.main_controller" elementType="LoopController"><stringProp name="LoopController.loops">1</stringProp></elementProp></ThreadGroup><hashTree/></hashTree></hashTree></jmeterTestPlan>',
        encoding="utf-8",
    )
    project_id = "proj_trial_env_added"
    proj = ProjectInfo(id=project_id, name="Trial Env Drift")
    store.projects[project_id] = proj
    plan = TestPlanInfo(id="plan_trial_drift", project_id=project_id, name="Plan", jmx_path=str(jmx), created_at="2026-01-01T00:00:00", test_config={"test_type": "baseline"}, endpoints_count=1)
    try:
        approved_fp = resolve_active_environment_fingerprint(
            {"project_id": project_id},
            tool_name="trial_run_plan",
        )
        assert approved_fp == {"id": None, "kind": "none", "base_url": ""}

        prod_env = EnvironmentConfig(
            id="env_prod",
            name="Prod",
            kind="production",
            base_url="https://prod.example.com",
        )
        proj.environments = ProjectEnvironments(active_id=prod_env.id, environments=[prod_env])

        with pytest.raises(ValueError, match="Active project environment changed after approval"):
            await trial_run.run(plan, expected_env_fingerprint=approved_fp)
    finally:
        store.projects.pop(project_id, None)


@pytest.mark.asyncio
async def test_trial_run_rejects_env_removed_after_approval(tmp_path):
    jmx = tmp_path / "plan.jmx"
    jmx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><jmeterTestPlan version="1.2"><hashTree><TestPlan testname="T" enabled="true"/><hashTree><ThreadGroup testname="TG" enabled="true"><stringProp name="ThreadGroup.num_threads">1</stringProp><stringProp name="ThreadGroup.ramp_time">1</stringProp><elementProp name="ThreadGroup.main_controller" elementType="LoopController"><stringProp name="LoopController.loops">1</stringProp></elementProp></ThreadGroup><hashTree/></hashTree></hashTree></jmeterTestPlan>',
        encoding="utf-8",
    )
    project_id = "proj_trial_env_removed"
    staging_env = EnvironmentConfig(
        id="env_staging",
        name="Staging",
        kind="staging",
        base_url="https://staging.example.com",
    )
    proj = ProjectInfo(
        id=project_id,
        name="Trial Env Removed",
        environments=ProjectEnvironments(active_id=staging_env.id, environments=[staging_env]),
    )
    store.projects[project_id] = proj
    plan = TestPlanInfo(id="plan_trial_removed", project_id=project_id, name="Plan", jmx_path=str(jmx), created_at="2026-01-01T00:00:00", test_config={"test_type": "baseline"}, endpoints_count=1)
    try:
        approved_fp = resolve_active_environment_fingerprint(
            {"project_id": project_id},
            tool_name="trial_run_plan",
        )
        assert approved_fp == {
            "id": "env_staging",
            "kind": "staging",
            "base_url": "https://staging.example.com",
        }

        proj.environments = ProjectEnvironments(active_id=None, environments=[])

        with pytest.raises(ValueError, match="Active project environment changed after approval"):
            await trial_run.run(plan, expected_env_fingerprint=approved_fp)
    finally:
        store.projects.pop(project_id, None)
@pytest.mark.parametrize("tool_name", ["execute_test", "execute_distributed"])
def test_execute_tools_use_default_project_fallback_for_unregistered_jmx(tool_name):
    from pathlib import Path
    from app.core.config import settings

    plans_dir = Path(settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    loose = plans_dir / f"loose_{tool_name}_unreg.jmx"
    loose.write_text("<jmeterTestPlan/>", encoding="utf-8")

    staging_env = EnvironmentConfig(
        id="env_default_staging",
        name="Default Staging",
        kind="staging",
        base_url="https://default-staging.example.com",
    )
    prev_default = store.projects.get("default")
    store.projects["default"] = ProjectInfo(
        id="default",
        name="Default",
        environments=ProjectEnvironments(active_id=staging_env.id, environments=[staging_env]),
    )
    try:
        fp = resolve_active_environment_fingerprint({"jmx_path": str(loose)}, tool_name=tool_name)
        assert fp == {
            "id": "env_default_staging",
            "kind": "staging",
            "base_url": "https://default-staging.example.com",
        }
    finally:
        loose.unlink(missing_ok=True)
        if prev_default is not None:
            store.projects["default"] = prev_default
        else:
            store.projects.pop("default", None)


@pytest.mark.asyncio
async def test_start_verification_allows_legacy_no_threads_with_none_env_sentinel(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.models.schemas import Hypothesis, HypothesisStatus
    from app.services import experiments
    from app.services.ai.memory import fact_ledger, hypothesis_ledger

    jmx = tmp_path / "verify.jmx"
    jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    plan = TestPlanInfo(
        id="plan_legacy_verify",
        project_id="proj_no_env_verify",
        name="Legacy Plan",
        jmx_path=str(jmx),
        created_at="2026-01-01T00:00:00",
        test_config={"test_type": "baseline"},
        endpoints_count=1,
    )
    store.test_plans[plan.id] = plan
    hyp = Hypothesis(
        hypothesis_id="hyp_legacy_no_threads",
        project_id="proj_no_env_verify",
        module=plan.id,
        statement="p99 improves",
        testable_prediction="p99 decrease",
        source_execution_id="exec_missing_load",
        status=HypothesisStatus.UNTESTED,
    )
    monkeypatch.setattr(hypothesis_ledger, "get", AsyncMock(return_value=hyp))
    monkeypatch.setattr(fact_ledger, "load", AsyncMock(return_value=None))
    submit_mock = AsyncMock(return_value=MagicMock(id="exec_ver_1"))
    monkeypatch.setattr(experiments.execution_lifecycle, "submit", submit_mock)

    none_fp = {"id": None, "kind": "none", "base_url": ""}
    try:
        await experiments.start_verification(hyp.hypothesis_id, expected_env_fingerprint=none_fp)
        submit_mock.assert_awaited_once()
        _, kwargs = submit_mock.call_args
        assert kwargs["threads"] is None
        assert kwargs["expected_env_fingerprint"] == none_fp
    finally:
        store.test_plans.pop(plan.id, None)


@pytest.mark.parametrize("tool_name", ["execute_test", "execute_distributed"])
def test_execute_tools_surface_default_production_env_in_policy_and_ticket_project(tool_name):
    from pathlib import Path
    from app.core.config import settings
    from app.services.confirmations import _project_of
    from app.services.policy import PolicyConfig, PolicyEvaluator

    plans_dir = Path(settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    loose = plans_dir / f"loose_{tool_name}_prod.jmx"
    loose.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><jmeterTestPlan version="1.2"><hashTree><TestPlan testname="T" enabled="true"/><hashTree><ThreadGroup testname="TG" enabled="true"><stringProp name="ThreadGroup.num_threads">1</stringProp><stringProp name="ThreadGroup.ramp_time">1</stringProp><elementProp name="ThreadGroup.main_controller" elementType="LoopController"><stringProp name="LoopController.loops">1</stringProp></elementProp></ThreadGroup><hashTree><HTTPSamplerProxy testname="S" enabled="true"><stringProp name="HTTPSampler.domain">staging.example.com</stringProp></HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>',
        encoding="utf-8",
    )

    prod_env = EnvironmentConfig(
        id="env_default_prod",
        name="Default Prod",
        kind="production",
        base_url="https://api.example.com",
    )
    prev_default = store.projects.get("default")
    store.projects["default"] = ProjectInfo(
        id="default",
        name="Default Workspace",
        environments=ProjectEnvironments(active_id=prod_env.id, environments=[prod_env]),
    )
    try:
        evaluator = PolicyEvaluator(
            PolicyConfig(
                allowed_hosts=["api.example.com", "staging.example.com"],
                denied_hosts=[],
                auto_approve_tools=[tool_name],
            )
        )
        decision = evaluator.evaluate(tool_name, {"jmx_path": str(loose)})
        assert decision.action == "require_approval"
        assert decision.matched_rule == "production_environment"
        assert "Default Prod" in decision.reason
        assert _project_of({"jmx_path": str(loose)}, tool_name) == "Default Workspace"
    finally:
        loose.unlink(missing_ok=True)
        if prev_default is not None:
            store.projects["default"] = prev_default
        else:
            store.projects.pop("default", None)
@pytest.mark.parametrize("tool_name", ["execute_test", "execute_distributed"])
def test_project_of_prefers_test_plans_subdir_over_default_fallback(tool_name):
    from pathlib import Path
    from app.core.config import settings
    from app.services.confirmations import _project_of

    proj_dir = Path(settings.TEST_PLANS_DIR) / "proj_subdir_attr"
    proj_dir.mkdir(parents=True, exist_ok=True)
    sub_jmx = proj_dir / f"unreg_{tool_name}.jmx"
    sub_jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    store.projects["proj_subdir_attr"] = ProjectInfo(id="proj_subdir_attr", name="Subdir Project")
    try:
        assert _project_of({"jmx_path": str(sub_jmx)}, tool_name) == "Subdir Project"
    finally:
        sub_jmx.unlink(missing_ok=True)
        try:
            proj_dir.rmdir()
        except OSError:
            pass
        store.projects.pop("proj_subdir_attr", None)
