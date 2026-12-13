import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.ai.adapters.base import AIChatMessage, ToolCallRequest, ToolCallResponse
from app.services.ai.adapters.openai_adapter import OpenAIAdapter
from app.services.ai.agent.loop import tool_loop
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.ai.agents.analysis_agent import AnalysisAgent
from app.services.ai.agents.watchdog_agent import _extract_summary_metrics
from app.services.ai.agents.workflow_agent import WorkflowAgent, _Draft, save_plans_tool


def test_openai_adapter_handles_null_tool_arguments():
    adapter = OpenAIAdapter(api_key="test-key", model="gpt-4o-mini")
    fake_tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="ping", arguments=None),
    )
    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[fake_tc]))],
        usage=None,
    )
    with patch.object(adapter, "_create", new=AsyncMock(return_value=fake_resp)):
        result = asyncio.run(adapter.chat_with_tools([AIChatMessage(role="user", content="hi")], []))
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id == "call_1"
    assert result.tool_calls[0].arguments is None


def test_tool_loop_records_cancelled_tool_results_on_cancellation():
    recorded = []

    class FakeAdapter:
        context_budget = 32000
        max_tokens = 32000

        async def chat_with_tools(self, messages, tools, **kwargs):
            return ToolCallResponse(
                text="",
                tool_calls=[
                    ToolCallRequest(id="tc1", name="slow_tool", arguments={}),
                    ToolCallRequest(id="tc2", name="slow_tool", arguments={}),
                ],
            )

        def estimate_tokens(self, text: str) -> int:
            return len(text) // 4

        def _truncate_messages(self, msgs, max_tokens=0):
            return msgs

    async def slow_tool():
        raise asyncio.CancelledError()

    registry = ToolRegistry()
    registry.register(Tool("slow_tool", "slow", {"type": "object", "properties": {}}, slow_tool))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            tool_loop(
                adapter=FakeAdapter(),
                tools=registry,
                messages=[AIChatMessage(role="user", content="run")],
                max_rounds=2,
                record=recorded.append,
            )
        )

    tool_msgs = [m for m in recorded if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["tc1", "tc2"]
    assert all(json.loads(m.content)["error"] == "Not executed: cancelled" for m in tool_msgs)


def test_analysis_agent_does_not_accumulate_system_prompt():
    class DummyAdapter:
        context_budget = 32000

        def estimate_tokens(self, text: str) -> int:
            return len(text) // 4

    agent = AnalysisAgent(DummyAdapter())
    base_len = len(agent.system_prompt)

    ev = {
        "execution_id": "e1",
        "jtl_path": "/tmp/x.jtl",
        "module": "p1",
        "version": "1",
        "test_type": "load",
        "context_scope": "p1",
    }

    with patch.object(agent, "answer_from_evidence", new=AsyncMock(return_value={"success": True, "output": "ok"})):
        asyncio.run(agent.run_analysis("q1", ev, lang="en"))
        first_prompt = agent.system_prompt
        asyncio.run(agent.run_analysis("q2", ev, lang="zh-CN"))
        second_prompt = agent.system_prompt

    assert len(first_prompt) > base_len
    assert first_prompt.count(agent._base_system_prompt) == 1
    assert second_prompt.count(agent._base_system_prompt) == 1
    assert len(second_prompt) < len(first_prompt) + 200


def test_workflow_save_plans_isolates_pacing_type_error():
    draft = _Draft(project_id="p1", project_name="P", base_url="https://example.com")

    async def fake_create_jmx(**kwargs):
        return {"test_plan_id": "tp-ok", "requests": 1}

    bad_plan = {
        "test_name": "Bad",
        "concurrent_users": "30",
        "think_time_ms": 100,
        "endpoints": [{"name": "a", "method": "GET", "path": "/a"}],
    }
    good_plan = {
        "test_name": "Good",
        "concurrent_users": 10,
        "think_time_ms": 0,
        "target_rps": 100,
        "endpoints": [{"name": "b", "method": "GET", "path": "/b"}],
    }

    from app.services.ai.agents import workflow_agent as wf_mod
    real_paced = wf_mod.paced

    def flaky_paced(plan, load, en=False):
        if plan.get("test_name") == "Bad":
            raise TypeError("unexpected non-numeric concurrent_users")
        return real_paced(plan, load, en)

    with (
        patch("app.services.ai.agent.tools.jmx.create_jmx", side_effect=fake_create_jmx),
        patch.object(wf_mod, "paced", side_effect=flaky_paced),
    ):
        tool = save_plans_tool(draft, load={"target_tps": 100}, en=True)
        reply = asyncio.run(tool.handler(plans=[bad_plan, good_plan]))

    assert reply["results"][0]["saved"] is False
    assert "The plan was not created:" in reply["results"][0]["error"]
    assert reply["results"][1]["saved"] is True
    assert reply["results"][1]["test_plan_id"] == "tp-ok"
    assert len(draft.plans) == 1


def test_workflow_stream_from_doc_aclose_does_not_raise_failed_task_exception():
    class DummyAdapter:
        context_budget = 32000

    agent = WorkflowAgent(DummyAdapter(), lang="en")

    async def boom(doc, goal, progress):
        progress({"step": "start"})
        await asyncio.sleep(0)
        raise RuntimeError("boom")

    async def run():
        with patch.object(agent, "_run", side_effect=boom):
            gen = agent.stream_from_doc("doc")
            event, payload = await gen.__anext__()
            assert event == "progress"
            assert payload == {"step": "start"}
            await asyncio.sleep(0.02)
            await gen.aclose()

    asyncio.run(run())


def test_watchdog_extract_summary_metrics_preserves_zero_latency():
    summary = SimpleNamespace(
        total_requests=10,
        avg_response_time=0.0,
        p95_response_time=0.0,
        p99_response_time=0.0,
        max_response_time=1.0,
        error_rate=0.0,
        throughput=100.0,
        percentiles={},
        streaming_metrics=None,
    )
    metrics = _extract_summary_metrics(summary)
    assert metrics["p95_response_time"] == 0.0
    assert metrics["p99_response_time"] == 0.0
