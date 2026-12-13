"""Regression tests for AnyIO cancel-scope shielding during trial_run and goal_runtime cleanup."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest
from sqlalchemy import delete, select

from app.models.db import GoalRunLogModel, WatchGoalModel, get_session_factory, init_db
from app.services import trial_run
from app.services.goal_runtime import GoalRuntime

_MINIMAL_JMX = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="TG" enabled="true">
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController">
          <stringProp name="LoopController.loops">1</stringProp>
        </elementProp>
        <stringProp name="ThreadGroup.num_threads">1</stringProp>
        <stringProp name="ThreadGroup.ramp_time">1</stringProp>
      </ThreadGroup>
      <hashTree/>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""


@pytest.mark.asyncio
async def test_trial_run_removes_temp_dir_when_cancelled_by_anyio_scope(tmp_path, monkeypatch):
    jmx_path = tmp_path / "plan.jmx"
    jmx_path.write_bytes(_MINIMAL_JMX)
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    monkeypatch.setattr(
        trial_run,
        "settings",
        SimpleNamespace(REPORTS_DIR=str(reports_dir), JMETER_EXECUTION_MODE="local"),
    )

    created_dirs = []

    class _CancelExecutor:
        async def execute(self, snapshot_path, trial_id, **_kwargs):
            created_dirs.append(reports_dir / trial_id)
            assert (reports_dir / trial_id / "trial.jmx").is_file()
            scope.cancel()
            await anyio.sleep(0)

    monkeypatch.setattr("app.services.jmeter.executor.get_executor", lambda: _CancelExecutor())
    monkeypatch.setattr("app.services.storage.store.get_project", lambda _pid: None)

    plan = SimpleNamespace(id="plan-cancel-1", project_id="proj-1", jmx_path=str(jmx_path))
    with anyio.CancelScope() as scope:
        await trial_run.run(plan)

    assert scope.cancelled_caught
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


@pytest.mark.asyncio
async def test_goal_runtime_releases_lease_and_marks_run_interrupted_on_anyio_cancel(monkeypatch):
    await init_db()
    runtime = GoalRuntime()
    created = await runtime.create_goal(
        name="cancel-shield-goal",
        project_id="proj-cancel",
        goal_type="watch_plan",
        test_plan_id="plan-cancel",
        interval_seconds=60,
    )
    goal_id = created["id"]

    try:
        async def _cancelling_drain(*_args, **_kwargs):
            scope.cancel()
            await anyio.sleep(0)

        monkeypatch.setattr(runtime, "_drain_pending_alerts", _cancelling_drain)

        with anyio.CancelScope() as scope:
            await runtime.run_goal_once(goal_id, force=True)

        assert scope.cancelled_caught

        factory = get_session_factory()
        async with factory() as session:
            goal = await session.get(WatchGoalModel, goal_id)
            assert goal is not None
            assert goal.lease_owner is None
            assert goal.lease_until is None
            logs = (
                await session.execute(select(GoalRunLogModel).where(GoalRunLogModel.goal_id == goal_id))
            ).scalars().all()
            assert len(logs) == 1
            assert logs[0].status == "interrupted"
            assert logs[0].finished_at is not None
    finally:
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(delete(GoalRunLogModel).where(GoalRunLogModel.goal_id == goal_id))
            await session.execute(delete(WatchGoalModel).where(WatchGoalModel.id == goal_id))
            await session.commit()
