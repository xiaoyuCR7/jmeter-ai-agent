"""Regression tests for execution_lifecycle cleanup and prepare rollback hardening."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import settings
from app.models.schemas import TestExecutionInfo, TestExecutionStatus, TestPlanInfo
from app.models import db
from app.services import execution_lifecycle as el_mod
from app.services.execution_lifecycle import ExecutionLifecycle
from app.services.storage import store


@pytest.mark.asyncio
async def test_run_finally_cleans_up_when_slot_aclose_raises(monkeypatch, tmp_path):
    lc = ExecutionLifecycle()
    exec_id = "exec_slot_fail"
    jmx_path = tmp_path / "snapshot.jmx"
    jmx_path.write_text("<jmeterTestPlan/>", encoding="utf-8")
    execution = TestExecutionInfo(
        id=exec_id,
        project_id="default",
        test_plan_id="plan_1",
        status=TestExecutionStatus.PENDING,
        jmx_path=str(jmx_path),
        report_dir=str(tmp_path),
        log_path=str(tmp_path / "jmeter.log"),
    )
    store.executions[exec_id] = execution
    lc._prepared.add(exec_id)
    lc._runtime_headers[exec_id] = {"Authorization": "Bearer secret"}
    lc._runtime_target_urls[exec_id] = "https://example.com/v1"
    lc._ticket_approved_executions.add(exec_id)

    scrub_calls: list[str] = []
    monkeypatch.setattr(el_mod.environment_for_run, "scrub", lambda path: scrub_calls.append(str(path)))
    monkeypatch.setattr(lc, "_persist_owned_state", AsyncMock())
    monkeypatch.setattr(lc, "emit", AsyncMock())

    failing_stack = MagicMock()
    failing_stack.enter_async_context = AsyncMock(side_effect=RuntimeError("slot enter boom"))
    failing_stack.aclose = AsyncMock(side_effect=RuntimeError("slot aclose boom"))
    monkeypatch.setattr(el_mod, "AsyncExitStack", lambda: failing_stack)

    try:
        with pytest.raises(RuntimeError, match="slot aclose boom"):
            await lc.run(exec_id)

        assert exec_id not in lc._runtime_headers
        assert exec_id not in lc._runtime_target_urls
        assert exec_id not in lc._ticket_approved_executions
        assert exec_id not in lc._prepared
        assert exec_id not in lc._tasks
        assert scrub_calls == [str(jmx_path)]
    finally:
        store.executions.pop(exec_id, None)


@pytest.mark.asyncio
async def test_prepare_cleans_up_run_dir_on_intermediate_failure(monkeypatch):
    await db.init_db()
    lc = ExecutionLifecycle()
    plans_dir = Path(settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    jmx = plans_dir / "plan_prep_fail.jmx"
    jmx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><jmeterTestPlan version="1.2"><hashTree/></jmeterTestPlan>',
        encoding="utf-8",
    )
    reports_dir = Path(settings.REPORTS_DIR)

    plan = TestPlanInfo(
        id="plan_prep_fail",
        project_id="default",
        name="Plan",
        jmx_path=str(jmx),
        created_at="2026-01-01T00:00:00",
        test_config={"test_type": "baseline"},
        endpoints_count=1,
    )
    store.test_plans[plan.id] = plan

    # Force a failure after snapshot.jmx is written but before persist_execution.
    monkeypatch.setattr(el_mod, "_policy_source_hosts", MagicMock(side_effect=RuntimeError("parse crash")))

    exec_id = "exec_prep_leak_check"
    try:
        with pytest.raises(RuntimeError, match="parse crash"):
            await lc.prepare(str(jmx), execution_id=exec_id, test_plan_id=plan.id)
        assert not (reports_dir / exec_id).exists()
    finally:
        store.test_plans.pop(plan.id, None)
        jmx.unlink(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_spec",
    [
        {"duration_seconds": float("nan"), "ramp_up_seconds": 0},
        {"duration_seconds": float("inf"), "ramp_up_seconds": 0},
        {"duration_seconds": True, "ramp_up_seconds": 0},
        {"duration_seconds": 10, "ramp_up_seconds": float("nan")},
        {"duration_seconds": 10, "ramp_up_seconds": False},
    ],
)
async def test_prepare_native_workload_rejects_nonfinite_or_bool_timing_without_leaking_dir(bad_spec):
    await db.init_db()
    lc = ExecutionLifecycle()
    reports_dir = Path(settings.REPORTS_DIR)

    spec = {
        "workload_kind": "llm_sse",
        "protocol": "openai_chat",
        "target_url": "https://api.example.com/v1/chat/completions",
        "concurrency": 2,
        **bad_spec,
    }
    exec_id = "exec_bad_native_timing"
    with pytest.raises(ValueError, match="must be a finite number"):
        await lc.prepare_native_workload(spec, execution_id=exec_id)
    assert not (reports_dir / exec_id).exists()
