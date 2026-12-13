"""Regression tests for experiments.gate async hydration and experiment_routes hardening."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import experiment_routes
from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services import experiments


def _make_execution(execution_id: str = "exec-gate-1") -> TestExecutionInfo:
    return TestExecutionInfo(
        id=execution_id,
        test_plan_id="plan-1",
        project_id="proj-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 0, 0, 0),
        end_time=datetime(2026, 1, 1, 0, 1, 0),
        summary=DetailedTestSummary(
            total_requests=50,
            success_count=50,
            failure_count=0,
            error_rate=0.0,
            avg_response_time=30.0,
            min_response_time=10.0,
            max_response_time=90.0,
            throughput=10.0,
            received_bytes_per_sec=512.0,
            sent_bytes_per_sec=256.0,
            percentiles={"p50": 25.0, "p90": 60.0, "p95": 75.0, "p99": 85.0},
        ),
        detail_loaded=True,
    )


@pytest.mark.asyncio
async def test_experiments_gate_uses_async_full_hydration(monkeypatch):
    full_exec = _make_execution("exec-gate-1")
    sync_spy = MagicMock(side_effect=AssertionError("sync store.get_execution must not be called"))
    async_spy = AsyncMock(return_value=full_exec)

    monkeypatch.setattr(experiments.store, "get_execution", sync_spy)
    monkeypatch.setattr(experiments.store, "get_execution_full", async_spy)
    monkeypatch.setattr(experiments, "requirement_verdict", AsyncMock(return_value="pass"))

    from app.services import baseline_compare

    monkeypatch.setattr(baseline_compare, "evidence_for", AsyncMock(return_value={"baseline": None}))

    verdict = await experiments.gate("exec-gate-1")

    async_spy.assert_awaited_once_with("exec-gate-1")
    sync_spy.assert_not_called()
    assert verdict["gate"] == "pass"


@pytest.mark.asyncio
async def test_start_capacity_search_preflight_does_not_burn_approval_ticket(monkeypatch):
    from app.services.confirmations import confirmations

    ask_spy = AsyncMock(side_effect=AssertionError("approval ticket must not be consumed on preflight failure"))
    monkeypatch.setattr(confirmations, "ask_with_policy", ask_spy)
    monkeypatch.setattr(experiments.store, "get_test_plan", lambda _pid: None)

    req = experiment_routes.CapacitySearchRequest(start_threads=10, max_threads=50)
    with pytest.raises(HTTPException) as exc_info:
        await experiment_routes.start_capacity_search("missing-plan", req, approval_ticket_id="ticket-123")

    assert exc_info.value.status_code == 404
    ask_spy.assert_not_called()


@pytest.mark.asyncio
async def test_capacity_search_read_routes_offload_to_thread(monkeypatch):
    calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(experiment_routes.asyncio, "to_thread", _spy_to_thread)
    def list_searches(_pid): return []
    def load_search(_sid): return None
    monkeypatch.setattr(experiments, "list_searches", list_searches)
    monkeypatch.setattr(experiments, "load_search", load_search)

    assert await experiment_routes.list_capacity_searches("plan-1") == []
    with pytest.raises(HTTPException) as exc_info:
        await experiment_routes.get_capacity_search("missing-search")

    assert exc_info.value.status_code == 404
    assert calls == ["list_searches", "load_search"]
