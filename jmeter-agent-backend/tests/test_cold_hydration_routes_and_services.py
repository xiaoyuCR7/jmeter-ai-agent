"""Regression tests for async cold-execution hydration in console_routes, memory_routes, and pr_reporter."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import console_routes, memory_routes
from app.models.schemas import (
    ReportAnalysis,
    TestExecutionInfo,
    TestExecutionStatus,
    DetailedTestSummary,
)
from app.services import pr_reporter


def _make_full_execution(execution_id: str = "exec-cold-1") -> TestExecutionInfo:
    return TestExecutionInfo(
        id=execution_id,
        test_plan_id="plan-1",
        project_id="proj-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 0, 0, 0),
        end_time=datetime(2026, 1, 1, 0, 1, 0),
        summary=DetailedTestSummary(
            total_requests=100,
            success_count=100,
            failure_count=0,
            error_rate=0.0,
            avg_response_time=45.0,
            min_response_time=10.0,
            max_response_time=120.0,
            throughput=25.0,
            received_bytes_per_sec=1024.0,
            sent_bytes_per_sec=512.0,
            percentiles={"p50": 40.0, "p90": 80.0, "p95": 95.0, "p99": 110.0},
            per_label={
                "POST /orders": {
                    "label": "POST /orders",
                    "total_requests": 100,
                    "success_count": 100,
                    "failure_count": 0,
                    "error_rate": 0.0,
                    "avg_response_time": 45.0,
                    "p90_response_time": 80.0,
                    "p95_response_time": 95.0,
                    "p99_response_time": 110.0,
                    "throughput": 25.0,
                }
            },
        ),
        ai_analysis=ReportAnalysis(
            overall_assessment="ok",
            conclusion="ok",
            summary="ok",
            performance_grade="A",
            analysis_status="completed",
            requirements_verdict={"verdict": "pass", "summary": "All passed", "checks": []},
        ),
        detail_loaded=True,
    )


@pytest.mark.asyncio
async def test_console_execution_detail_uses_async_full_hydration(monkeypatch):
    full_exec = _make_full_execution("exec-console-1")
    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(console_routes.store, "get_execution", sync_spy)
    monkeypatch.setattr(console_routes.store, "get_execution_full", async_spy)
    monkeypatch.setattr(console_routes.store, "get_test_plan", lambda _pid: None)
    monkeypatch.setattr(console_routes.fact_ledger, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(console_routes, "_load_execution_hypotheses", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        console_routes.pr_reporter,
        "build_pr_comment",
        AsyncMock(return_value={"markdown": "ok", "fact_check": {"passed": True}}),
    )

    detail = await console_routes.get_console_execution_detail("exec-console-1")

    async_spy.assert_awaited_once_with("exec-console-1")
    sync_spy.assert_not_called()
    assert detail["execution"]["gate_status"] == "pass"
    assert detail["requirements_verdict"]["verdict"] == "pass"


@pytest.mark.asyncio
async def test_memory_routes_use_async_full_hydration_for_per_label(monkeypatch):
    full_exec = _make_full_execution("exec-mem-1")
    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(memory_routes.store, "get_execution", sync_spy)
    monkeypatch.setattr(memory_routes.store, "get_execution_full", async_spy)
    monkeypatch.setattr(memory_routes.hypothesis_ledger, "list_for_project", AsyncMock(return_value=[]))
    monkeypatch.setattr(memory_routes.experience, "relevant", lambda _pid, _labels: [])

    res = await memory_routes.run_memory("exec-mem-1")

    async_spy.assert_awaited_once_with("exec-mem-1")
    sync_spy.assert_not_called()
    assert res["labels"] == ["POST /orders"]


@pytest.mark.asyncio
async def test_pr_reporter_uses_async_full_hydration(monkeypatch):
    full_exec = _make_full_execution("exec-pr-1")
    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(pr_reporter.store, "get_execution", sync_spy)
    monkeypatch.setattr(pr_reporter.store, "get_execution_full", async_spy)
    monkeypatch.setattr(
        pr_reporter.evidence_service,
        "build_evidence",
        AsyncMock(return_value=MagicMock(load_generator=None, server_metrics=None, baseline=None, requirements=None, per_label=[], metrics={})),
    )

    res = await pr_reporter.build_pr_comment(
        "exec-pr-1",
        watchdog_report={"gate_status": "pass", "gate_reasons": [], "findings": []},
    )

    async_spy.assert_any_await("exec-pr-1")
    sync_spy.assert_not_called()
    assert "PASS" in res["markdown"]
