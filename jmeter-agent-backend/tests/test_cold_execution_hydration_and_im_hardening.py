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
    from app.services.storage import ExecutionCache

    headline = TestExecutionInfo(
        id="exec-cold-del",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        detail_loaded=False,
    )

    sync_loader_calls = []

    def record_sync_loader(eid):
        sync_loader_calls.append(eid)
        return None

    cache = ExecutionCache(loader=record_sync_loader, hot_limit=8)
    cache.add_headline("exec-cold-del", headline)

    async def fake_full(_eid):
        del cache["exec-cold-del"]
        return None

    monkeypatch.setattr(memory_routes.store, "_executions", cache)
    monkeypatch.setattr(memory_routes.store, "get_execution_full", fake_full)
    with pytest.raises(HTTPException) as exc:
        await memory_routes._execution("exec-cold-del")
    assert exc.value.status_code == 404

    assert sync_loader_calls == []


@pytest.mark.asyncio
async def test_reanalyze_skips_record_hypotheses_when_execution_id_reused(monkeypatch):
    from datetime import datetime, timedelta
    from app.models.schemas import ReportAnalysis
    from app.services.ai.memory import fact_ledger

    old_start = datetime(2026, 1, 1, 10, 0, 0)
    old_exec = TestExecutionInfo(
        id="exec-reused",
        project_id="proj-old",
        test_plan_id="plan-old",
        jmx_path="/tmp/old.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=old_start,
        report_status="running",
    )
    replacement_exec = TestExecutionInfo(
        id="exec-reused",
        project_id="proj-new",
        test_plan_id="plan-new",
        jmx_path="/tmp/new.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=old_start + timedelta(minutes=5),
        report_status="completed",
    )

    async def fake_write_analysis(execution, _ai_model, _lang):
        execution.ai_analysis = ReportAnalysis(analysis_status="completed", overall_assessment="ok", conclusion="ok")
        return True

    recorded = []

    async def fake_record_hypotheses(execution, fact):
        recorded.append((execution.id, fact))

    async def fake_fact_load(_eid):
        return SimpleNamespace(project_id="proj-old", module="plan-old")

    monkeypatch.setattr(post_run, "_write_analysis", fake_write_analysis)
    monkeypatch.setattr(post_run, "record_hypotheses", fake_record_hypotheses)
    monkeypatch.setattr(fact_ledger, "load", fake_fact_load)
    async def fake_full(eid): return replacement_exec if eid == "exec-reused" else None
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)

    await post_run._reanalyze(old_exec, ai_model=None)
    assert old_exec.report_status == "completed"
    assert recorded == []


@pytest.mark.asyncio
async def test_reanalyze_preserves_completed_status_and_emits_when_hypothesis_insert_fails(tmp_path, monkeypatch):
    from datetime import datetime
    from app.models.schemas import ReportAnalysis
    from app.services import execution_lifecycle
    from app.services.ai.memory import fact_ledger

    exec_info = TestExecutionInfo(
        id="exec-hyp-fail",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        report_dir=str(tmp_path),
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 10, 0, 0),
        report_status="running",
    )

    async def fake_write_analysis(execution, _ai_model, _lang):
        execution.ai_analysis = ReportAnalysis(analysis_status="completed", overall_assessment="ok", conclusion="ok")
        return True

    async def fake_persist(_execution):
        return True

    async def fake_fact_load(_eid):
        return SimpleNamespace(project_id="proj-1", module="plan-1")

    async def failing_record_hypotheses(_execution, _fact):
        raise RuntimeError("sqlite insert failed")

    emitted = []

    async def fake_emit(event, payload):
        emitted.append((event, payload.id, payload.report_status))

    monkeypatch.setattr(post_run, "_write_analysis", fake_write_analysis)
    monkeypatch.setattr(execution_lifecycle, "persist_execution", fake_persist)
    monkeypatch.setattr(post_run, "record_hypotheses", failing_record_hypotheses)
    monkeypatch.setattr(fact_ledger, "load", fake_fact_load)
    monkeypatch.setattr(post_run.execution_lifecycle, "emit", fake_emit)
    async def fake_full(eid): return exec_info if eid == "exec-hyp-fail" else None
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)

    await post_run._reanalyze(exec_info, ai_model=None)
    assert exec_info.report_status == "completed"
    assert emitted == [("analysis_completed", "exec-hyp-fail", "completed")]


@pytest.mark.asyncio
async def test_reanalyze_updates_hypotheses_only_after_the_report_is_saved(tmp_path, monkeypatch):
    from datetime import datetime
    from app.models.schemas import ReportAnalysis
    from app.services import execution_lifecycle
    from app.services.ai.memory import fact_ledger

    exec_info = TestExecutionInfo(
        id="exec-order",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        report_dir=str(tmp_path),
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 10, 0, 0),
        report_status="running",
    )
    order = []

    async def fake_write_analysis(execution, _ai_model, _lang):
        execution.ai_analysis = ReportAnalysis(analysis_status="completed", overall_assessment="ok", conclusion="ok")
        return True

    async def fake_persist(_execution):
        order.append("persist")

    async def fake_record(_execution, _fact):
        order.append("record")

    async def fake_fact_load(_eid):
        return SimpleNamespace(project_id="proj-1", module="plan-1")

    monkeypatch.setattr(post_run, "_write_analysis", fake_write_analysis)
    monkeypatch.setattr(execution_lifecycle, "persist_execution", fake_persist)
    monkeypatch.setattr(post_run, "record_hypotheses", fake_record)
    monkeypatch.setattr(fact_ledger, "load", fake_fact_load)
    async def fake_full(eid):
        return exec_info if eid == "exec-order" else None
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)
    monkeypatch.setattr(post_run.execution_lifecycle, "emit", AsyncMock())

    await post_run._reanalyze(exec_info, ai_model=None)
    assert order == ["persist", "record"]


