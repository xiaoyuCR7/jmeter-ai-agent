"""Tests for PR-G: ExecutionEngine abstraction and deterministic streaming metrics evidence."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.schemas import (
    DetailedTestSummary,
    FactSheet,
    StreamingMetricsSummary,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services import baseline_compare, evidence as evidence_service, pr_reporter
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.validators import FactValidator
from app.services.engines import (
    STREAM_METRICS_FILE,
    ExecutionEngine,
    JMeterEngine,
    get_engine,
    list_engines,
    register_engine,
)
from app.services.jmeter.regression_engine import RegressionEngine
from app.services.jmeter.report_parser import ReportParser
from app.services.requirements import (
    PerformanceRequirements,
    RequirementItem,
    evaluate,
)


def _write_jtl_and_stream_metrics(run_dir: Path) -> tuple[Path, Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    jtl_path = run_dir / "result.jtl"
    jtl_lines = [
        "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect",
        "1700000000000,2400,gpt-4o,200,OK,vu-1,text,true,,512,128,2,2,https://api.example/v1/chat/completions,200,0,20",
        "1700000001000,2400,gpt-4o,200,OK,vu-2,text,true,,512,128,2,2,https://api.example/v1/chat/completions,400,0,20",
        "1700000002000,2400,gpt-4o,200,OK,vu-1,text,true,,512,128,2,2,https://api.example/v1/chat/completions,420,0,20",
        "1700000003000,2400,gpt-4o,200,OK,vu-2,text,false,stream_truncated,128,128,2,2,https://api.example/v1/chat/completions,600,0,20",
    ]
    jtl_path.write_text("\n".join(jtl_lines) + "\n", encoding="utf-8")

    stream_path = run_dir / STREAM_METRICS_FILE
    records = [
        {
            "kind": "llm_sse",
            "label": "gpt-4o",
            "start_ts_ms": 1700000000000,
            "end_ts_ms": 1700000002000,
            "ttft_ms": 200.0,
            "tpot_ms": 18.0,
            "output_tokens": 100,
            "tokens_per_sec": 50.0,
            "stream_completed": True,
            "interrupted": False,
            "finish_reason": "stop",
        },
        {
            "kind": "llm_sse",
            "label": "gpt-4o",
            "start_ts_ms": 1700000001000,
            "end_ts_ms": 1700000003000,
            "ttft_ms": 400.0,
            "tpot_ms": 20.0,
            "output_tokens": 100,
            "tokens_per_sec": 50.0,
            "stream_completed": True,
            "interrupted": False,
            "finish_reason": "stop",
        },
        {
            "kind": "llm_sse",
            "label": "gpt-4o",
            "start_ts_ms": 1700000002000,
            "end_ts_ms": 1700000004000,
            "ttft_ms": 420.0,
            "tpot_ms": 22.0,
            "output_tokens": 100,
            "tokens_per_sec": 50.0,
            "stream_completed": True,
            "interrupted": False,
            "finish_reason": "stop",
        },
        {
            "kind": "llm_sse",
            "label": "claude-3-5",
            "start_ts_ms": 1700000003000,
            "end_ts_ms": 1700000005000,
            "ttft_ms": 600.0,
            "tpot_ms": 30.0,
            "output_tokens": 20,
            "tokens_per_sec": 10.0,
            "stream_completed": False,
            "interrupted": True,
            "protocol_error_code": "stream_truncated",
        },
    ]
    lines = [json.dumps(r) for r in records]
    # Inject a blank line and a malformed JSON line to verify graceful tolerance
    lines.insert(2, "")
    lines.insert(3, "{not-valid-json")
    stream_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return jtl_path, stream_path


@pytest.mark.asyncio
async def test_jmeter_engine_protocol_and_registry():
    mock_exec = MagicMock()
    expected_info = TestExecutionInfo(
        id="exec-1",
        test_plan_id="plan-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path="plan.jmx",
    )
    mock_exec.execute = AsyncMock(return_value=expected_info)
    mock_exec.cancel = AsyncMock(return_value=True)
    mock_exec.owns.return_value = True
    mock_exec.cleanup_failed.return_value = False

    engine = JMeterEngine(executor=mock_exec)
    assert isinstance(engine, ExecutionEngine)
    assert engine.name == "jmeter"
    assert await engine.execute("plan.jmx", "exec-1") is expected_info
    assert await engine.stop("exec-1") is True
    assert engine.owns("exec-1") is True
    assert engine.cleanup_failed("exec-1") is False

    assert "jmeter" in list_engines()
    assert get_engine("jmeter").name == "jmeter"

    register_engine("dummy_test", lambda: engine)
    try:
        assert "dummy_test" in list_engines()
        assert get_engine("dummy_test") is engine
    finally:
        from app.services.engines import registry as reg_mod

        reg_mod._ENGINE_FACTORIES.pop("dummy_test", None)
        reg_mod._ENGINE_INSTANCES.pop("dummy_test", None)

    with pytest.raises(ValueError, match="Unknown execution engine"):
        get_engine("nonexistent_engine")


def test_report_parser_stream_metrics_and_auto_attach(tmp_path):
    jtl_path, stream_path = _write_jtl_and_stream_metrics(tmp_path / "run1")
    parser = ReportParser()
    summary = parser.parse_jtl(str(jtl_path))

    assert summary.total_requests == 4
    sm = summary.streaming_metrics
    assert sm is not None
    assert sm.kind == "llm_sse"
    assert sm.total_streams == 4
    assert sm.completed_streams == 3
    assert sm.interrupted_streams == 1
    assert sm.stream_interruption_rate == 25.0
    assert sm.ttft_min_ms == 200.0
    assert sm.ttft_max_ms == 600.0
    assert sm.ttft_avg_ms == 405.0
    assert sm.ttft_percentiles["p50"] == 410.0
    assert sm.ttft_percentiles["p95"] > 500.0
    assert sm.tpot_avg_ms == 22.5
    assert sm.tpot_p95_ms is not None and sm.tpot_p95_ms >= 22.0
    assert sm.total_output_tokens == 320
    assert sm.tokens_per_sec == 64.0  # 320 tokens / 5.0s window
    assert sm.protocol_errors == {"stream_truncated": 1}
    assert sm.per_label is not None
    assert set(sm.per_label.keys()) == {"gpt-4o", "claude-3-5"}
    assert sm.per_label["claude-3-5"]["stream_interruption_rate"] == 100.0
    assert len(sm.stream_metrics_sha256) == 64


@pytest.mark.asyncio
async def test_fact_ledger_persists_and_rejects_tampered_stream_metrics(tmp_path):
    jtl_path, stream_path = _write_jtl_and_stream_metrics(tmp_path / "run_ledger")
    ledger = FactLedger(db_path=str(tmp_path / "facts.db"))
    try:
        fact = FactLedger.compute_from_jtl(str(jtl_path), execution_id="exec-stream-1")
        assert fact.streaming_metrics is not None
        assert await ledger.save(fact) is True

        loaded = await ledger.load("exec-stream-1")
        assert loaded is not None
        assert loaded.streaming_metrics is not None
        assert loaded.streaming_metrics.tokens_per_sec == 64.0

        # Tamper with stream_metrics.jsonl on disk
        stream_path.write_text(stream_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        assert await ledger.save(fact) is False
        assert await ledger.load("exec-stream-1") is None
    finally:
        await ledger.close()


def test_fact_validator_streaming_metrics_and_no_p95_collision():
    sm = StreamingMetricsSummary(
        kind="llm_sse",
        total_streams=100,
        completed_streams=98,
        interrupted_streams=2,
        stream_interruption_rate=2.0,
        ttft_avg_ms=310.0,
        ttft_min_ms=120.0,
        ttft_max_ms=650.0,
        ttft_percentiles={"p50": 290.0, "p90": 390.0, "p95": 420.0, "p99": 580.0},
        tpot_avg_ms=18.5,
        tpot_p95_ms=26.0,
        total_output_tokens=12000,
        tokens_per_sec=85.4,
        per_stream_tokens_per_sec_avg=42.7,
    )
    summary = DetailedTestSummary(
        total_requests=100,
        avg_response_time=1800.0,
        min_response_time=600.0,
        max_response_time=3500.0,
        p95_response_time=2400.0,
        p99_response_time=3100.0,
        error_rate=2.0,
        throughput=5.0,
        received_bytes_per_sec=1000.0,
        sent_bytes_per_sec=200.0,
        percentiles={"p50": 1700.0, "p90": 2200.0, "p95": 2400.0, "p99": 3100.0},
        streaming_metrics=sm,
    )
    fact = FactSheet(
        execution_id="exec-val-1",
        total_requests=100,
        avg_response_time=1800.0,
        min_response_time=600.0,
        max_response_time=3500.0,
        error_rate=2.0,
        throughput=5.0,
        percentiles={"p50": 1700.0, "p90": 2200.0, "p95": 2400.0, "p99": 3100.0},
        streaming_metrics=sm,
        raw_summary=summary,
    )
    validator = FactValidator()

    # Non-collision check: TTFT P95 420ms + overall P95 2400ms must both validate cleanly
    good_text = (
        "TTFT P95 为 420ms，整体 P95 为 2400ms，TPOT 18.5ms，"
        "Token 吞吐 85.4 tok/s，流中断率 2.0%。\n\n"
        "| Metric | Current |\n"
        "| :--- | :---: |\n"
        "| TTFT P95 | 420ms |\n"
        "| TTFT P99 | 580ms |\n"
        "| TPOT Avg | 18.5ms |\n"
        "| Tokens/s | 85.4 tok/s |\n"
        "| Stream Interruption Rate | 2% |\n"
    )
    res_good = validator.validate(good_text, fact)
    assert res_good.is_valid is True, res_good.mismatches
    assert res_good.mismatches == []
    claimed_metrics = {c.metric_name for c in res_good.claims}
    assert {"ttft_p95", "p95", "tpot_avg", "tokens_per_sec", "stream_interruption_rate"} <= claimed_metrics

    # Fabricated streaming metrics must be caught in both prose and Markdown tables
    bad_text = (
        "TTFT P95 为 120ms，TPOT 5ms，Tokens/s 为 300 tok/s，Stream interruption rate 0.1%。\n"
        "| Metric | Value |\n"
        "| :--- | :---: |\n"
        "| TTFT P99 | 150ms |\n"
    )
    res_bad = validator.validate(bad_text, fact)
    assert res_bad.is_valid is False
    bad_metrics = {m["metric"] for m in res_bad.mismatches}
    assert {"ttft_p95", "tpot_avg", "tokens_per_sec", "stream_interruption_rate", "ttft_p99"} <= bad_metrics


def test_requirements_streaming_metrics_scopes():
    sm = StreamingMetricsSummary(
        kind="llm_sse",
        total_streams=20,
        completed_streams=18,
        interrupted_streams=2,
        stream_interruption_rate=10.0,
        ttft_avg_ms=350.0,
        ttft_percentiles={"p50": 300.0, "p95": 480.0, "p99": 620.0},
        tpot_avg_ms=22.0,
        tokens_per_sec=75.0,
        per_label={
            "model-fast": {"ttft_p95": 300.0, "stream_interruption_rate": 0.0, "tokens_per_sec": 90.0},
            "model-slow": {"ttft_p95": 700.0, "stream_interruption_rate": 20.0, "tokens_per_sec": 40.0},
        },
    )
    summary = DetailedTestSummary(
        total_requests=20,
        avg_response_time=1500.0,
        min_response_time=500.0,
        max_response_time=3000.0,
        p95_response_time=2200.0,
        p99_response_time=2800.0,
        error_rate=10.0,
        throughput=4.0,
        received_bytes_per_sec=500.0,
        sent_bytes_per_sec=100.0,
        percentiles={"p50": 1400.0, "p95": 2200.0, "p99": 2800.0},
        streaming_metrics=sm,
    )
    reqs = PerformanceRequirements(
        items=[
            RequirementItem(id="R1", scope="global", metric="ttft_p95", operator="lte", value=500.0),
            RequirementItem(id="R2", scope="global", metric="tokens_per_sec", operator="gte", value=60.0),
            RequirementItem(id="R3", scope="global", metric="stream_interruption_rate", operator="lte", value=5.0),
            RequirementItem(id="R4", scope="each", metric="ttft_p95", operator="lte", value=500.0),
            RequirementItem(id="R5", scope="transaction", transaction="model-fast", metric="ttft_p95", operator="lte", value=400.0),
        ]
    )
    result = evaluate(reqs, summary)
    by_id = {item.id: item for item in result.items}
    assert by_id["R1"].status == "pass"
    assert by_id["R2"].status == "pass"
    assert by_id["R3"].status == "fail"
    assert by_id["R4"].status == "fail"
    assert by_id["R4"].matched_labels == ["model-slow"]
    assert by_id["R5"].status == "pass"
    assert result.verdict == "fail"


@pytest.mark.asyncio
async def test_regression_engine_baseline_and_pr_reporter_streaming(tmp_path, monkeypatch):
    base_sm = StreamingMetricsSummary(
        kind="llm_sse",
        total_streams=100,
        completed_streams=100,
        interrupted_streams=0,
        stream_interruption_rate=0.0,
        ttft_avg_ms=200.0,
        ttft_percentiles={"p50": 190.0, "p90": 230.0, "p95": 250.0, "p99": 300.0},
        tpot_avg_ms=15.0,
        tpot_p95_ms=20.0,
        total_output_tokens=10000,
        tokens_per_sec=100.0,
    )
    curr_sm = StreamingMetricsSummary(
        kind="llm_sse",
        total_streams=100,
        completed_streams=96,
        interrupted_streams=4,
        stream_interruption_rate=4.0,
        ttft_avg_ms=360.0,
        ttft_percentiles={"p50": 320.0, "p90": 410.0, "p95": 450.0, "p99": 580.0},
        tpot_avg_ms=24.0,
        tpot_p95_ms=32.0,
        total_output_tokens=6000,
        tokens_per_sec=60.0,
    )
    base_summary = DetailedTestSummary(
        total_requests=100, avg_response_time=1000.0, min_response_time=400.0, max_response_time=1500.0,
        p95_response_time=1200.0, p99_response_time=1400.0, error_rate=0.0, throughput=10.0,
        received_bytes_per_sec=1000.0, sent_bytes_per_sec=200.0,
        percentiles={"p50": 950.0, "p90": 1100.0, "p95": 1200.0, "p99": 1400.0},
        streaming_metrics=base_sm,
    )
    curr_summary = DetailedTestSummary(
        total_requests=100, avg_response_time=1100.0, min_response_time=500.0, max_response_time=1600.0,
        p95_response_time=1300.0, p99_response_time=1500.0, error_rate=0.5, throughput=9.5,
        received_bytes_per_sec=900.0, sent_bytes_per_sec=200.0,
        percentiles={"p50": 1050.0, "p90": 1200.0, "p95": 1300.0, "p99": 1500.0},
        streaming_metrics=curr_sm,
    )

    reg = RegressionEngine(regression_threshold_pct=20.0).compare(base_summary, curr_summary)
    assert reg.overall_verdict == "regression"
    reg_metrics = {d.metric for d in reg.regressions}
    assert {"ttft_p95_ms", "tokens_per_sec", "stream_interruption_rate"} <= reg_metrics

    # Non-JMX workload path must not produce XML lint errors in evidence
    workload_path = tmp_path / "snapshot.workload.json"
    workload_path.write_text('{"kind": "llm_sse"}', encoding="utf-8")
    assert evidence_service._plan_issues(str(workload_path)) == []
    assert evidence_service._unrun_requests('{"kind": "llm_sse"}', curr_summary) == []

    # PR reporter renders Streaming / AI Metrics table and passes FactValidator with 0 mismatches
    exec_info = TestExecutionInfo(
        id="exec-pr-stream",
        project_id="proj-stream",
        test_plan_id="plan-stream",
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime.now(),
        jmx_path=str(workload_path),
        report_dir=str(tmp_path),
        summary=curr_summary,
    )

    from app.services.storage import store
    monkeypatch.setitem(store.executions, "exec-pr-stream", exec_info)
    monkeypatch.setattr(store, "get_execution", lambda eid: exec_info if eid == "exec-pr-stream" else None)

    async def _fake_ev(ex, summ):
        return evidence_service.ExecutionEvidence(
            execution_id=ex.id,
            project_id=ex.project_id,
            test_plan_id=ex.test_plan_id,
            requirements=evaluate(None, summ),
            baseline={
                "baseline": baseline_compare._comparison("base", base_summary, summ, execution_id="exec-base"),
                "previous": None,
            },
            streaming_metrics=summ.streaming_metrics.model_dump() if summ.streaming_metrics else None,
        )

    monkeypatch.setattr(evidence_service, "build_evidence", _fake_ev)

    pr_out = await pr_reporter.build_pr_comment(
        "exec-pr-stream",
        watchdog_report={"gate_status": "fail", "gate_reasons": ["TTFT P95 regression"]},
    )
    assert "### Streaming / AI Metrics" in pr_out["markdown"]
    assert "| TTFT P95 | 450ms | 250ms | +80.0% (regression) |" in pr_out["markdown"]
    assert "| Tokens/s | 60 tok/s | 100 tok/s | -40.0% (regression) |" in pr_out["markdown"]
    assert "| Stream Interruption Rate | 4% |" in pr_out["markdown"]
    assert pr_out["fact_check"]["valid"] is True, pr_out["fact_check"]
    assert pr_out["fact_check"]["mismatches"] == []
