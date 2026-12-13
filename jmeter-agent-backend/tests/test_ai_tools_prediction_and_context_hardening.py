"""Regression tests for AI JMX tool path guards, prediction dict/float safety, and analysis context finite filtering."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace

from app.models.schemas import FactSheet
from app.services.ai import analysis_context
from app.services.ai.agent.tools import jmx as jmx_tools
from app.services.ai.agent.tools.run_scope import run_tools
from app.services.ai.memory import prediction


def test_jmx_tools_and_describe_plan_handle_none_or_empty_path():
    res1 = asyncio.run(jmx_tools.parse_jmx_tree(None))  # type: ignore[arg-type]
    assert "error" in res1
    res2 = asyncio.run(jmx_tools.get_jmx_content(""))
    assert "error" in res2

    execution = SimpleNamespace(
        id="exec-1",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path=None,
        log_path=None,
        report_dir=None,
    )
    tools = {t.name: t for t in run_tools(execution)}
    res3 = asyncio.run(tools["describe_plan"].handler())
    assert "error" in res3


def test_prediction_handles_missing_keys_and_overflow_text():
    assert prediction.signature({}) is None
    assert prediction.signature({"metric": "p99"}) is None
    assert prediction.signature({"change": "decrease"}) is None

    source = FactSheet(execution_id="e1", project_id="p1", environment_fingerprint="fp1", total_requests=10, avg_response_time=10.0)
    run = FactSheet(execution_id="e2", project_id="p1", environment_fingerprint="fp1", total_requests=10, avg_response_time=8.0)
    assert prediction.check_values({"change": "below", "value": 50}, source, run) is None
    assert prediction._value(run, {}) is None

    huge = "9" * 400
    assert prediction.from_text(f"p99 should decrease by {huge}%") is None
    assert prediction.from_text(f"error_rate should drop below {huge}%") is None


def test_analysis_context_excludes_bools_and_non_finite_values():
    fact = FactSheet(
        execution_id="e1",
        module="plan-other",
        throughput=100.0,
        avg_response_time=25.0,
        error_rate=0.5,
        percentiles={"p95": 40.0, "p99": float("nan")},
        per_label={
            "GET /orders": {
                "count": 10,
                "p95_response_time": 40.0,
                "avg_response_time": True,  # bool should be excluded
                "error_rate": float("inf"),
                "throughput": None,
            }
        },
    )
    vals = analysis_context.fact_values([fact])
    assert all(not isinstance(v, bool) for v in vals)
    assert all(math.isfinite(v) for v in vals)
    assert 40.0 in vals

    text, req_nums = analysis_context.same_requests([fact], {"GET /orders"}, {"plan-other": "Other Plan"})
    assert text.count("\n") == 1  # 1 header + 1 data line
    assert req_nums == [40.0]
    assert max(len(text.splitlines()) - 1, 0) == 1


def test_same_requests_row_count_ignores_embedded_newlines_in_plan_name():
    fact = FactSheet(
        execution_id="e2",
        module="plan-multiline",
        throughput=50.0,
        avg_response_time=20.0,
        error_rate=0.0,
        per_label={"GET /orders": {"count": 5, "p95_response_time": 30.0, "avg_response_time": 20.0, "error_rate": 0.0}},
    )
    text, req_nums, row_count = analysis_context._same_requests_with_count(
        [fact], {"GET /orders"}, {"plan-multiline": "Line1\nLine2"}
    )
    assert row_count == 1
    assert req_nums == [30.0, 20.0, 0.0]
    assert text
    empty_text, empty_nums, empty_count = analysis_context._same_requests_with_count([], {"GET /orders"}, {})
    assert (empty_text, empty_nums, empty_count) == ("", [], 0)
