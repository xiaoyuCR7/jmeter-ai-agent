"""Regression tests for cold-execution hydration in AI tools/analysis and MCP JMeter production confirmation."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.schemas import DetailedTestSummary as RunSummary, TestExecutionStatus


def _make_execution(
    exec_id: str,
    *,
    project_id: str = "p1",
    test_plan_id: str = "plan-1",
    report_dir: str | None = "/tmp/reports/e1",
    total_requests: int = 100,
    avg_rt: float = 42.0,
    start_time: datetime | None = None,
):
    summary = RunSummary(
        total_requests=total_requests,
        success_count=total_requests,
        error_count=0,
        error_rate=0.0,
        avg_response_time=avg_rt,
        min_response_time=10.0,
        max_response_time=120.0,
        throughput=50.0,
        received_bytes_per_sec=1024.0,
        sent_bytes_per_sec=512.0,
        percentiles={"p50": 40.0, "p90": 80.0, "p95": 95.0, "p99": 110.0},
    )
    return SimpleNamespace(
        id=exec_id,
        project_id=project_id,
        test_plan_id=test_plan_id,
        status=TestExecutionStatus.COMPLETED,
        progress=100,
        start_time=start_time or datetime(2026, 1, 1, tzinfo=timezone.utc),
        end_time=datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc),
        report_dir=report_dir,
        log_path=None,
        jmx_path=None,
        error_message=None,
        report_status="ready",
        report_error=None,
        resource_snapshot_pre=None,
        resource_snapshot_post=None,
        context_snapshot={"environment_id": "env-1"},
        summary=summary,
    )


@pytest.mark.asyncio
async def test_get_execution_status_hydrates_cold_execution(monkeypatch):
    from app.services.ai.agent.tools.jmeter import get_execution_status
    import app.services.storage as storage_mod

    cold = _make_execution("exec-cold-1")
    fake_store = SimpleNamespace(
        get_execution=lambda _eid: None,
        get_execution_full=AsyncMock(return_value=cold),
    )
    monkeypatch.setattr(storage_mod, "store", fake_store)

    res = await get_execution_status("exec-cold-1")
    assert res["execution_id"] == "exec-cold-1"
    assert res["status"] == "completed"
    assert res["summary"]["total_requests"] == 100
    fake_store.get_execution_full.assert_awaited_once_with("exec-cold-1")


@pytest.mark.asyncio
async def test_get_execution_status_falls_back_when_full_lookup_raises(monkeypatch):
    from app.services.ai.agent.tools.jmeter import get_execution_status
    import app.services.storage as storage_mod

    hot = _make_execution("exec-hot-1")
    fake_store = SimpleNamespace(
        get_execution=lambda eid: hot if eid == "exec-hot-1" else None,
        get_execution_full=AsyncMock(side_effect=RuntimeError("db down")),
    )
    monkeypatch.setattr(storage_mod, "store", fake_store)

    res = await get_execution_status("exec-hot-1")
    assert res["execution_id"] == "exec-hot-1"
    assert res["status"] == "completed"


@pytest.mark.asyncio
async def test_analysis_agent_hydrates_cold_execution_for_tools_and_recall(monkeypatch):
    from app.services.ai.agents.analysis_agent import AnalysisAgent
    from app.services.ai.agents.analysis_agent import AgentResult
    import app.services.storage as storage_mod
    import app.services.ai.agents.analysis_agent as aa_mod

    cold = _make_execution("exec-cold-analysis")
    fake_store = SimpleNamespace(
        get_execution=lambda _eid: None,
        get_execution_full=AsyncMock(return_value=cold),
        executions={},
    )
    monkeypatch.setattr(storage_mod, "store", fake_store)

    recall_mock = AsyncMock(return_value=aa_mod.analysis_context.Recall(text="remembered note"))
    monkeypatch.setattr(aa_mod.analysis_context, "recall", recall_mock)

    agent = AnalysisAgent(SimpleNamespace())

    async def fake_answer_from_evidence(**kwargs):
        # Verify tools were registered from the cold execution in run_analysis
        assert len(agent.tools.list_tools()) > 0
        return {"success": True, "output": "ok"}

    monkeypatch.setattr(agent, "answer_from_evidence", fake_answer_from_evidence)
    res = await agent.run_analysis(
        task="check run",
        evidence={
            "execution_id": "exec-cold-analysis",
            "jtl_path": "/tmp/result.jtl",
            "module": "orders",
            "version": "1.0",
            "test_type": "load",
            "context_scope": "scope-1",
        },
    )
    assert res.success is True
    assert fake_store.get_execution_full.await_count >= 1

    # Also test answer_from_evidence uses get_execution_full for recall
    agent2 = AnalysisAgent(SimpleNamespace())
    fake_fact = SimpleNamespace(
        context_scope="",
        total_requests=100,
        model_dump=lambda: {"total_requests": 100},
    )
    monkeypatch.setattr(agent2, "_build_fact_sheet", AsyncMock(return_value=fake_fact))
    monkeypatch.setattr(agent2, "_collect_evidence", AsyncMock(return_value=None))
    monkeypatch.setattr(agent2, "_build_base_task", lambda *a, **kw: "base")
    monkeypatch.setattr(
        "app.services.ai.memory.provenance.load_execution_scope",
        AsyncMock(return_value="scope-1"),
    )

    async def fake_runner(_prompt: str):
        return AgentResult(True, "q", output="answer text")

    ans = await agent2.answer_from_evidence(
        jtl_path="/tmp/result.jtl",
        execution_id="exec-cold-analysis",
        module="orders",
        user_task="why slow?",
        _runner=fake_runner,
    )
    assert ans["success"] is True
    recall_mock.assert_awaited_once_with(cold)


@pytest.mark.asyncio
async def test_run_scope_list_runs_and_compare_hydrate_cold_runs(monkeypatch, tmp_path):
    from app.services.ai.agent.tools.run_scope import run_tools
    import app.services.storage as storage_mod
    import app.services.db_store as db_store_mod
    import app.services.ai.agent.tools.resource as resource_mod
    import app.services.ai.agent.tools.run_scope as run_scope_mod

    current = _make_execution(
        "exec-curr",
        report_dir=str(tmp_path / "curr"),
        start_time=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    cold_other = _make_execution(
        "exec-cold-prev",
        report_dir=str(tmp_path / "prev"),
        start_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    cold_no_dir = _make_execution(
        "exec-no-dir",
        report_dir=None,
        start_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    fake_store = SimpleNamespace(
        executions={"exec-curr": current},
        get_execution=lambda eid: current if eid == "exec-curr" else None,
        get_execution_full=AsyncMock(
            side_effect=lambda eid: {
                "exec-cold-prev": cold_other,
                "exec-no-dir": cold_no_dir,
            }.get(eid)
        ),
    )
    fake_db = SimpleNamespace(
        list_executions=AsyncMock(return_value={"executions": [{"id": "exec-cold-prev"}], "total": 1})
    )
    monkeypatch.setattr(storage_mod, "store", fake_store)
    monkeypatch.setattr(db_store_mod, "db_store", fake_db)
    monkeypatch.setattr(run_scope_mod, "_jtl", lambda ex: f"{ex.report_dir}/result.jtl")
    compare_mock = AsyncMock(return_value={"diff": "ok"})
    monkeypatch.setattr(resource_mod, "compare_runs", compare_mock)

    tools = {t.name: t.handler for t in run_tools(current)}

    listed = await tools["list_runs"](limit=5)
    assert [r["execution_id"] for r in listed["runs"]] == ["exec-cold-prev"]

    compared = await tools["compare_with_run"]("exec-cold-prev")
    assert compared == {"diff": "ok"}
    compare_mock.assert_awaited_once()

    missing_dir = await tools["compare_with_run"]("exec-no-dir")
    assert "error" in missing_dir


@pytest.mark.asyncio
async def test_evidence_verify_report_claims_hydrates_cold_reference_run(monkeypatch):
    from app.services.ai.agent.tools.evidence import verify_report_claims
    import app.services.storage as storage_mod
    import app.services.evidence as evidence_svc_mod

    current = _make_execution("exec-curr-ev", total_requests=200, avg_rt=55.0)
    cold_ref = _make_execution("exec-cold-ref", total_requests=150, avg_rt=33.5)

    fake_store = SimpleNamespace(
        executions={"exec-curr-ev": current},
        get_execution=lambda eid: current if eid == "exec-curr-ev" else None,
        get_execution_full=AsyncMock(
            side_effect=lambda eid: {"exec-curr-ev": current, "exec-cold-ref": cold_ref}.get(eid)
        ),
    )
    monkeypatch.setattr(storage_mod, "store", fake_store)

    fake_ev = SimpleNamespace(
        requirements=SimpleNamespace(items=[]),
        throughput_cap=None,
        baseline={"previous": {"execution_id": "exec-cold-ref", "deltas": [], "transactions": []}},
    )
    monkeypatch.setattr(evidence_svc_mod, "build_evidence", AsyncMock(return_value=fake_ev))

    res = await verify_report_claims("exec-curr-ev", "Previous run avg was 33.5ms.")
    assert isinstance(res, dict)
    # get_execution_full must have been awaited for exec-cold-ref
    awaited_ids = [call.args[0] for call in fake_store.get_execution_full.await_args_list]
    assert "exec-cold-ref" in awaited_ids


@pytest.mark.asyncio
async def test_mcp_jmeter_benchmark_handles_production_confirmation(monkeypatch):
    from app.services.ai.agent.tools.benchmark import _submit_jmeter_with_production_confirmation
    from app.services.jmeter.environment import ProductionRunNeedsConfirmation
    import app.services.execution_lifecycle as lifecycle_mod
    import app.services.confirmations as conf_mod
    import app.services.storage as storage_mod
    from app.core.config import settings

    monkeypatch.setattr(settings, "DEPLOY_MODE", "local")
    monkeypatch.setattr(settings, "POLICY_FILE", "")

    fake_exec = _make_execution("exec-prod-ok")
    submit_mock = AsyncMock(
        side_effect=[
            ProductionRunNeedsConfirmation("prod", "https://prod.example.com", 5),
            fake_exec,
        ]
    )
    monkeypatch.setattr(lifecycle_mod.execution_lifecycle, "submit", submit_mock)
    monkeypatch.setattr(
        lifecycle_mod,
        "active_environment",
        lambda _p: ("env-prod", SimpleNamespace(kind="production", base_url="https://prod.example.com")),
    )
    monkeypatch.setattr(storage_mod, "store", SimpleNamespace(get_project=lambda _pid: None))
    ask_mock = AsyncMock(return_value="approved")
    monkeypatch.setattr(conf_mod.confirmations, "ask", ask_mock)

    result = await _submit_jmeter_with_production_confirmation(
        "run_mcp_benchmark",
        "/tmp/plan.jmx",
        target_url="https://prod.example.com/mcp",
        test_plan_id="plan-1",
        project_id="p1",
    )
    assert result.id == "exec-prod-ok"
    assert submit_mock.await_count == 2
    assert submit_mock.await_args_list[1].kwargs["confirm_production"] is True
    ask_mock.assert_awaited_once()
