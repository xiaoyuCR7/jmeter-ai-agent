"""Regression tests for FactValidator non-finite/bool hardening and OpenAI/loop strict JSON."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.ai.adapters.base import AIChatMessage, ToolCallRequest, ToolCallResponse
from app.services.ai.adapters.openai_adapter import OpenAIAdapter
from app.services.ai.agent.loop import tool_loop
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.ai.memory.fact_ledger import FactSheet
from app.services.ai.memory.validators import FactValidator, correction_request


def _make_fact() -> FactSheet:
    return FactSheet(
        execution_id="exec-val-1",
        project_id="proj-1",
        module="plan-1",
        total_requests=100,
        successful_requests=100,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=150.0,
        p50=45.0,
        p90=80.0,
        p95=100.0,
        p99=120.0,
        throughput=25.0,
    )


def test_validator_skips_overflow_inf_claims_and_keeps_json_valid():
    fact = _make_fact()
    validator = FactValidator()
    text = f"P95: {'9' * 310} ms，以及 P99: {'9' * 307} s。"
    res = validator.validate(text, fact)
    assert res.mismatches == []
    json.dumps(res.mismatches, allow_nan=False)

    table_text = f"| Metric | Value |\n| --- | --- |\n| P95 | {'9' * 310} ms |\n"
    res_table = validator.validate(table_text, fact)
    assert res_table.mismatches == []
    json.dumps(res_table.mismatches, allow_nan=False)


def test_validator_filters_bool_and_non_numeric_extra_values_and_handles_none_actual():
    fact = _make_fact()
    validator = FactValidator()
    res = validator.validate(
        "基线 P95: 1 ms",
        fact,
        extra_values=[None, "1", True, False, float("nan"), float("inf")],  # type: ignore[list-item]
    )
    assert not res.is_valid
    assert len(res.mismatches) == 1
    assert res.mismatches[0]["actual"] is None

    prompt = correction_request(res.mismatches, output_shape="JSON")
    assert "None" not in prompt
    assert "未找到对应参考实测值" in prompt


@pytest.mark.asyncio
async def test_openai_adapter_rejects_nan_tool_arguments(monkeypatch):
    adapter = OpenAIAdapter(api_key="sk-test", model="gpt-4o-mini")
    fake_tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="list_runs", arguments='{"limit": NaN}'),
    )
    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[fake_tc]))],
        usage=None,
    )
    monkeypatch.setattr(
        adapter.client.chat.completions,
        "create",
        AsyncMock(return_value=fake_resp),
    )

    out = await adapter.chat_with_tools(messages=[], tools=[])
    assert len(out.tool_calls) == 1
    assert out.tool_calls[0].arguments is None


@pytest.mark.asyncio
async def test_agent_loop_serializes_non_finite_tool_arguments_as_strict_json():
    recorded_messages = []

    class DummyAdapter:
        context_budget = 32000
        max_tokens = 16000

        def estimate_tokens(self, text: str) -> int:
            return len(text)

        def _truncate_messages(self, messages, **_kwargs):
            return messages

        def __init__(self):
            self.calls = 0

        async def chat_with_tools(self, messages, tools, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return ToolCallResponse(
                    text="",
                    tool_calls=[
                        ToolCallRequest(id="tc-1", name="echo", arguments={"limit": float("nan")})
                    ],
                )
            recorded_messages.extend(messages)
            return ToolCallResponse(text="done", tool_calls=[])

    registry = ToolRegistry()

    async def echo(limit: int = 1):
        return {"limit": limit}

    registry.register(
        Tool(
            name="echo",
            description="echo",
            parameters={"type": "object", "properties": {"limit": {"type": "integer"}}},
            handler=echo,
        )
    )

    result = await tool_loop(
        adapter=DummyAdapter(),
        messages=[AIChatMessage(role="system", content="sys"), AIChatMessage(role="user", content="hi")],
        tools=registry,
        max_rounds=3,
    )
    assert result.rounds == 2
    assert result.text == 'done'
    assistant_msgs = [m for m in recorded_messages if m.role == "assistant" and m.tool_calls]
    assert len(assistant_msgs) == 1
    raw_args = assistant_msgs[0].tool_calls[0]["function"]["arguments"]
    assert raw_args == "{}"
    json.loads(raw_args, parse_constant=lambda _t: (_ for _ in ()).throw(ValueError("nan")))
