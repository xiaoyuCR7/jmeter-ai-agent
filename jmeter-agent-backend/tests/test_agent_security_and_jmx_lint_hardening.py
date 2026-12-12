"""Regression tests for agent security, ContextVar cleanup, and JMX lint/env hardening."""
from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

import pytest

from app.models.schemas import AIChatMessage
from app.services.ai.adapters.base import BaseAIAdapter, ToolCallRequest, ToolCallResponse
from app.services.ai.agent.loop import tool_loop
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.ai.agent.tools.run_scope import _samples
from app.services.confirmations import approved_details, confirmation_source
from app.services.jmeter import environment, jmx_lint, load_variants

_REAL_LOAD_CHECK = jmx_lint.load_check


class _DummyAdapter(BaseAIAdapter):
    def __init__(self, responses):
        self.max_tokens = 4096
        self._responses = list(responses)

    @property
    def context_budget(self) -> int:
        return 8192

    async def generate(self, prompt, system_prompt=None, temperature=0.7, max_tokens=2048):
        return ""

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        return ""

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield ""

    async def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=2048, **kwargs):
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_tool_loop_redacts_secret_arguments_in_emitted_sse_event():
    registry = ToolRegistry()

    async def echo_tool(api_key: str, query: str) -> dict:
        return {"ok": True, "query": query}

    registry.register(
        Tool(
            name="echo_tool",
            description="test",
            parameters={
                "type": "object",
                "properties": {"api_key": {"type": "string"}, "query": {"type": "string"}},
                "required": ["api_key", "query"],
            },
            handler=echo_tool,
        )
    )
    adapter = _DummyAdapter(
        [
            ToolCallResponse(
                text="",
                tool_calls=[
                    ToolCallRequest(
                        id="call_1",
                        name="echo_tool",
                        arguments={"api_key": "sk-super-secret", "query": "hello"},
                    )
                ],
            ),
            ToolCallResponse(text="done", tool_calls=[]),
        ]
    )
    emitted = []
    res = await tool_loop(
        adapter,
        [AIChatMessage(role="user", content="hi")],
        registry,
        max_rounds=3,
        emit=lambda kind, msg, data=None: emitted.append((kind, msg, data)),
    )
    assert res.success is True
    call_events = [data for kind, _msg, data in emitted if kind == "tool_call"]
    assert len(call_events) == 1
    assert call_events[0]["args"]["query"] == "hello"
    assert "sk-super-secret" not in str(call_events[0]["args"])


@pytest.mark.asyncio
async def test_tool_registry_resets_contextvars_after_execute():
    registry = ToolRegistry(source="mcp")

    async def noop() -> dict:
        assert confirmation_source.get() == "mcp"
        return {"ok": True}

    registry.register(
        Tool(
            name="noop",
            description="test",
            parameters={"type": "object", "properties": {}},
            handler=noop,
        )
    )

    outer_src = confirmation_source.set("outer-source")
    outer_det = approved_details.set({"outer": True})
    try:
        res = await registry.execute("noop", {})
        assert res.success is True
        assert confirmation_source.get() == "outer-source"
        assert approved_details.get() == {"outer": True}
    finally:
        approved_details.reset(outer_det)
        confirmation_source.reset(outer_src)


def test_parse_tool_calls_from_text_normalizes_null_arguments():
    adapter = _DummyAdapter([])
    parsed = adapter._parse_tool_calls_from_text(
        '{"tool_call": {"name": "list_projects", "arguments": null}}'
    )
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].name == "list_projects"
    assert parsed.tool_calls[0].arguments == {}


def test_jmx_lint_number_and_unicode_digit_hardening():
    elem = ET.fromstring(
        "<ThreadGroup>"
        '<stringProp name="neg_double">--5</stringProp>'
        '<stringProp name="unicode_sup">²</stringProp>'
        '<stringProp name="valid_neg">-1</stringProp>'
        '<stringProp name="ThreadGroup.num_threads">²</stringProp>'
        "</ThreadGroup>"
    )
    assert jmx_lint._number(elem, "neg_double") == 0
    assert jmx_lint._number(elem, "unicode_sup") == 0
    assert jmx_lint._number(elem, "valid_neg") == -1
    assert jmx_lint._literal_int(elem, "ThreadGroup.num_threads") is None


