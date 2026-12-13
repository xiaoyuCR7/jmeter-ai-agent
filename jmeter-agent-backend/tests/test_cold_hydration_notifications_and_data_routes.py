"""Regression tests for cold-execution async hydration, notification timezone math, and data_routes listdir TOCTOU."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.api import data_routes, execution_routes
from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services import notifications, pr_reporter
from app.services.storage import ExecutionCache


def _summary() -> DetailedTestSummary:
    return DetailedTestSummary(
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=40.0,
        min_response_time=10.0,
        max_response_time=100.0,
        throughput=5.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        per_label={"GET /health": {"count": 10, "avg_response_time": 40.0, "error_rate": 0.0}},
    )


@pytest.mark.asyncio
async def test_execution_routes_and_pr_reporter_hydrate_cold_execution_without_sync_loader(monkeypatch):
    headline = TestExecutionInfo(
        id="exec-cold-async",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        detail_loaded=False,
    )
    full = headline.model_copy(update={"summary": _summary(), "detail_loaded": True})

    sync_calls = []
    cache = ExecutionCache(loader=lambda eid: sync_calls.append(eid) or None, hot_limit=8)
    cache.add_headline("exec-cold-async", headline)

    monkeypatch.setattr(execution_routes.store, "_executions", cache)
    get_full = AsyncMock(return_value=full)
    monkeypatch.setattr(execution_routes.store, "get_execution_full", get_full)

    res = await execution_routes.get_execution("exec-cold-async")
    assert res.detail_loaded is True
    assert res.summary is not None and res.summary.total_requests == 10
    assert sync_calls == []
    assert get_full.await_count == 1

    # pr_reporter should also hydrate cold execution instead of short-circuiting on truthy headline
    monkeypatch.setattr(pr_reporter.store, "_executions", cache)
    monkeypatch.setattr(pr_reporter.store, "get_execution_full", get_full)
    comment_res = await pr_reporter.build_pr_comment(
        "exec-cold-async",
        watchdog_report={"gate_status": "pass", "gate_reasons": [], "root_cause_hypotheses": []},
    )
    assert "PASS" in comment_res["markdown"]
    assert sync_calls == []


@pytest.mark.asyncio
async def test_notifications_build_payload_handles_mixed_naive_and_aware_timestamps():
    execution = TestExecutionInfo(
        id="exec-tz-1",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 12, 1, 10, 0, 0),
        end_time=datetime(2026, 12, 1, 10, 1, 30, tzinfo=timezone.utc),
    )
    payload = await notifications.build_payload("run.completed", execution)
    assert payload["duration_seconds"] == 90.0


@pytest.mark.asyncio
async def test_list_data_files_handles_concurrent_directory_removal(tmp_path, monkeypatch):
    proj_dir = tmp_path / "proj_vanish"
    proj_dir.mkdir()
    (proj_dir / "users.csv").write_text("id\n1\n", encoding="utf-8")

    monkeypatch.setattr(data_routes, "TEST_DATA_DIR", str(tmp_path))

    orig_listdir = data_routes.os.listdir

    def disappearing_listdir(path):
        if str(path) == str(proj_dir):
            raise FileNotFoundError("removed concurrently")
        return orig_listdir(path)

    monkeypatch.setattr(data_routes.os, "listdir", disappearing_listdir)
    res = await data_routes.list_data_files(project_id=None)
    assert res == {"files": []}


@pytest.mark.asyncio
async def test_list_data_files_propagates_permission_error(tmp_path, monkeypatch):
    proj_dir = tmp_path / "proj_denied"
    proj_dir.mkdir()
    monkeypatch.setattr(data_routes, "TEST_DATA_DIR", str(tmp_path))

    orig_listdir = data_routes.os.listdir

    def denied_listdir(path):
        if str(path) == str(proj_dir):
            raise PermissionError("access denied")
        return orig_listdir(path)

    monkeypatch.setattr(data_routes.os, "listdir", denied_listdir)
    with pytest.raises(PermissionError):
        await data_routes.list_data_files(project_id=None)


@pytest.mark.asyncio
async def test_get_execution_log_falls_back_to_cached_metadata_when_hydration_fails(tmp_path, monkeypatch):
    log_file = tmp_path / "run.log"
    log_file.write_text("line1\nline2\n", encoding="utf-8")
    headline = TestExecutionInfo(
        id="exec-log-fallback",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        log_path=str(log_file),
        status=TestExecutionStatus.COMPLETED,
        detail_loaded=False,
    )
    cache = ExecutionCache(loader=lambda _eid: None, hot_limit=8)
    cache.add_headline("exec-log-fallback", headline)
    monkeypatch.setattr(execution_routes.store, "_executions", cache)
    monkeypatch.setattr(
        execution_routes.store,
        "get_execution_full",
        AsyncMock(side_effect=RuntimeError("db unavailable")),
    )

    res = await execution_routes.get_execution_log("exec-log-fallback", lines=10)
    assert "line2" in res["log"]
