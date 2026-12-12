"""Regression tests for operations, evidence, and benchmark agent tool hardening."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.ai.agent.tools import benchmark as benchmark_tools
from app.services.ai.agent.tools import evidence as evidence_tools
from app.services.ai.agent.tools import operations as operations_tools


@pytest.mark.asyncio
async def test_list_executions_resolves_plan_name_and_duration(monkeypatch):
    fake_raw = {
        "executions": [
            {
                "id": "exec-1",
                "project_id": "proj-1",
                "test_plan_id": "plan-1",
                "status": "completed",
                "start_time": "2026-01-01T00:00:00+00:00",
                "end_time": "2026-01-01T00:01:30.500000+00:00",
                "report_status": "ready",
                "summary_data": {"total_requests": 100},
            }
        ],
        "total": 1,
    }
    monkeypatch.setattr(operations_tools.db_store, "list_executions", AsyncMock(return_value=fake_raw))
    from app.services import storage

    monkeypatch.setattr(
        storage.store,
        "get_test_plan",
        lambda pid: SimpleNamespace(name="Checkout Plan") if pid == "plan-1" else None,
    )

    res = await operations_tools.list_executions()
    assert len(res["executions"]) == 1
    item = res["executions"][0]
    assert item["test_plan_name"] == "Checkout Plan"
    assert item["duration_seconds"] == pytest.approx(90.5)


@pytest.mark.asyncio
async def test_list_capacity_searches_skips_invalid_json_filenames(monkeypatch, tmp_path):
    (tmp_path / ".tmp.json").write_text("{}", encoding="utf-8")
    (tmp_path / "bad name.json").write_text("{}", encoding="utf-8")
    (tmp_path / "valid_id.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(operations_tools.experiments, "_searches_dir", lambda: str(tmp_path))

    def fake_load(sid: str):
        if sid != "valid_id":
            raise ValueError(f"invalid id: {sid}")
        return SimpleNamespace(
            id="valid_id",
            plan_id="p1",
            project_id="proj",
            status="completed",
            created_at="2026-01-01T00:00:00",
            finished_at="2026-01-01T00:01:00",
            steps=[],
        )

    monkeypatch.setattr(operations_tools.experiments, "load_search", fake_load)

    res = await operations_tools.list_capacity_searches()
    assert res["total"] == 1
    assert res["searches"][0]["id"] == "valid_id"


@pytest.mark.asyncio
async def test_get_execution_evidence_uses_get_execution_full(monkeypatch):
    from app.services import evidence as evidence_svc
    from app.services import storage

    fake_summary = SimpleNamespace(total_requests=10)
    fake_exec = SimpleNamespace(id="exec-cold", summary=fake_summary)
    full_mock = AsyncMock(return_value=fake_exec)
    monkeypatch.setattr(storage.store, "get_execution_full", full_mock)

    fake_ev = MagicMock()
    fake_ev.model_dump.return_value = {"execution_id": "exec-cold", "server_metrics": None}
    monkeypatch.setattr(evidence_svc, "build_evidence", AsyncMock(return_value=fake_ev))
    monkeypatch.setattr(evidence_svc, "format_for_prompt", lambda ev: "prompt-summary")

    res = await evidence_tools.get_execution_evidence("exec-cold")
    full_mock.assert_awaited_once_with("exec-cold")
    assert res["summary_for_analysis"] == "prompt-summary"


@pytest.mark.asyncio
async def test_verify_report_claims_uses_get_execution_full(monkeypatch):
    from app.services import storage
    from app.services.ai.memory import fact_ledger

    full_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(storage.store, "get_execution_full", full_mock)
    monkeypatch.setattr(fact_ledger, "load", AsyncMock(return_value=None))

    res = await evidence_tools.verify_report_claims("exec-missing", "report")
    full_mock.assert_awaited_once_with("exec-missing")
    assert "not found" in res["error"].lower()


@pytest.mark.asyncio
async def test_benchmark_rejects_non_finite_optional_numeric_params(monkeypatch):
    from app.services.engines import async_stream_engine

    monkeypatch.setattr(
        async_stream_engine,
        "resolve_and_validate_stream_target_url",
        lambda url, **kw: (url, ["127.0.0.1"]),
    )

    with pytest.raises(ValueError, match="ramp_up_seconds"):
        await benchmark_tools.run_llm_benchmark(
            target_url="http://127.0.0.1:8000/v1/chat/completions",
            model="gpt-test",
            ramp_up_seconds=math.inf,
        )

    with pytest.raises(ValueError, match="max_tokens"):
        await benchmark_tools.run_llm_benchmark(
            target_url="http://127.0.0.1:8000/v1/chat/completions",
            model="gpt-test",
            max_tokens=math.nan,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="max_tools"):
        await benchmark_tools.inspect_mcp_server(
            target_url="http://127.0.0.1:8000/mcp",
            max_tools=math.nan,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="ramp_up_seconds"):
        await benchmark_tools.generate_mcp_test_plan(
            target_url="http://127.0.0.1:8000/mcp",
            tool_calls=[{"name": "ping", "arguments": {}}],
            ramp_up_seconds=math.inf,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="request_timeout_seconds"):
        await benchmark_tools.run_mcp_benchmark(
            target_url="http://127.0.0.1:8000/mcp",
            tool_calls=[{"name": "ping", "arguments": {}}],
            request_timeout_seconds=math.inf,
        )


@pytest.mark.asyncio
async def test_run_mcp_benchmark_jmeter_cleans_up_plan_on_submit_error(monkeypatch, tmp_path):
    from app.services import db_store, execution_lifecycle, mcp_benchmark, storage

    jmx_file = tmp_path / "mcp_test.jmx"
    jmx_file.write_text("<jmeterTestPlan/>", encoding="utf-8")

    monkeypatch.setattr(
        mcp_benchmark,
        "resolve_and_validate_mcp_target_url",
        lambda url, **kw: (url, ["127.0.0.1"]),
    )
    monkeypatch.setattr(
        benchmark_tools,
        "generate_mcp_test_plan",
        AsyncMock(
            return_value={
                "test_plan_id": "plan-orphan-1",
                "project_id": "default",
                "jmx_path": str(jmx_file),
            }
        ),
    )
    monkeypatch.setattr(
        execution_lifecycle.execution_lifecycle,
        "submit",
        AsyncMock(side_effect=RuntimeError("submit boom")),
    )
    del_mem = MagicMock(return_value=True)
    del_db = AsyncMock(return_value=True)
    monkeypatch.setattr(storage.store, "delete_test_plan", del_mem)
    monkeypatch.setattr(db_store.db_store, "delete_test_plan", del_db)
    monkeypatch.setattr(db_store.db_store, "list_executions", AsyncMock(return_value={"executions": []}))

    with pytest.raises(RuntimeError, match="submit boom"):
        await benchmark_tools.run_mcp_benchmark(
            target_url="http://127.0.0.1:8000/mcp",
            tool_calls=[{"name": "ping", "arguments": {}}],
            engine="jmeter",
        )

    del_mem.assert_called_once_with("plan-orphan-1")
    del_db.assert_awaited_once_with("plan-orphan-1")
    assert not jmx_file.exists()


@pytest.mark.asyncio
async def test_list_executions_leaves_duration_none_for_naive_timestamps(monkeypatch):
    fake_raw = {
        "executions": [
            {
                "id": "exec-naive",
                "project_id": "proj-1",
                "test_plan_id": "plan-1",
                "status": "completed",
                "start_time": "2026-01-01T00:00:00",
                "end_time": "2026-01-01T00:01:30",
                "report_status": "ready",
                "summary_data": {},
            }
        ],
        "total": 1,
    }
    monkeypatch.setattr(operations_tools.db_store, "list_executions", AsyncMock(return_value=fake_raw))
    res = await operations_tools.list_executions()
    assert res["executions"][0]["duration_seconds"] is None


@pytest.mark.asyncio
async def test_get_execution_evidence_falls_back_to_cached_headline_on_db_error(monkeypatch):
    from app.services import evidence as evidence_svc
    from app.services import storage

    fake_summary = SimpleNamespace(total_requests=25)
    cached_exec = SimpleNamespace(id="exec-cached", summary=fake_summary)
    monkeypatch.setattr(storage.store, "get_execution_full", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(
        storage.store,
        "get_execution",
        lambda eid: cached_exec if eid == "exec-cached" else None,
    )

    fake_ev = MagicMock()
    fake_ev.model_dump.return_value = {"execution_id": "exec-cached", "server_metrics": None}
    monkeypatch.setattr(evidence_svc, "build_evidence", AsyncMock(return_value=fake_ev))
    monkeypatch.setattr(evidence_svc, "format_for_prompt", lambda ev: "cached-summary")

    res = await evidence_tools.get_execution_evidence("exec-cached")
    assert res["summary_for_analysis"] == "cached-summary"


@pytest.mark.asyncio
async def test_run_mcp_benchmark_jmeter_preserves_editor_modified_plan_on_submit_error(monkeypatch, tmp_path):
    from app.services import db_store, execution_lifecycle, mcp_benchmark, storage

    jmx_file = tmp_path / "mcp_edited.jmx"
    jmx_file.write_text("<jmeterTestPlan>generated</jmeterTestPlan>", encoding="utf-8")

    monkeypatch.setattr(
        mcp_benchmark,
        "resolve_and_validate_mcp_target_url",
        lambda url, **kw: (url, ["127.0.0.1"]),
    )
    monkeypatch.setattr(
        benchmark_tools,
        "generate_mcp_test_plan",
        AsyncMock(
            return_value={
                "test_plan_id": "plan-edited-1",
                "project_id": "default",
                "jmx_path": str(jmx_file),
            }
        ),
    )

    async def fake_submit(*args, **kwargs):
        # Simulate concurrent editor save overwriting the JMX bytes before submit fails.
        jmx_file.write_text("<jmeterTestPlan>user-edited</jmeterTestPlan>", encoding="utf-8")
        raise RuntimeError("submit boom")

    monkeypatch.setattr(execution_lifecycle.execution_lifecycle, "submit", fake_submit)
    del_mem = MagicMock(return_value=True)
    del_db = AsyncMock(return_value=True)
    monkeypatch.setattr(storage.store, "delete_test_plan", del_mem)
    monkeypatch.setattr(db_store.db_store, "delete_test_plan", del_db)
    monkeypatch.setattr(db_store.db_store, "list_executions", AsyncMock(return_value={"executions": []}))

    with pytest.raises(RuntimeError, match="submit boom"):
        await benchmark_tools.run_mcp_benchmark(
            target_url="http://127.0.0.1:8000/mcp",
            tool_calls=[{"name": "ping", "arguments": {}}],
            engine="jmeter",
        )

    del_db.assert_not_awaited()
    del_mem.assert_not_called()
    assert jmx_file.exists()
    assert "user-edited" in jmx_file.read_text(encoding="utf-8")