def test_jmx_lint_load_check_skips_risky_script_before_spawning_jmeter():
    risky_jmx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<jmeterTestPlan><hashTree>"
        '<ThreadGroup testname="TG" enabled="true">'
        '<stringProp name="ThreadGroup.num_threads">1</stringProp>'
        "</ThreadGroup><hashTree>"
        '<JSR223Sampler testname="evil" enabled="true">'
        '<stringProp name="script">println("hi")</stringProp>'
        "</JSR223Sampler><hashTree/>"
        "</hashTree></hashTree></jmeterTestPlan>"
    )
    fake_exec = MagicMock()
    fake_exec.jmeter_path = "/usr/bin/jmeter"
    with (
        patch("app.services.jmeter.executor.get_executor", return_value=fake_exec),
        patch.object(subprocess, "run") as mock_run,
    ):
        res = _REAL_LOAD_CHECK(risky_jmx)
    assert res["checked"] is False
    assert res["ok"] is None
    assert "risky" in (res["error"] or "").lower()
    mock_run.assert_not_called()


def test_environment_apply_treats_whitespace_urls_as_unset_and_qualifies_dns_url():
    plan = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<jmeterTestPlan><hashTree>"
        b'<TestPlan testname="MCP Streamable-HTTP">'
        b'<stringProp name="TestPlan.comments">MCP Streamable-HTTP</stringProp>'
        b"</TestPlan><hashTree>"
        b'<HTTPSamplerProxy testname="call" enabled="true">'
        b'<stringProp name="HTTPSampler.domain">old.example.com</stringProp>'
        b'<stringProp name="HTTPSampler.protocol">https</stringProp>'
        b"</HTTPSamplerProxy><hashTree/>"
        b"</hashTree></hashTree></jmeterTestPlan>"
    )
    # Whitespace-only base_url is rejected; empty base_url is treated as unset.
    with pytest.raises(ValueError):
        environment.apply(plan, {"base_url": "   "}, ["   "])
    out, applied = environment.apply(plan, {"base_url": ""}, ["   "])
    assert out == plan
    assert applied["hosts_replaced"] == []

    # Scheme-less base_url is passed verbatim without inferring a scheme for pinned-DNS sync.
    captured = {}

    def fake_sync(root, tree, target, raw_url, replaced):
        captured["raw_url"] = raw_url

    with patch.object(environment, "_sync_pinned_dns_for_retargeted_plan", side_effect=fake_sync):
        _out2, applied2 = environment.apply(plan, {"base_url": "new.example.com/api"}, ["   "])
    assert applied2["hosts_replaced"] == ["old.example.com"]
    assert captured["raw_url"] == "new.example.com/api"


def test_jmx_lint_handles_unicode_decimal_and_marks_non_decimal_unresolved():
    jmx_decimal = (
        "<jmeterTestPlan><hashTree>"
        '<ThreadGroup testname="TG" enabled="true">'
        '<stringProp name="ThreadGroup.num_threads">10</stringProp>'
        '<stringProp name="ThreadGroup.ramp_time">\u0666\u0660</stringProp>'
        '<boolProp name="ThreadGroup.scheduler">true</boolProp>'
        '<stringProp name="ThreadGroup.duration">\u0663\u0660</stringProp>'
        '<elementProp name="ThreadGroup.main_controller">'
        '<stringProp name="LoopController.loops">\u0663</stringProp>'
        "</elementProp>"
        "</ThreadGroup><hashTree/>"
        "</hashTree></jmeterTestPlan>"
    ).encode("utf-8")
    profile_dec = jmx_lint.executed_load(jmx_decimal)
    assert profile_dec["concurrent_users"] == 10
    assert profile_dec["ramp_up_seconds"] == 60
    assert profile_dec["duration_seconds"] == 30
    assert profile_dec["iterations"] == 3

    jmx_sup = (
        "<jmeterTestPlan><hashTree>"
        '<ThreadGroup testname="TG" enabled="true">'
        '<stringProp name="ThreadGroup.num_threads">10</stringProp>'
        '<stringProp name="ThreadGroup.ramp_time">\u00b2</stringProp>'
        '<boolProp name="ThreadGroup.scheduler">true</boolProp>'
        '<stringProp name="ThreadGroup.duration">\u00b2</stringProp>'
        '<elementProp name="ThreadGroup.main_controller">'
        '<stringProp name="LoopController.loops">\u00b2</stringProp>'
        "</elementProp>"
        "</ThreadGroup><hashTree/>"
        "</hashTree></jmeterTestPlan>"
    ).encode("utf-8")
    profile_sup = jmx_lint.executed_load(jmx_sup)
    assert profile_sup["concurrent_users"] == 10
    assert "ramp_up_seconds" not in profile_sup
    assert "duration_seconds" not in profile_sup
    assert "iterations" not in profile_sup
    assert "ramp_up_seconds" in profile_sup.get("_unresolved", [])
    assert "duration_seconds" in profile_sup.get("_unresolved", [])
    assert "iterations" in profile_sup.get("_unresolved", [])


