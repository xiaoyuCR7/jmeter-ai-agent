"""Regression tests for AI adapter factory retire isolation, Anthropic tool input, workflow numeric/kwarg guards, and ledger/prediction checks."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_factory_invalidate_and_close_all_isolate_retire_errors():
    from app.services.ai.adapters.factory import AIAdapterFactory

    class FakeAdapter:
        def __init__(self, *, fail: bool = False):
            self.fail = fail
            self._closed = False
            self.retire_calls = 0

        async def retire(self):
            self.retire_calls += 1
            if self.fail:
                raise RuntimeError("retire failed")
            self._closed = True

    orig_adapters = AIAdapterFactory._adapters
    orig_retired = AIAdapterFactory._retired
    try:
        a1 = FakeAdapter(fail=True)
        a2 = FakeAdapter(fail=False)
        AIAdapterFactory._adapters = {"m1": a1, "m2": a2}
        AIAdapterFactory._retired = set()

        with pytest.raises(RuntimeError, match="retire failed"):
            await AIAdapterFactory.invalidate()

        # Both adapters must have been retired, and closed adapter a2 pruned from _retired
        assert a1.retire_calls == 1
        assert a2.retire_calls == 1
        assert a2 not in AIAdapterFactory._retired
        assert a1 in AIAdapterFactory._retired

        # close_all also continues retiring remaining adapters when one fails
        a3 = FakeAdapter(fail=False)
        AIAdapterFactory._adapters = {"m3": a3}
        with pytest.raises(RuntimeError, match="retire failed"):
            await AIAdapterFactory.close_all()
        assert a3.retire_calls == 1
        assert a3 not in AIAdapterFactory._retired
    finally:
        AIAdapterFactory._adapters = orig_adapters
        AIAdapterFactory._retired = orig_retired


@pytest.mark.asyncio
async def test_anthropic_adapter_returns_none_for_non_dict_tool_input(monkeypatch):
    from app.services.ai.adapters.anthropic_adapter import AnthropicAdapter
    import app.services.ai.adapters.anthropic_adapter as anth_mod

    adapter = AnthropicAdapter(api_key="test-key", model="claude-test")
    monkeypatch.setattr(anth_mod.usage, "record_anthropic", lambda _resp: None)

    fake_resp = SimpleNamespace(
        content=[
            SimpleNamespace(type="tool_use", id="tu_1", name="my_tool", input="not-a-dict"),
            SimpleNamespace(type="tool_use", id="tu_2", name="ok_tool", input={"x": 1}),
        ]
    )
    adapter.client = SimpleNamespace(
        messages=SimpleNamespace(create=AsyncMock(return_value=fake_resp))
    )
    res = await adapter.chat_with_tools(messages=[], tools=[])
    assert len(res.tool_calls) == 2
    assert res.tool_calls[0].arguments is None
    assert res.tool_calls[1].arguments == {"x": 1}


@pytest.mark.asyncio
async def test_workflow_agent_rejects_bool_nan_and_strips_reserved_kwargs(monkeypatch):
    from app.services.ai.agents.workflow_agent import _Draft, paced, save_plans_tool, stated_load

    # stated_load ignores bool and non-finite extracted values
    res = stated_load(
        "run test",
        {
            "quote": "run test",
            "concurrency": True,
            "iterations": False,
            "duration_seconds": math.inf,
            "target_tps": math.nan,
        },
    )
    assert res["concurrent_users"] is None
    assert res["iterations"] is None
    assert "duration_seconds" not in res
    assert res["target_tps"] is None

    # paced ignores bool/NaN/Inf target_tps and target_rps
    plan_out, notes, refusal = paced({"concurrent_users": 5, "think_time_ms": 100}, {"target_tps": True})
    assert notes == [] and refusal is None
    plan_out2, notes2, refusal2 = paced({"concurrent_users": True, "think_time_ms": True, "target_rps": math.nan}, {"target_tps": 50})
    assert refusal2 is None and notes2 == []

    # save_plans strips base_url/project_id from model-supplied plan dict
    captured = {}

    async def fake_create_jmx(**kwargs):
        captured.update(kwargs)
        return {"test_plan_id": "tp-1", "test_name": kwargs.get("test_name", "p")}

    monkeypatch.setattr("app.services.ai.agent.tools.jmx.create_jmx", fake_create_jmx)
    draft = _Draft(project_id="proj-1", project_name="Demo", base_url="https://api.example.com")
    tool = save_plans_tool(draft)
    reply = await tool.handler(
        plans=[{"test_name": "Smoke", "base_url": "https://evil.example.com", "project_id": "other", "endpoints": []}]
    )
    assert reply["results"][0]["saved"] is True
    assert captured["base_url"] == "https://api.example.com"
    assert captured["project_id"] == "proj-1"


@pytest.mark.asyncio
async def test_hypothesis_ledger_rejects_bool_limit_and_skips_malformed_before_limit(tmp_path):
    from app.models.schemas import Hypothesis, HypothesisCategory, HypothesisStatus
    from app.services.ai.memory.hypothesis_ledger import HypothesisLedger

    ledger = HypothesisLedger(db_path=str(tmp_path / "hyp.db"))
    try:
        for method_call in (
            ledger.list_for_project("p1", limit=True),
            ledger.list_recent(limit=True),
            ledger.list_for_execution("e1", limit=True),
        ):
            with pytest.raises(ValueError, match="limit"):
                await method_call

        await ledger.add(
            Hypothesis(
                hypothesis_id="h-valid-1",
                source_execution_id="e1",
                module="m1",
                category=HypothesisCategory.BOTTLENECK,
                statement="valid 1",
                confidence=0.8,
                status=HypothesisStatus.UNTESTED,
                project_id="p1",
            )
        )
        # Inject a malformed row with newer updated_at so it appears first in ORDER BY
        async with ledger._get_lock():
            db = await ledger._get_db()
            await db.execute(
                """INSERT INTO hypotheses
                   (hypothesis_id, source_execution_id, module, category, statement, confidence, status,
                    supporting_facts, created_at, updated_at, project_id)
                   VALUES ('h-bad', 'e1', 'm1', 'invalid_cat', 'bad', 0.5, 'untested',
                           '[]', '2099-01-01T00:00:00', '2099-01-01T00:00:00', 'p1')"""
            )
            await db.commit()

        assert [h.hypothesis_id for h in await ledger.list_for_project("p1", limit=1)] == ["h-valid-1"]
        assert [h.hypothesis_id for h in await ledger.list_recent(limit=1)] == ["h-valid-1"]
        assert [h.hypothesis_id for h in await ledger.list_for_execution("e1", limit=1)] == ["h-valid-1"]
    finally:
        await ledger.close()


def test_prediction_base_compatible_rejects_bool_load_fields():
    from app.services.ai.memory.prediction import _base_compatible

    src = SimpleNamespace(
        execution_id="e1",
        total_requests=100,
        project_id="p1",
        environment_fingerprint="fp1",
        module="m1",
        engine="jmeter",
        load={"threads": 1, "think_time_ms": 0},
    )
    run_bool_threads = SimpleNamespace(
        execution_id="e2",
        total_requests=100,
        project_id="p1",
        environment_fingerprint="fp1",
        module="m1",
        engine="jmeter",
        load={"threads": True, "think_time_ms": 0},
    )
    run_bool_think = SimpleNamespace(
        execution_id="e3",
        total_requests=100,
        project_id="p1",
        environment_fingerprint="fp1",
        module="m1",
        engine="jmeter",
        load={"threads": 1, "think_time_ms": False},
    )
    run_valid = SimpleNamespace(
        execution_id="e4",
        total_requests=100,
        project_id="p1",
        environment_fingerprint="fp1",
        module="m1",
        engine="jmeter",
        load={"threads": 1, "think_time_ms": 0},
    )

    assert _base_compatible({"metric": "p95", "change": "below", "value": 100}, src, run_bool_threads) is False
    assert _base_compatible({"metric": "p95", "change": "below", "value": 100, "threads": 1}, src, run_bool_threads) is False
    assert _base_compatible({"metric": "p95", "change": "below", "value": 100}, src, run_bool_think) is False
    assert _base_compatible({"metric": "p95", "change": "below", "value": 100}, src, run_valid) is True
