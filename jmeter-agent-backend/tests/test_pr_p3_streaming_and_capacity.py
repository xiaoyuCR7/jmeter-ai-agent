"""PR-P3 tests: streaming precision, async queue writer, MCP lifecycle split, native capacity search & lifecycle/retention fixes."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services import experiments, report_retention, requirements
from app.services.engines.async_stream_engine import (
    AsyncStreamEngine,
    _parse_anthropic_sse_chunk,
    _parse_openai_sse_chunk,
)
from app.services.execution_lifecycle import ExecutionLifecycle
from app.services.jmeter.report_parser import ReportParser


def test_sse_parsers_capture_tool_calls_reasoning_partial_json_and_last_token_mono():
    # OpenAI tool_calls + reasoning
    st_oai = {
        "ttft_ms": None,
        "last_token_mono": None,
        "chunk_tokens": 0,
        "usage_tokens": None,
        "stream_completed": False,
        "has_finish_reason": False,
        "finish_reason": None,
        "interrupted": False,
        "protocol_error_code": None,
    }
    _parse_openai_sse_chunk(
        json.dumps({"choices": [{"delta": {"tool_calls": [{"id": "call_1", "function": {"name": "search"}}]}}]}),
        now_mono=10.2,
        req_start_mono=10.0,
        state=st_oai,
    )
    assert st_oai["ttft_ms"] == 200.0
    assert st_oai["chunk_tokens"] == 1
    assert st_oai["last_token_mono"] == 10.2

    _parse_openai_sse_chunk(
        json.dumps({"choices": [{"delta": {"reasoning": "step 1"}, "finish_reason": "tool_calls"}]}),
        now_mono=10.5,
        req_start_mono=10.0,
        state=st_oai,
    )
    assert st_oai["chunk_tokens"] == 2
    assert st_oai["last_token_mono"] == 10.5
    assert st_oai["has_finish_reason"] is True
    assert st_oai["finish_reason"] == "tool_calls"

    # Anthropic partial_json
    st_anth = {
        "ttft_ms": None,
        "last_token_mono": None,
        "chunk_tokens": 0,
        "usage_tokens": None,
        "stream_completed": False,
        "has_finish_reason": False,
        "finish_reason": None,
        "interrupted": False,
        "protocol_error_code": None,
    }
    _parse_anthropic_sse_chunk(
        "content_block_delta",
        json.dumps({"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"k":'}}),
        now_mono=20.15,
        req_start_mono=20.0,
        state=st_anth,
    )
    assert st_anth["ttft_ms"] == 150.0
    assert st_anth["chunk_tokens"] == 1
    assert st_anth["last_token_mono"] == 20.15


@pytest.mark.asyncio
async def test_async_stream_finish_reason_without_done_and_log_and_token_source(tmp_path, monkeypatch):
    from app.services.engines import async_stream_engine as ase_mod
    monkeypatch.setattr(ase_mod.settings, "BASE_DIR", str(tmp_path))

    class _NoDoneHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
                'data: {"choices":[{"delta":{"content":" world"},"finish_reason":"stop"}]}\n\n',
                # Intentionally omit data: [DONE] to verify has_finish_reason clean EOF handling
            ]
            for c in chunks:
                self.wfile.write(c.encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.02)

    server = HTTPServer(("127.0.0.1", 0), _NoDoneHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        spec_path = tmp_path / "workload.json"
        spec_path.write_text(
            json.dumps({
                "workload_kind": "llm_sse",
                "protocol": "openai_sse",
                "target_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                "model": "test-model",
                "concurrency": 1,
                "duration_seconds": 5,
                "iterations": 1,
            }),
            encoding="utf-8",
        )
        engine = AsyncStreamEngine()
        info = await engine.execute(str(spec_path), "exec-no-done")
        assert info.status == TestExecutionStatus.COMPLETED
        log_file = Path(info.log_path)
        assert log_file.is_file()
        assert "START execution_id=exec-no-done" in log_file.read_text(encoding="utf-8")

        stream_file = Path(info.report_dir) / "stream_metrics.jsonl"
        recs = [json.loads(line) for line in stream_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(recs) == 1
        rec = recs[0]
        assert rec["stream_completed"] is True
        assert rec["interrupted"] is False
        assert rec["protocol_error_code"] is None
        assert rec["token_count_source"] == "chunk_estimate"
        assert rec["tpot_ms"] is not None
    finally:
        server.shutdown()
        server.server_close()


def test_report_parser_excludes_interrupted_streams_from_tpot(tmp_path):
    sidecar = tmp_path / "stream_metrics.jsonl"
    rows = [
        {
            "kind": "llm_sse",
            "label": "m1",
            "start_ts_ms": 1000,
            "end_ts_ms": 1500,
            "total_ms": 500.0,
            "ttft_ms": 100.0,
            "tpot_ms": 40.0,
            "output_tokens": 11,
            "stream_completed": True,
            "interrupted": False,
        },
        {
            "kind": "llm_sse",
            "label": "m1",
            "start_ts_ms": 2000,
            "end_ts_ms": 9000,
            "total_ms": 7000.0,
            "ttft_ms": 100.0,
            "tpot_ms": None,
            "output_tokens": 3,
            "stream_completed": False,
            "interrupted": True,
            "protocol_error_code": "request_timeout",
        },
    ]
    sidecar.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    summary = ReportParser().parse_stream_metrics(str(sidecar))
    assert summary is not None
    assert summary.tpot_avg_ms == 40.0


def test_sampler_routes_skips_non_jmx_without_warning(tmp_path, caplog):
    spec = tmp_path / "snapshot.workload.json"
    spec.write_text('{"workload_kind": "llm_sse"}', encoding="utf-8")
    with caplog.at_level("WARNING"):
        routes = requirements.sampler_routes(str(spec))
    assert routes == {}
    assert "Cannot read sampler routes" not in caplog.text


def test_capacity_judge_streaming_knee_and_recover_searches_marks_running_steps(tmp_path, monkeypatch):
    s1 = experiments.CapacityStep(threads=5, throughput=10.0, tokens_per_sec=100.0, error_rate=0.0, stream_interruption_rate=0.0)
    # 100% more threads (+100%) but tokens_per_sec only +5% (< 20% PLATEAU_SHARE) -> knee detected
    s2 = experiments.CapacityStep(threads=10, throughput=18.0, tokens_per_sec=105.0, error_rate=0.0, stream_interruption_rate=0.0)
    reason = experiments.judge_step(s2, s1, max_error_rate=1.0)
    assert reason is not None and ("Token" in reason or "tokens/s" in reason.lower())

    # Stream interruption rate exceeding max_error_rate triggers stop
    s3 = experiments.CapacityStep(threads=8, throughput=15.0, tokens_per_sec=150.0, error_rate=0.0, stream_interruption_rate=3.5)
    reason_int = experiments.judge_step(s3, s1, max_error_rate=1.0)
    assert reason_int is not None and ("断流率" in reason_int or "interruption" in reason_int.lower())

    # recover_searches marks orphaned running steps as failed and pending as skipped
    monkeypatch.setattr(experiments.settings, "BASE_DIR", str(tmp_path))
    search = experiments.CapacitySearch(
        id="search-orphan-1",
        plan_id="plan-1",
        project_id="proj-1",
        status="running",
        max_error_rate=1.0,
        steps=[
            experiments.CapacityStep(threads=5, status="passed", execution_id="e1"),
            experiments.CapacityStep(threads=10, status="running", execution_id="e2"),
            experiments.CapacityStep(threads=15, status="pending"),
        ],
    )
    experiments._save(search)
    experiments.recover_searches()
    loaded = experiments.load_search("search-orphan-1")
    assert loaded is not None
    assert loaded.status == "failed"
    assert loaded.steps[0].status == "passed"
    assert loaded.steps[1].status == "failed"
    assert loaded.steps[2].status == "skipped"


def test_prepare_native_spec_reinjects_api_key_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_LLM_KEY_P3", "secret-val-123")
    spec_file = tmp_path / "snapshot.workload.json"
    spec_file.write_text(
        json.dumps({"workload_kind": "llm_sse", "protocol": "openai_sse", "api_key_env": "BENCH_LLM_KEY_P3", "concurrency": 2}),
        encoding="utf-8",
    )
    plan = SimpleNamespace(jmx_path=str(spec_file))
    spec, hdrs = experiments._prepare_native_spec_and_headers(plan, threads=12)
    assert spec["concurrency"] == 12
    assert hdrs["Authorization"] == "Bearer secret-val-123"


@pytest.mark.asyncio
async def test_retention_prunes_stream_metrics_and_orphan_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(report_retention.settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(type(report_retention.settings), "REPORTS_DIR", property(lambda _self: str(tmp_path / "reports")))
    reports_dir = Path(report_retention.settings.REPORTS_DIR)
    reports_dir.mkdir(parents=True, exist_ok=True)

    # Known old execution with stream_metrics.jsonl
    run_dir = reports_dir / "exec-stream-old"
    run_dir.mkdir()
    jtl = run_dir / "result.jtl"
    jtl.write_text("h\n", encoding="utf-8")
    sidecar = run_dir / "stream_metrics.jsonl"
    sidecar.write_text('{"kind":"llm_sse"}\n', encoding="utf-8")

    # Old orphan directory with no execution record
    orphan_dir = reports_dir / "orphan-run-dir"
    orphan_dir.mkdir()
    (orphan_dir / ".jmeter_agent_run").write_text(
        json.dumps({"owner": "jmeter-ai-agent", "execution_id": orphan_dir.name}), encoding="utf-8"
    )
    (orphan_dir / "snapshot.jmx").write_text("x", encoding="utf-8")
    old_ts = (datetime.now() - timedelta(days=30)).timestamp()
    os.utime(orphan_dir, (old_ts, old_ts))

    old_time = datetime.now() - timedelta(days=30)
    exe = SimpleNamespace(id="exec-stream-old", status="completed", report_dir=str(run_dir), end_time=old_time, start_time=old_time)
    monkeypatch.setattr(report_retention, "store", SimpleNamespace(executions={"exec-stream-old": exe}))
    async def _no_prot():
        return set()
    monkeypatch.setattr(report_retention, "_protected", _no_prot)
    from app.services.ai.memory import fact_ledger as fl_mod
    async def _fake_mark(_eid, *, raise_on_error=False):
        return True
    monkeypatch.setattr(fl_mod, "mark_pruned", _fake_mark)

    res = await report_retention.prune(days=7, include_jtl=True)
    assert res["pruned_runs"] == 2
    assert not jtl.exists()
    assert not sidecar.exists()
    assert not orphan_dir.exists()


@pytest.mark.asyncio
async def test_lifecycle_cancel_routes_native_engine_not_jmeter(monkeypatch):
    lc = ExecutionLifecycle()
    exe = TestExecutionInfo(
        id="exec-native-cancel",
        project_id="default",
        test_plan_id="plan-n",
        status=TestExecutionStatus.RUNNING,
        jmx_path="/tmp/x.json",
        context_snapshot={"engine": "async_stream"},
        detail_loaded=True,
    )
    called = {"native": False, "jmeter": False}

    class _FakeNative:
        def owns(self, eid):
            return eid == "exec-native-cancel"
        async def stop(self, eid):
            called["native"] = True
            return True

    def _fail_jmeter():
        called["jmeter"] = True
        raise AssertionError("Should not call JMeter get_executor for native engine")

    from app.services import execution_lifecycle as lc_mod
    async def fake_get_full(eid):
        return exe if eid == "exec-native-cancel" else None

    monkeypatch.setattr(lc_mod.store, "get_execution_full", fake_get_full)
    monkeypatch.setattr(lc_mod, "get_executor", _fail_jmeter)
    async def _noop_persist(_e, **_kw):
        pass
    monkeypatch.setattr(lc_mod, "persist_execution", _noop_persist)
    import app.services.engines as eng_mod
    monkeypatch.setattr(eng_mod, "get_engine", lambda name: _FakeNative())

    ok = await lc.cancel("exec-native-cancel")
    assert ok is True
    assert called["native"] is True
    assert called["jmeter"] is False


def test_prepare_native_spec_rejects_excess_concurrency_and_non_bench_env(tmp_path, monkeypatch):
    spec_file = tmp_path / "snapshot.workload.json"
    spec_file.write_text(
        json.dumps({"workload_kind": "llm_sse", "protocol": "openai_sse", "api_key_env": "OTHER_SECRET", "concurrency": 2}),
        encoding="utf-8",
    )
    plan = SimpleNamespace(jmx_path=str(spec_file))
    with pytest.raises(ValueError, match="BENCH_"):
        experiments._prepare_native_spec_and_headers(plan, threads=4)

    spec_file.write_text(
        json.dumps({"workload_kind": "llm_sse", "protocol": "openai_sse", "concurrency": 2}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exceeds native engine limit"):
        experiments._prepare_native_spec_and_headers(plan, threads=9999)


def test_parse_stream_metrics_excludes_mcp_lifecycle_from_overall(tmp_path):
    jsonl = tmp_path / "stream_metrics.jsonl"
    jsonl.write_text(
        json.dumps({"kind": "mcp", "label": "mcp-lifecycle:initialize", "total_ms": 50.0, "stream_completed": False, "interrupted": True}) + "\n"
        + json.dumps({"kind": "mcp", "label": "mcp:echo", "total_ms": 20.0, "stream_completed": True, "interrupted": False}) + "\n",
        encoding="utf-8",
    )
    sm = ReportParser().parse_stream_metrics(str(jsonl))
    assert sm is not None
    assert sm.total_streams == 1
    assert sm.interrupted_streams == 0
    assert sm.stream_interruption_rate == 0.0
    assert "mcp-lifecycle:initialize" in sm.per_label
    assert "mcp:echo" in sm.per_label


@pytest.mark.asyncio
async def test_retention_orphan_cleanup_ownership_and_include_jtl_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(report_retention.settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(type(report_retention.settings), "REPORTS_DIR", property(lambda _self: str(tmp_path / "reports")))
    reports_dir = Path(report_retention.settings.REPORTS_DIR)
    reports_dir.mkdir(parents=True, exist_ok=True)
    old_ts = (datetime.now() - timedelta(days=30)).timestamp()

    # Unrelated directory without backend artifacts must never be deleted
    unrelated = reports_dir / "unrelated-folder"
    unrelated.mkdir()
    (unrelated / "notes.txt").write_text("keep me", encoding="utf-8")
    os.utime(unrelated, (old_ts, old_ts))

    # Generic JMeter dir without .jmeter_agent_run provenance marker must never be pruned
    generic_jmeter = reports_dir / "manual-jmeter-run"
    generic_jmeter.mkdir()
    (generic_jmeter / "result.jtl").write_text("h\n", encoding="utf-8")
    (generic_jmeter / "jmeter.log").write_text("log", encoding="utf-8")
    os.utime(generic_jmeter, (old_ts, old_ts))

    # Owned orphan dir with valid provenance marker: include_jtl=False prunes html/ and keeps result.jtl
    owned_orphan = reports_dir / "orphan-owned"
    owned_orphan.mkdir()
    (owned_orphan / ".jmeter_agent_run").write_text(
        json.dumps({"owner": "jmeter-ai-agent", "execution_id": owned_orphan.name}), encoding="utf-8"
    )
    (owned_orphan / "result.jtl").write_text("h\n", encoding="utf-8")
    html_dir = owned_orphan / "html"
    html_dir.mkdir()
    (html_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    os.utime(owned_orphan, (old_ts, old_ts))

    monkeypatch.setattr(report_retention, "store", SimpleNamespace(executions={}))
    async def _no_prot():
        return set()
    monkeypatch.setattr(report_retention, "_protected", _no_prot)

    res = await report_retention.prune(days=7, include_jtl=False)
    assert unrelated.exists()
    assert generic_jmeter.exists()
    assert (generic_jmeter / "result.jtl").exists()
    assert (owned_orphan / "result.jtl").exists()
    assert not html_dir.exists()


@pytest.mark.asyncio
async def test_retention_protects_dirs_referenced_by_registered_plans(tmp_path, monkeypatch):
    """Orphan cleanup must protect report directories referenced by store.test_plans."""
    monkeypatch.setattr(report_retention.settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(type(report_retention.settings), "REPORTS_DIR", property(lambda _self: str(tmp_path / "reports")))
    reports_dir = Path(report_retention.settings.REPORTS_DIR)
    reports_dir.mkdir(parents=True, exist_ok=True)
    old_ts = (datetime.now() - timedelta(days=30)).timestamp()

    plan_dir = reports_dir / "native-plan-orphan-dir"
    plan_dir.mkdir()
    snap = plan_dir / "snapshot.workload.json"
    snap.write_text('{"workload_kind":"llm_sse"}', encoding="utf-8")
    os.utime(plan_dir, (old_ts, old_ts))

    fake_plan = SimpleNamespace(id="native-llm_sse-abc", jmx_path=str(snap))
    monkeypatch.setattr(
        report_retention,
        "store",
        SimpleNamespace(executions={}, test_plans={fake_plan.id: fake_plan}),
    )
    async def _no_prot():
        return set()
    monkeypatch.setattr(report_retention, "_protected", _no_prot)

    res = await report_retention.prune(days=7, include_jtl=True)
    assert res["pruned_runs"] == 0
    assert snap.exists()


@pytest.mark.asyncio
async def test_capacity_run_step_counts_mcp_lifecycle_init_failures(monkeypatch):
    """_run_step must fold mcp-lifecycle:* init failures into step.error_rate."""
    from app.models.schemas import DetailedTestSummary, TestExecutionStatus
    from app.services import experiments

    summary = DetailedTestSummary(
        total_requests=10,
        error_rate=0.0,
        throughput=5.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        p95_response_time=80.0,
        p99_response_time=95.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
        percentiles={"p95": 80.0},
        per_label={
            "mcp:search": {"count": 10, "error_rate": 0.0, "avg_response_time": 50.0},
            "mcp-lifecycle:initialize": {"count": 10, "error_rate": 50.0, "avg_response_time": 20.0},
        },
    )
    fake_exec = SimpleNamespace(
        id="exec-mcp-cap",
        project_id="default",
        status=TestExecutionStatus.COMPLETED,
        summary=summary,
        jmx_path="snapshot.workload.json",
        error_message=None,
    )
    monkeypatch.setattr(experiments, "_check_step_policy", lambda *a, **kw: None)
    monkeypatch.setattr(experiments, "_save", lambda *a, **kw: None)
    monkeypatch.setattr(experiments.execution_lifecycle, "submit_prepared", lambda *a, **kw: None)
    async def _fake_wait(_eid):
        return fake_exec
    monkeypatch.setattr(experiments.execution_lifecycle, "wait", _fake_wait)
    async def _fake_req(_ex):
        return "pass"
    monkeypatch.setattr(experiments, "requirement_verdict", _fake_req)
    monkeypatch.setattr("app.services.evidence.load_generator_saturated", lambda _ex: False)

    plan = SimpleNamespace(id="plan-1", project_id="default", jmx_path="snapshot.workload.json")
    step = experiments.CapacityStep(threads=2, phase="step")
    search = experiments.CapacitySearch(id="cs-1", project_id="default", plan_id="plan-1", max_error_rate=5.0, steps=[step])

    ok = await experiments._run_step(search, plan, step, approvals={}, prepared=fake_exec)
    assert ok is True
    # 5 init errors out of (10 tool + 10 init) = 25.0%
    assert step.error_rate == 25.0
    reason = experiments.judge_step(step, None, search.max_error_rate)
    assert reason is not None


@pytest.mark.asyncio
async def test_retention_skips_unrelated_dir_with_generic_html_or_environment_json(tmp_path, monkeypatch):
    from app.services import report_retention

    reports_root = tmp_path / "reports"
    reports_root.mkdir()
    generic_dir = reports_root / "unrelated_app_dir"
    generic_dir.mkdir()
    (generic_dir / "environment.json").write_text('{"env": "other"}', encoding="utf-8")
    html_dir = generic_dir / "html"
    html_dir.mkdir()
    (html_dir / "index.html").write_text("<html>not jmeter</html>", encoding="utf-8")
    old_ts = (datetime.now() - timedelta(days=30)).timestamp()
    os.utime(generic_dir, (old_ts, old_ts))

    assert report_retention._is_owned_report_dir(str(generic_dir)) is False

    monkeypatch.setattr(type(report_retention.settings), "REPORTS_DIR", property(lambda _self: str(reports_root)))

    async def _empty_protected():
        return set()

    monkeypatch.setattr(report_retention, "_protected", _empty_protected)

    result = await report_retention.prune(days=7, include_jtl=True)
    assert result["pruned_runs"] == 0
    assert generic_dir.exists()
    assert (html_dir / "index.html").exists()


@pytest.mark.asyncio
async def test_native_run_reauthorizes_staged_api_key_env_against_live_policy(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.models.db import init_db
    from app.services import execution_lifecycle as el_mod

    await init_db()

    reports_root = tmp_path / "reports"
    reports_root.mkdir()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - example.com\nallowed_api_key_envs:\n  - LLM_TEST_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(type(settings), "REPORTS_DIR", property(lambda _self: str(reports_root)))
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    lc = el_mod.ExecutionLifecycle()
    ex = await lc.prepare_native_workload(
        {
            "workload_kind": "llm_sse",
            "protocol": "openai_chat_sse",
            "target_url": "https://example.com/v1/chat/completions",
            "model": "gpt-test",
            "api_key_env": "LLM_TEST_KEY",
            "concurrency": 1,
            "duration_seconds": 2,
        },
        runtime_headers={"Authorization": "Bearer secret-val"},
        runtime_target_url="https://example.com/v1/chat/completions",
    )
    assert ex.id in lc._runtime_headers
    assert (Path(ex.report_dir) / el_mod.RUN_PROVENANCE_FILE).is_file()

    # Operator revokes LLM_TEST_KEY from policy before queued run dispatches
    policy_file.write_text(
        "allowed_hosts:\n  - example.com\nallowed_api_key_envs: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allowed_api_key_envs"):
        await lc.run(ex.id)
    assert ex.id not in lc._runtime_headers
