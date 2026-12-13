"""Regression tests for post_run async cold-execution hydration and cancel() snapshot secret scrubbing."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services import post_run
from app.services.execution_lifecycle import ExecutionLifecycle


def _make_execution(
    execution_id: str = "exec-post-1",
    *,
    status: TestExecutionStatus = TestExecutionStatus.COMPLETED,
    report_status: str | None = "completed",
    jmx_path: str = "/tmp/snapshot.jmx",
    detail_loaded: bool = True,
) -> TestExecutionInfo:
    return TestExecutionInfo(
        id=execution_id,
        test_plan_id="plan-1",
        project_id="proj-1",
        jmx_path=jmx_path,
        status=status,
        report_status=report_status,
        start_time=datetime(2026, 1, 1, 0, 0, 0),
        end_time=datetime(2026, 1, 1, 0, 1, 0),
        summary=DetailedTestSummary(
            total_requests=20,
            success_count=20,
            failure_count=0,
            error_rate=0.0,
            avg_response_time=25.0,
            min_response_time=10.0,
            max_response_time=50.0,
            throughput=5.0,
            received_bytes_per_sec=256.0,
            sent_bytes_per_sec=128.0,
            percentiles={"p50": 20.0, "p90": 40.0, "p95": 45.0, "p99": 49.0},
        ),
        detail_loaded=detail_loaded,
    )


@pytest.mark.asyncio
async def test_start_reanalysis_uses_async_full_hydration(monkeypatch):
    full_exec = _make_execution("exec-reanalyze-1")
    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(post_run.store, "get_execution", sync_spy)
    monkeypatch.setattr(post_run.store, "get_execution_full", async_spy)
    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", AsyncMock())
    monkeypatch.setattr(post_run, "_reanalyze", AsyncMock())

    result = await post_run.start_reanalysis("exec-reanalyze-1")
    task = post_run._reanalyses.pop("exec-reanalyze-1", None)
    if task is not None:
        await task

    async_spy.assert_awaited_once_with("exec-reanalyze-1")
    sync_spy.assert_not_called()
    assert result.report_status == "running"


@pytest.mark.asyncio
async def test_recover_interrupted_hydrates_headline_copy_before_persisting(monkeypatch):
    headline = _make_execution("exec-interrupted-1", report_status="running", detail_loaded=False)
    full_exec = _make_execution("exec-interrupted-1", report_status="running", detail_loaded=True)
    saved: list[TestExecutionInfo] = []

    async def _fake_persist(exe):
        assert exe.detail_loaded is True
        saved.append(exe)

    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(post_run.store, "get_execution", sync_spy)
    monkeypatch.setattr(post_run.store, "get_execution_full", async_spy)
    monkeypatch.setattr(type(post_run.store), "executions", property(lambda self: {"exec-interrupted-1": headline}))
    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", _fake_persist)

    await post_run.recover_interrupted()

    async_spy.assert_awaited_once_with("exec-interrupted-1")
    sync_spy.assert_not_called()
    assert len(saved) == 1
    assert saved[0].report_status == "failed"


@pytest.mark.asyncio
async def test_cancel_scrubs_prepared_jmx_snapshot_secrets(monkeypatch, tmp_path):
    snapshot = tmp_path / "snapshot.jmx"
    snapshot.write_text("<jmeterTestPlan/>", encoding="utf-8")

    pending = _make_execution(
        "exec-cancel-scrub-1",
        status=TestExecutionStatus.PENDING,
        report_status="none",
        jmx_path=str(snapshot),
    )

    from app.services import execution_lifecycle as lifecycle_mod

    scrub_spy = MagicMock()
    async def fake_get_full(eid):
        return pending if eid == pending.id else None

    monkeypatch.setattr(lifecycle_mod.store, "get_execution_full", fake_get_full)
    monkeypatch.setattr(lifecycle_mod, "persist_execution", AsyncMock())
    monkeypatch.setattr(lifecycle_mod.environment_for_run, "scrub", scrub_spy)

    lc = ExecutionLifecycle()
    lc._prepared.add(pending.id)

    cancelled = await lc.cancel(pending.id)

    assert cancelled is True
    scrub_spy.assert_called_once_with(str(snapshot))
