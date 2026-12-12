"""Regression tests for cold execution hydration, console/evidence/IM bool & non-finite guards."""
from __future__ import annotations

import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import analysis_routes, console_routes, memory_routes
from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services import evidence, im_channels, post_run


@pytest.mark.asyncio
async def test_analysis_and_memory_routes_hydrate_cold_execution(monkeypatch):
    summary = DetailedTestSummary(
        total_requests=10,
        successful_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        throughput=10.0,
        received_bytes_per_sec=1024.0,
        sent_bytes_per_sec=512.0,
        per_label={"GET /items": {"count": 10}},
    )
    cold_stub = TestExecutionInfo(
        id="exec-cold-1",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        detail_loaded=False,
    )
    hydrated = TestExecutionInfo(
        id="exec-cold-1",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=summary,
        detail_loaded=True,
    )
    get_full = AsyncMock(return_value=hydrated)
    monkeypatch.setattr(analysis_routes.store, "get_execution", lambda _id: cold_stub)
    monkeypatch.setattr(analysis_routes.store, "get_execution_full", get_full)
    monkeypatch.setattr(memory_routes.store, "get_execution", lambda _id: cold_stub)
    monkeypatch.setattr(memory_routes.store, "get_execution_full", get_full)

    res_a = await analysis_routes._execution("exec-cold-1")
    res_m = await memory_routes._execution("exec-cold-1")
    assert res_a.detail_loaded is True and res_a.summary is not None
    assert res_m.detail_loaded is True and res_m.summary is not None
    assert get_full.await_count == 2


@pytest.mark.asyncio
async def test_post_run_start_reanalysis_hydrates_cold_execution(monkeypatch):
    get_full = AsyncMock(return_value=None)
    monkeypatch.setattr(post_run.store, "get_execution", lambda _id: None)
    monkeypatch.setattr(post_run.store, "get_execution_full", get_full)
    with pytest.raises(LookupError):
        await post_run.start_reanalysis("exec-missing")
    get_full.assert_awaited_once_with("exec-missing")


def test_console_git_context_rejects_bool_files_changed():
    res = console_routes._sanitize_git_context(
        {"commits": [{"sha": "abcdef1", "files_changed": True}, {"sha": "1234567", "files_changed": 4}]}
    )
    assert res is not None
    assert res["commits"][0]["files_changed"] is None
    assert res["commits"][1]["files_changed"] == 4


def test_evidence_comparison_values_filters_bool_and_non_finite():
    ev = SimpleNamespace(
        requirements=SimpleNamespace(
            items=[
                SimpleNamespace(expected=True),
                SimpleNamespace(expected=float("nan")),
                SimpleNamespace(expected=200.0),
            ]
        ),
        configured_load={"threads": False, "duration_seconds": float("inf"), "ramp_up": 30},
        recorded_load=None,
        throughput_cap=None,
        baseline={"baseline": {"deltas": [{"baseline": float("-inf"), "target": 12.5}]}},
    )
    vals = evidence.comparison_values(ev)
    assert all(math.isfinite(value) for value in vals)
    assert 200.0 in vals and 12.5 in vals
    assert all(not isinstance(v, bool) for v in vals)
    assert True not in vals


def test_im_channels_feishu_bool_code_and_non_finite_numbers():
    adapter = im_channels.FeishuWebhookAdapter()
    ok_code, reason_code = adapter.check_response(200, json.dumps({"code": False, "msg": "bad"}))
    assert ok_code is False
    assert "code=False" in reason_code

    ok_sc, reason_sc = adapter.check_response(200, json.dumps({"StatusCode": False, "StatusMessage": "bad"}))
    assert ok_sc is False
    assert "StatusCode=False" in reason_sc

    assert im_channels._fmt_num(float("nan"), "ms") == "N/A"
    assert im_channels._fmt_num(float("inf"), "%") == "N/A"
    rendered = im_channels._format_finding(
        {
            "kind": "baseline_overall_regression",
            "metric": "p95",
            "baseline": 100.0,
            "target": 150.0,
            "delta_pct": float("nan"),
        }
    )
    assert "nan" not in rendered.lower()


def test_im_channels_large_int_renders_without_overflow():
    huge = 10**309
    assert im_channels._fmt_num(huge, "ms") == f"{huge}ms"
    rendered = im_channels._format_finding(
        {
            "kind": "baseline_overall_regression",
            "metric": "p95",
            "baseline": 100,
            "target": huge,
            "delta_pct": huge,
        }
    )
    assert rendered.startswith("Baseline p95: 100 -> 100000")


@pytest.mark.asyncio
async def test_recover_interrupted_isolates_hydration_errors(monkeypatch):
    bad = TestExecutionInfo(
        id="exec-bad",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        report_status="running",
        detail_loaded=False,
    )
    good = TestExecutionInfo(
        id="exec-good",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        report_status="running",
        detail_loaded=False,
    )
    good_full = good.model_copy(update={"detail_loaded": True})
    persisted: list[str] = []

    async def fake_get_full(exec_id: str):
        if exec_id == "exec-bad":
            raise ValueError("corrupt summary_data.per_label")
        return good_full

    async def fake_persist(execution):
        persisted.append(execution.id)

    fake_execs = {"exec-bad": bad, "exec-good": good}
    fake_store = SimpleNamespace(
        executions=fake_execs,
        get_execution=lambda eid: fake_execs.get(eid),
        get_execution_full=fake_get_full,
    )
    monkeypatch.setattr(post_run, "store", fake_store)
    from app.services import execution_lifecycle
    monkeypatch.setattr(execution_lifecycle, "persist_execution", fake_persist)

    await post_run.recover_interrupted()
    assert persisted == ["exec-good"]


@pytest.mark.asyncio
async def test_memory_routes_execution_rejects_deleted_cold_headline_and_allows_degraded_read(monkeypatch):
    from fastapi import HTTPException
    from app.api import memory_routes
    from app.models.schemas import TestExecutionInfo, TestExecutionStatus

    headline = TestExecutionInfo(
        id="exec-cold-del",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        detail_loaded=False,
    )
    state = {"live": headline}

    def fake_get(eid):
        return state["live"] if eid == "exec-cold-del" else None

    async def fake_full(_eid):
        state["live"] = None
        return None

    monkeypatch.setattr(memory_routes.store, "get_execution", fake_get)
    monkeypatch.setattr(memory_routes.store, "get_execution_full", fake_full)
    with pytest.raises(HTTPException) as exc:
        await memory_routes._execution("exec-cold-del")
    assert exc.value.status_code == 404

    state["live"] = headline

    async def failing_full(_eid):
        raise ValueError("corrupt detail")

    monkeypatch.setattr(memory_routes.store, "get_execution_full", failing_full)
    degraded = await memory_routes._execution("exec-cold-del", allow_degraded=True)
    assert degraded.id == "exec-cold-del"