@pytest.mark.asyncio
async def test_reanalyze_does_not_record_hypotheses_if_the_run_disappears_during_load(tmp_path, monkeypatch):
    from datetime import datetime
    from app.models.schemas import ReportAnalysis
    from app.services import execution_lifecycle
    from app.services.ai.memory import fact_ledger

    exec_info = TestExecutionInfo(
        id="exec-gone",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        report_dir=str(tmp_path),
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 10, 0, 0),
        report_status="running",
    )
    loaded = {"done": False}
    recorded = []

    async def fake_write_analysis(execution, _ai_model, _lang):
        execution.ai_analysis = ReportAnalysis(analysis_status="completed", overall_assessment="ok", conclusion="ok")
        return True

    async def fake_load(_eid):
        loaded["done"] = True
        return SimpleNamespace(project_id="proj-1", module="plan-1")

    async def fake_full(_eid):
        return None if loaded["done"] else exec_info

    async def fake_record(_execution, _fact):
        recorded.append("record")

    monkeypatch.setattr(post_run, "_write_analysis", fake_write_analysis)
    monkeypatch.setattr(execution_lifecycle, "persist_execution", AsyncMock())
    monkeypatch.setattr(post_run, "record_hypotheses", fake_record)
    monkeypatch.setattr(fact_ledger, "load", fake_load)
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)
    monkeypatch.setattr(post_run.execution_lifecycle, "emit", AsyncMock())

    await post_run._reanalyze(exec_info, ai_model=None)
    assert loaded["done"] is True
    assert recorded == []


@pytest.mark.asyncio
async def test_start_reanalysis_rejects_mismatched_project_or_plan_identity(monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import execution_lifecycle, post_run

    exec_info = TestExecutionInfo(
        id="exec-reused-id",
        project_id="proj-other",
        test_plan_id="plan-other",
        jmx_path="/tmp/other.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=DetailedTestSummary(
            total_requests=10,
            failed_requests=0,
            error_rate=0.0,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            throughput=5.0,
            received_bytes_per_sec=0.0,
            sent_bytes_per_sec=0.0,
        ),
    )
    persist_mock = AsyncMock()
    async def fake_full(eid): return exec_info if eid == "exec-reused-id" else None
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)
    monkeypatch.setattr(execution_lifecycle, "persist_execution", persist_mock)

    with pytest.raises(LookupError) as exc_proj:
        await post_run.start_reanalysis(
            "exec-reused-id",
            expected_project_id="proj-expected",
            expected_test_plan_id="plan-other",
        )
    assert exc_proj.value.args == ("exec-reused-id",)

    with pytest.raises(LookupError) as exc_plan:
        await post_run.start_reanalysis(
            "exec-reused-id",
            expected_project_id="proj-other",
            expected_test_plan_id="plan-expected",
        )
    assert exc_plan.value.args == ("exec-reused-id",)
    persist_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_reanalysis_skips_markdown_restore_when_execution_deleted_during_persist(monkeypatch, tmp_path):
    from app.models.schemas import ReportAnalysis
    from app.services import execution_lifecycle, post_run

    report_dir = tmp_path / "exec-fail-persist"
    report_dir.mkdir()
    md_path = report_dir / "ai_analysis.md"
    md_path.write_text("# old failed report", encoding="utf-8")

    exec_info = TestExecutionInfo(
        id="exec-fail-persist",
        project_id="proj-old",
        test_plan_id="plan-old",
        jmx_path="/tmp/old.jmx",
        report_dir=str(report_dir),
        status=TestExecutionStatus.COMPLETED,
        summary=DetailedTestSummary(
            total_requests=10,
            failed_requests=0,
            error_rate=0.0,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            throughput=5.0,
            received_bytes_per_sec=0.0,
            sent_bytes_per_sec=0.0,
        ),
        ai_analysis=ReportAnalysis(
            overall_assessment="failed",
            conclusion="old failed",
            analysis_status="failed",
        ),
    )
    state = {"current": exec_info}

    async def fail_persist(_execution):
        state["current"] = None
        md_path.write_text("# successor report", encoding="utf-8")
        raise LookupError("deleted")

    async def fake_full(eid): return state["current"] if eid == "exec-fail-persist" else None
    monkeypatch.setattr(post_run.store, "get_execution_full", fake_full)
    monkeypatch.setattr(execution_lifecycle, "persist_execution", fail_persist)

    with pytest.raises(LookupError):
        await post_run.start_reanalysis("exec-fail-persist")
    assert md_path.read_text(encoding="utf-8") == "# successor report"
