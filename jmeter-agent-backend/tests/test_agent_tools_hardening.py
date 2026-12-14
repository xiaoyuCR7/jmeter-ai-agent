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
    # Ensure mcp_benchmark binds the real validator before monkeypatching async_stream_engine.
    from app.services import mcp_benchmark  # noqa: F401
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
        "peek_execution",
        lambda eid: cached_exec if eid == "exec-cached" else None,
    )

    fake_ev = MagicMock()
    fake_ev.model_dump.return_value = {"execution_id": "exec-cached", "server_metrics": None}
    monkeypatch.setattr(evidence_svc, "build_evidence", AsyncMock(return_value=fake_ev))
    monkeypatch.setattr(evidence_svc, "format_for_prompt", lambda ev: "cached-summary")

    res = await evidence_tools.get_execution_evidence("exec-cached")
    assert res["summary_for_analysis"] == "cached-summary"


@pytest.mark.asyncio
async def test_get_execution_full_does_not_republish_evicted_execution_after_deletion(monkeypatch):
    from app.services import db_store as db_store_mod
    from app.services import storage

    cache = storage.ExecutionCache(loader=lambda eid: None, hot_limit=4)
    cache.add_headline("exec-del", SimpleNamespace(id="exec-del", detail_loaded=False))
    monkeypatch.setattr(storage.store, "_executions", cache)

    async def fake_db_get(eid: str):
        # Simulate concurrent project deletion evicting the run while DB read is in flight.
        cache.pop(eid, None)
        return {"id": eid, "project_id": "proj-1", "test_plan_id": "plan-1", "status": "completed"}

    monkeypatch.setattr(db_store_mod.db_store, "get_execution", fake_db_get)
    monkeypatch.setattr(
        storage.SharedStore,
        "_execution_value",
        staticmethod(lambda row: SimpleNamespace(id=row["id"], status="completed", detail_loaded=True)),
    )

    loaded = await storage.store.get_execution_full("exec-del")
    assert loaded is not None and loaded.id == "exec-del"
    assert "exec-del" not in cache