def test_jmx_lint_check_flags_risk_skipped_load_check():
    clean_jmx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<jmeterTestPlan><hashTree>"
        '<TestPlan testname="P"/>'
        "<hashTree>"
        '<ThreadGroup testname="TG" enabled="true">'
        '<stringProp name="ThreadGroup.num_threads">1</stringProp>'
        '<stringProp name="ThreadGroup.ramp_time">1</stringProp>'
        '<elementProp name="ThreadGroup.main_controller">'
        '<stringProp name="LoopController.loops">1</stringProp>'
        "</elementProp>"
        "</ThreadGroup><hashTree>"
        '<HTTPSamplerProxy testname="req" enabled="true">'
        '<stringProp name="HTTPSampler.domain">example.com</stringProp>'
        '<stringProp name="HTTPSampler.path">/ok</stringProp>'
        '<stringProp name="HTTPSampler.connect_timeout">5000</stringProp>'
        '<stringProp name="HTTPSampler.response_timeout">10000</stringProp>'
        "</HTTPSamplerProxy><hashTree/>"
        "</hashTree></hashTree></hashTree></jmeterTestPlan>"
    )
    risk_res = {
        "checked": False,
        "ok": None,
        "risk_skipped": True,
        "error": "Skipped local JMeter load check: plan contains risky scripts, functions, or file references",
    }
    with patch.object(jmx_lint, "load_check", return_value=risk_res):
        failures, issues = jmx_lint.check(clean_jmx)
        assert any(i["code"] == "jmeter_load_risk_skipped" and i["severity"] == "error" for i in failures)
        assert any(i["code"] == "jmeter_load_risk_skipped" for i in issues)

        failures_exp, issues_exp = jmx_lint.check(clean_jmx, expected=("jmeter_load_risk_skipped",))
        assert failures_exp == []
        assert any(i["code"] == "jmeter_load_risk_skipped" and i["severity"] == "warning" for i in issues_exp)

def test_load_variants_and_run_scope_reject_unicode_digits(tmp_path):
    jmx_unicode = (
        b"<jmeterTestPlan><hashTree>"
        b'<ThreadGroup testname="TG" enabled="true">'
        b'<stringProp name="ThreadGroup.num_threads">\xc2\xb2</stringProp>'
        b'<stringProp name="ThreadGroup.scheduler">true</stringProp>'
        b'<stringProp name="ThreadGroup.duration">\xc2\xb2</stringProp>'
        b'<stringProp name="ThreadGroup.delay">0</stringProp>'
        b"</ThreadGroup><hashTree/>"
        b"</hashTree></jmeterTestPlan>"
    )
    assert load_variants.planned_seconds(jmx_unicode) is None
    with pytest.raises(ValueError):
        load_variants.scale_threads(jmx_unicode, 10)

    jtl = tmp_path / "result.jtl"
    jtl.write_text(
        "timeStamp,elapsed,label,responseCode,responseMessage,success,failureMessage,allThreads\n"
        "1000,50,GET /ok,200,OK,true,,²\n",
        encoding="utf-8",
    )
    res = _samples(str(jtl), None, False, None, None, None, 10, bucket_seconds=1.0)
    assert res["buckets"][0]["max_threads"] == 0
