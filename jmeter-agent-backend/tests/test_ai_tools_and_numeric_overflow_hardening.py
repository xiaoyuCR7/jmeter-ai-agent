"""Regression tests for AI agent loop, watchdog hydration, JMX/ops tools, trial_run, and int->float overflow hardening."""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace

import pytest

from app.models.schemas import AIChatMessage
from app.services.ai.adapters.base import ToolCallResponse
from app.services.ai.agent.loop import tool_loop
from app.services.ai.agent.tool_registry import ToolRegistry
from app.services.ai.agent.tools import jmx as jmx_tools
from app.services.ai.agent.tools import operations as ops_tools
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.ai.memory import experience
from app.services.jmeter.report_parser import ReportParser
from app.services import requirements as req_service
from app.services import run_diagnostics
from app.services import server_metrics
from app.services import trial_run


def test_agent_loop_empty_reply_on_final_round_does_not_succeed():
    class _EmptyAdapter:
        async def chat_with_tools(self, messages, tools, **kwargs):
            return ToolCallResponse(text="   ", tool_calls=[])

    result = asyncio.run(
        tool_loop(
            _EmptyAdapter(),
            [AIChatMessage(role="system", content="sys"), AIChatMessage(role="user", content="hi")],
            ToolRegistry(),
            max_rounds=1,
        )
    )
    assert result.success is False
    assert result.text == ""


def test_watchdog_investigate_hydrates_execution_from_db(monkeypatch):
    called = {"full": False}
    dummy_exec = SimpleNamespace(summary=None)

    async def fake_get_execution_full(exec_id: str):
        called["full"] = True
        return dummy_exec

    monkeypatch.setattr("app.services.ai.agents.watchdog_agent.store.get_execution_full", fake_get_execution_full)
    monkeypatch.setattr("app.services.ai.agents.watchdog_agent.store.get_execution", lambda _eid: None)

    agent = WatchdogAgent()
    with pytest.raises(ValueError, match="no usable parsed report"):
        asyncio.run(agent.investigate("exec-cold-001", deterministic_only=True))
    assert called["full"] is True


def test_trial_run_diagnose_handles_non_list_fixes_and_string_advice(monkeypatch):
    plan = SimpleNamespace(id="plan-1", jmx_path="/tmp/fake.jmx")
    trial_payload = {
        "samples": [{"label": "Login", "success": False, "code": "401"}],
        "fixes": [],
    }
    monkeypatch.setattr(trial_run, "_current", lambda _plan: trial_payload)
    monkeypatch.setattr(trial_run, "_diagnosis_input", lambda _trial: "diag")

    class _Adapter:
        async def chat(self, messages, **kwargs):
            return json.dumps({
                "summary": "Auth failed",
                "fixes": "not-a-list",
                "advice": "Add bearer token header",
            })

    out = asyncio.run(trial_run.diagnose(plan, _Adapter(), lang="en"))
    assert out["summary"] == "Auth failed"
    assert out["fixes"] == []
    assert out["advice"] == ["Add bearer token header"]


def test_import_jmx_rejects_oversized_source(tmp_path, monkeypatch):
    big_file = tmp_path / "huge.jmx"
    big_file.write_bytes(b"x" * 64)
    monkeypatch.setattr(jmx_tools, "_MAX_IMPORT_JMX_BYTES", 32)
    monkeypatch.setattr("app.core.config.safe_path", lambda p, allowed_dirs=None: str(p))

    res = asyncio.run(jmx_tools.import_jmx(str(big_file), project_id="default"))
    assert "error" in res
    assert "too large" in res["error"].lower()


def test_operations_list_and_cancel_use_to_thread(monkeypatch):
    monkeypatch.setattr(ops_tools.experiments, "list_searches", lambda _pid: [])
    monkeypatch.setattr(ops_tools.experiments, "load_search", lambda _sid: None)

    listed = asyncio.run(ops_tools.list_capacity_searches(plan_id="p1"))
    assert listed["total"] == 0
    cancelled = asyncio.run(ops_tools.cancel_capacity_search("missing-id"))
    assert cancelled["code"] == "not_found"


def test_huge_int_overflow_guards_across_metrics_and_experience(tmp_path):
    huge = 10**400

    # server_metrics
    assert server_metrics._is_finite_number(huge) is False
    assert server_metrics._is_finite_number(42) is True

    # requirements
    assert req_service._finite_float(huge) is None
    assert req_service._finite_float(12.5) == 12.5

    # run_diagnostics
    assert run_diagnostics._finite_num(huge, default=-1.0) == -1.0
    assert run_diagnostics._finite_positive(huge) is None

    # stream_metrics_parser
    jsonl_path = tmp_path / "stream.jsonl"
    jsonl_path.write_text(
        json.dumps({
            "label": "chat",
            "ttft_ms": 10.0,
            "elapsed_ms": 100.0,
            "output_tokens": huge,
            "start_ts_ms": 1000.0,
            "end_ts_ms": 1100.0,
        }) + "\n",
        encoding="utf-8",
    )
    parsed = ReportParser().parse_stream_metrics(str(jsonl_path))
    assert parsed is not None
    assert parsed.tokens_per_sec is None

    # experience._score
    doc = SimpleNamespace(
        module="p1",
        keywords=["login"],
        metadata={"cited_count": huge, "status": "active"},
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    score = experience._score_lesson(doc, labels={"login"}, fts_score=0.5)
    assert math.isfinite(score) and score > 0
