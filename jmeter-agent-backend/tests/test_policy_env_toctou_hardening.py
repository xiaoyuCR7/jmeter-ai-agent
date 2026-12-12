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
