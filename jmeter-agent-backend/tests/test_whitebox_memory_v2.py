"""PR-P2 tests: White-Box Memory v2.1, MCP memory tools, FTS5 experiences, FactLedger retention & streaming predictions."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.schemas import (
    DetailedTestSummary,
    FactSheet,
    Hypothesis,
    HypothesisCategory,
    HypothesisStatus,
    ReportAnalysis,
    StreamingMetricsSummary,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services import post_run, report_retention
from app.services.ai import analysis_context
from app.services.ai.agent.tools import get_all_builtin_tools, memory as memory_tools_mod
from app.services.ai.memory import experience, heuristics, prediction
from app.services.ai.memory.experience import LessonStore
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.hypothesis_ledger import HypothesisLedger
from app.services.ai.prompts.test_analyzer import REPORT_SCHEMA, build_analysis_prompt


def _make_streaming_fact(
    execution_id: str,
    *,
    project_id: str = "proj-ai",
    module: str = "plan-llm",
    version: str = "sha111111",
    engine: str = "async_stream",
    threads: int = 10,
    duration: int = 60,
    ttft_p95: float = 1200.0,
    tpot_avg: float = 42.0,
    tokens_per_sec: float = 180.0,
    interruption_rate: float = 1.5,
    jtl_path: str | None = None,
) -> FactSheet:
    sm = StreamingMetricsSummary(
        kind="llm_sse",
        ttft_avg_ms=ttft_p95 * 0.7,
        ttft_percentiles={"p50": ttft_p95 * 0.6, "p95": ttft_p95, "p99": ttft_p95 * 1.2},
        tpot_avg_ms=tpot_avg,
        tpot_p95_ms=tpot_avg * 1.3,
        tokens_per_sec=tokens_per_sec,
        total_output_tokens=10800,
        stream_interruption_rate=interruption_rate,
    )
    return FactSheet(
        execution_id=execution_id,
        module=module,
        version=version,
        test_type="load",
        project_id=project_id,
        environment_fingerprint="env-fp-1",
        engine=engine,
        jtl_path=jtl_path,
        load={"threads": threads, "duration_seconds": duration, "think_time_ms": 0},
        total_requests=200,
        avg_response_time=1800.0,
        error_rate=0.5,
        throughput=12.0,
        percentiles={"p50": 1400.0, "p95": 2400.0, "p99": 3100.0},
        per_label={
            "POST /v1/chat/completions": {
                "count": 200,
                "avg_response_time": 1800.0,
                "p95_response_time": 2400.0,
                "error_rate": 0.5,
                "throughput": 12.0,
            }
        },
        streaming_metrics=sm,
    )


def test_prediction_streaming_metrics_and_cross_plan_engine_duration_guards():
    # All 6 streaming metrics must be normalized and supported
    for metric in ("ttft_p95", "ttft_p99", "ttft_avg", "tpot_avg", "tokens_per_sec", "stream_interruption_rate"):
        norm = prediction.normalize({"metric": metric, "change": "below", "value": 500}, set())
        assert norm is not None and norm["metric"] == metric

    src = _make_streaming_fact("exec-src", module="plan-a", engine="async_stream", threads=10, duration=60, ttft_p95=1500.0)
    pred = {"metric": "ttft_p95", "change": "below", "value": 1000.0}

    # Same plan, same engine, same load -> applies and holds when ttft_p95 drops to 750ms
    same_plan = _make_streaming_fact("exec-good", module="plan-a", engine="async_stream", threads=10, duration=65, ttft_p95=750.0)
    res = prediction.check(pred, src, same_plan)
    assert res is not None and res[0] is True

    # Different plan (Plan B) with same thread count must NOT falsely settle Plan A's overall prediction
    other_plan = _make_streaming_fact("exec-plan-b", module="plan-b", engine="async_stream", threads=10, duration=60, ttft_p95=400.0)
    assert prediction.applies(pred, src, other_plan) is False

    # Different engine must NOT settle overall prediction
    other_engine = _make_streaming_fact("exec-jmeter", module="plan-a", engine="jmeter", threads=10, duration=60, ttft_p95=400.0)
    assert prediction.applies(pred, src, other_engine) is False

    # Wildly different duration magnitude (5s smoke vs 60s load) must NOT settle prediction
    tiny_smoke = _make_streaming_fact("exec-smoke", module="plan-a", engine="async_stream", threads=10, duration=5, ttft_p95=400.0)
    assert prediction.applies(pred, src, tiny_smoke) is False

    # After-fix hypothesis: when git_sha changes and metric meets target, returns human confirmation hint
    after_pred = {"metric": "ttft_p95", "change": "below", "value": 1000.0, "after": "enable KV cache prefix sharing"}
    fixed_run = _make_streaming_fact("exec-fixed", module="plan-a", version="sha222222", engine="async_stream", threads=10, duration=60, ttft_p95=700.0)
    hint = prediction.check_after_fix_candidate(after_pred, src, fixed_run)
    assert hint is not None and "待人工确认" in hint and "sha222222" in hint


def test_heuristics_and_prompt_include_streaming_metrics():
    prompt_text = heuristics.get_heuristics_prompt()
    assert "TTFT" in prompt_text
    assert "TPOT" in prompt_text
    assert "stream_interruption_rate" in prompt_text
    assert "new_session_per_request" in prompt_text
    assert "tools/call" in prompt_text

    schema_metrics = REPORT_SCHEMA["properties"]["hypotheses"]["items"]["properties"]["prediction"]["properties"]["metric"]["enum"]
    for m in ("ttft_p95", "ttft_p99", "ttft_avg", "tpot_avg", "tokens_per_sec", "stream_interruption_rate"):
        assert m in schema_metrics

    built = build_analysis_prompt(
        summary_data={
            "total_requests": 100,
            "avg_response_time": 500,
            "percentiles": {"p95": 900},
            "streaming_metrics": {
                "kind": "llm_sse",
                "ttft_avg_ms": 320.0,
                "ttft_percentiles": {"p50": 280.0, "p95": 610.0, "p99": 780.0},
                "tpot_avg_ms": 28.5,
                "tokens_per_sec": 240.0,
                "stream_interruption_rate": 0.5,
            },
        },
        test_config={"concurrent_users": 10, "duration_seconds": 60},
        test_type="load",
    )
    assert "ttft_p95_ms" in built and "tokens_per_sec" in built


@pytest.mark.asyncio
async def test_fact_ledger_indexed_columns_fast_stat_and_retention_pruned(tmp_path, monkeypatch):
    jtl = tmp_path / "run-pruned" / "result.jtl"
    jtl.parent.mkdir(parents=True)
    jtl.write_text(
        "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect\n"
        "1700000000000,120,GET /chat,200,OK,t1,text,true,,128,64,1,1,http://127.0.0.1/chat,110,0,5\n",
        encoding="utf-8",
    )
    ledger = FactLedger(str(tmp_path / "facts.db"))
    try:
        fact = FactLedger.compute_from_jtl(str(jtl), "run-pruned", module="plan-1", version="abc9999")
        fact.project_id = "proj-ret"
        fact.engine = "async_stream"
        assert await ledger.save(fact)

        # Lightweight stat path should load without recomputing full SHA-256
        hash_calls = 0
        orig_hash = FactLedger._jtl_hash

        def counted_hash(path):
            nonlocal hash_calls
            hash_calls += 1
            return orig_hash(path)

        monkeypatch.setattr(FactLedger, "_jtl_hash", staticmethod(counted_hash))
        loaded_fast = await ledger.load("run-pruned")
        assert loaded_fast is not None
        assert loaded_fast.project_id == "proj-ret"
        assert loaded_fast.engine == "async_stream"
        assert hash_calls == 0

        # Explicit verify_digest=True forces SHA-256 verification
        loaded_verified = await ledger.load("run-pruned", verify_digest=True)
        assert loaded_verified is not None
        assert hash_calls == 1

        # Indexed project queries work
        assert await ledger.count_project_facts("proj-ret") == 1
        assert len(await ledger.get_project_facts("proj-ret")) == 1

        # Marking pruned before deleting JTL preserves historical fact readability
        assert await ledger.mark_pruned("run-pruned")
        jtl.unlink()
        loaded_after_prune = await ledger.load("run-pruned")
        assert loaded_after_prune is not None
        assert loaded_after_prune.jtl_status == "pruned"
        assert len(await ledger.get_project_facts("proj-ret")) == 1
    finally:
        await ledger.close()


def test_experience_fts5_hybrid_search_decay_and_real_citations(tmp_path, monkeypatch):
    store = LessonStore(str(tmp_path / "lessons.db"))
    monkeypatch.setattr(experience, "lesson_store", store)

    # Save a stale lesson with high cited_count (>90d old -> needs_review)
    old_doc = experience.save(
        "proj-exp",
        "known_issue",
        "Legacy DB lock",
        "Old lock contention on legacy orders table under 50 threads.",
        ["GET /orders"],
    )
    stale_ts = (datetime.now() - timedelta(days=150)).isoformat()
    store.update(
        old_doc.id,
        metadata={**old_doc.metadata, "cited_count": 40, "reviewed_at": stale_ts},
    )

    # Save a fresh lesson for the same label
    fresh_doc = experience.save(
        "proj-exp",
        "known_issue",
        "HikariCP pool exhaustion",
        "HikariCP connection pool exhausted with HTTP 503 when concurrency exceeds 30 threads.",
        ["GET /orders"],
    )

    # Save a cross-label lesson mentioning HTTP 429 rate limiting
    rate_limit_doc = experience.save(
        "proj-exp",
        "defect_retrospective",
        "Gateway 429 rate limit",
        "Upstream gateway triggers HTTP 429 Too Many Requests causing SSE stream interruption.",
        ["POST /v1/embeddings"],
    )

    # Fresh lesson beats stale heavily-cited lesson (breaks Matthew effect)
    ranked = experience.relevant("proj-exp", {"GET /orders"})
    assert ranked[0].id == fresh_doc.id

    # SQLite FTS5 cross-label search finds HikariCP and 429 even without matching label
    fts_hits = experience.search("proj-exp", query="429 stream interruption")
    assert any(doc.id == rate_limit_doc.id for doc in fts_hits)

    # Real citation counting: only lessons referenced in completed report get cited
    analysis = ReportAnalysis(
        analysis_status="completed",
        overall_assessment="Observed HikariCP pool exhaustion during peak load.",
        conclusion="Increase pool size and re-test.",
    )
    post_run._cite_referenced_experiences(analysis, [fresh_doc.id, rate_limit_doc.id])
    assert store.get(fresh_doc.id).metadata["cited_count"] == 1
    assert store.get(rate_limit_doc.id).metadata["cited_count"] == 0


@pytest.mark.asyncio
async def test_watchdog_agent_maps_ttft_p95_and_dedupes_deterministic_hypothesis(tmp_path, monkeypatch):
    from app.services.ai.agents.watchdog_agent import WatchdogAgent

    hl = HypothesisLedger(str(tmp_path / "hyp.db"))
    monkeypatch.setattr("app.services.ai.agents.watchdog_agent.hypothesis_ledger", hl)

    summary = DetailedTestSummary(
        total_requests=100,
        avg_response_time=1500.0,
        min_response_time=400.0,
        max_response_time=4000.0,
        error_rate=0.0,
        throughput=8.0,
        received_bytes_per_sec=1024.0,
        sent_bytes_per_sec=512.0,
        percentiles={"p50": 1200.0, "p95": 2500.0, "p99": 3200.0},
        streaming_metrics=StreamingMetricsSummary(
            kind="llm_sse",
            ttft_avg_ms=900.0,
            ttft_percentiles={"p50": 800.0, "p95": 1600.0, "p99": 2100.0},
            tpot_avg_ms=35.0,
            tokens_per_sec=120.0,
            stream_interruption_rate=0.0,
        ),
    )
    exe = TestExecutionInfo(
        id="exec-wd-1",
        test_plan_id="plan-llm",
        project_id="proj-wd",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(tmp_path / "plan.jmx"),
        summary=summary,
        context_snapshot={"test_config": {"concurrent_users": 10}, "git": {"git_sha": "deadbeef1234"}},
    )

    fake_eval = SimpleNamespace(
        verdict="fail",
        passed=0,
        failed=1,
        missing=0,
        items=[
            SimpleNamespace(
                id="req-1", metric="ttft_p95_ms",
                operator="lte",
                expected=800.0, unit="ms",
                actual=1600.0,
                passed=False,
                status="fail",
                label=None,
                transaction=None,
                matched_labels=[],
            )
        ],
    )

    try:
        agent = WatchdogAgent()
        fake_ev = SimpleNamespace(requirements=fake_eval, baseline=None, previous=None, server_metrics=None, load_generator=None, throughput_cap=None)
        async def _fake_build_evidence(*_a, **_kw):
            return fake_ev
        with (
            patch("app.services.ai.agents.watchdog_agent.store.peek_execution", return_value=exe),
            patch("app.services.evidence.build_evidence", side_effect=_fake_build_evidence),
        ):
            r1 = await agent.investigate("exec-wd-1", persist_hypotheses=True, deterministic_only=True)
            r2 = await agent.investigate("exec-wd-1", persist_hypotheses=True, deterministic_only=True)

        assert r1.root_cause_hypotheses[0]["prediction"]["metric"] == "ttft_p95"
        assert r1.root_cause_hypotheses[0]["hypothesis_id"] == r2.root_cause_hypotheses[0]["hypothesis_id"]
        stored = await hl.list_for_project("proj-wd")
        assert len(stored) == 1
    finally:
        await hl.close()


@pytest.mark.asyncio
async def test_headless_mcp_memory_tools_e2e_loop(tmp_path, monkeypatch):
    # Verify all 7 new memory tools are registered with exact risk levels
    tool_map = {t.name: t.risk for t in get_all_builtin_tools()}
    expected_tools = {
        "recall_project_memory": "read",
        "list_hypotheses": "read",
        "list_experiences": "read",
        "get_memory_overview": "read",
        "propose_hypothesis": "write",
        "decide_hypothesis": "write",
        "save_experience": "write",
    }
    for name, risk in expected_tools.items():
        assert tool_map.get(name) == risk

    fl = FactLedger(str(tmp_path / "f.db"))
    hl = HypothesisLedger(str(tmp_path / "h.db"))
    ls = LessonStore(str(tmp_path / "l.db"))
    monkeypatch.setattr(memory_tools_mod, "fact_ledger", fl)
    monkeypatch.setattr(memory_tools_mod, "hypothesis_ledger", hl)
    monkeypatch.setattr(analysis_context, "fact_ledger", fl)
    monkeypatch.setattr(analysis_context, "hypothesis_ledger", hl)
    monkeypatch.setattr(experience, "lesson_store", ls)

    try:
        fact = _make_streaming_fact("exec-mcp-1", project_id="proj-mcp", module="plan-mcp")
        assert await fl.save(fact)

        # 1. Propose hypothesis -> strictly untested
        p1 = await memory_tools_mod.propose_hypothesis(
            execution_id="exec-mcp-1",
            category="bottleneck",
            statement="Prefill queue saturates above 10 concurrent SSE streams",
            prediction={"metric": "ttft_p95", "change": "above", "value": 1500, "threads": 20},
        )
        assert "hypothesis" in p1
        h1_id = p1["hypothesis"]["hypothesis_id"]
        assert p1["hypothesis"]["status"] == "untested"
        assert p1["hypothesis"]["prediction"]["metric"] == "ttft_p95"

        # 2. List hypotheses -> retrieves hypothesis_id for start_verification_run
        listed = await memory_tools_mod.list_hypotheses(project_id="proj-mcp", status="untested")
        assert listed["total"] == 1
        assert listed["hypotheses"][0]["hypothesis_id"] == h1_id

        # 3. Propose replacement -> deprecates h1
        p2 = await memory_tools_mod.propose_hypothesis(
            execution_id="exec-mcp-1",
            category="bottleneck",
            statement="KV cache eviction drives TTFT spikes above 10 streams",
            replaces=h1_id[:8],
        )
        assert p2["replaced_hypothesis_id"] == h1_id
        assert (await hl.get(h1_id)).status == HypothesisStatus.DEPRECATED

        # 4. Decide hypothesis
        h2_id = p2["hypothesis"]["hypothesis_id"]
        decided = await memory_tools_mod.decide_hypothesis(h2_id, "confirmed", "Verified with GPU metrics")
        assert decided["hypothesis"]["status"] == "confirmed"

        # 5. Save and FTS5-search experience
        saved_exp = await memory_tools_mod.save_experience(
            project_id="proj-mcp",
            kind="known_issue",
            title="KV cache thrashing on vLLM",
            content="When prompt length exceeds 8k tokens at 10+ streams, vLLM KV cache evictions spike TTFT.",
            labels=["POST /v1/chat/completions"],
            source_execution_id="exec-mcp-1",
        )
        assert "experience" in saved_exp
        found_exp = await memory_tools_mod.list_experiences(project_id="proj-mcp", query="vLLM KV cache")
        assert found_exp["total"] == 1

        # 6. Recall project memory & overview
        recalled = await memory_tools_mod.recall_project_memory(project_id="proj-mcp", query="vLLM")
        assert recalled["counts"]["facts"] == 1
        assert recalled["counts"]["hypotheses"] == 2
        assert recalled["counts"]["experiences"] == 1

        overview = await memory_tools_mod.get_memory_overview("proj-mcp")
        assert overview["facts_count"] == 1
        assert overview["hypotheses"]["confirmed"] == 1
        assert overview["hypotheses"]["deprecated"] == 1
        assert overview["experiences"]["active"] == 1
    finally:
        await fl.close()
        await hl.close()


@pytest.mark.asyncio
async def test_local_guard_allows_readonly_memory_routes_for_mcp_tokens(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.core.config import settings
    from app.middleware.local_guard import LocalAccessMiddleware

    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", ["appr-tok"])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "")

    app = FastAPI()
    app.add_middleware(LocalAccessMiddleware)

    @app.get("/api/v1/executions/{eid}/memory")
    async def _mem(eid: str):
        return {"ok": eid}

    @app.get("/api/v1/memory/overview")
    async def _ov():
        return {"ok": True}

    @app.get("/api/v1/console/experiences")
    async def _cexp():
        return {"ok": True}

    @app.post("/api/v1/executions/{eid}/experiences")
    async def _post_exp(eid: str):
        return {"ok": eid}

    client = TestClient(app)
    mcp_headers = {"Authorization": "Bearer mcp-tok"}
    assert client.get("/api/v1/executions/run-1/memory", headers=mcp_headers).status_code == 200
    assert client.get("/api/v1/memory/overview?project_id=p", headers=mcp_headers).status_code == 200
    assert client.get("/api/v1/console/experiences?project_id=p", headers=mcp_headers).status_code == 200
    # Write memory HTTP route still requires admin token in headless mode
    assert client.post("/api/v1/executions/run-1/experiences", headers=mcp_headers).status_code == 403


@pytest.mark.asyncio
async def test_fact_ledger_backfills_indexed_columns_after_legacy_adopt(tmp_path, monkeypatch):
    """Legacy rows adopted into a fresh DB must have project_id/engine indexed columns backfilled."""
    import json
    import sqlite3
    legacy_db = tmp_path / "facts.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("""
        CREATE TABLE fact_sheets (
            execution_id TEXT PRIMARY KEY,
            module TEXT,
            version TEXT,
            test_type TEXT,
            jtl_path TEXT,
            jtl_hash TEXT,
            schema_version TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            facts_json TEXT NOT NULL
        )
    """)
    payload = json.dumps({
        "execution_id": "legacy-exec-1",
        "module": "plan-legacy",
        "version": "sha-legacy",
        "test_type": "load",
        "project_id": "proj-legacy",
        "engine": "async_stream",
        "schema_version": "1.0",
        "computed_at": "2026-01-01T00:00:00",
        "total_requests": 100,
        "avg_response_time": 50.0,
        "min_response_time": 10.0,
        "max_response_time": 120.0,
        "error_rate": 0.0,
        "throughput": 20.0,
        "received_bytes_per_sec": 0.0,
        "sent_bytes_per_sec": 0.0,
        "percentiles": {"p95": 90.0},
    })
    conn.execute(
        "INSERT INTO fact_sheets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("legacy-exec-1", "plan-legacy", "sha-legacy", "load", None, "", "1.0", "2026-01-01T00:00:00", payload),
    )
    conn.commit()
    conn.close()

    new_db = tmp_path / "memory.db"
    from app.services.ai.memory import storage as storage_mod
    monkeypatch.setattr(storage_mod.settings, 'BASE_DIR', str(tmp_path))
    ledger = FactLedger(db_path=str(new_db))
    ledger._adopted = False
    await ledger._ensure_table()
    count = await ledger.count_project_facts("proj-legacy")
    await ledger.close()
    assert count == 1


def test_lesson_store_backfills_fts5_for_preexisting_rows(tmp_path):
    """Rows already present in lessons table before FTS5 init must be indexed and searchable."""
    import sqlite3
    db_file = tmp_path / "lessons.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("""CREATE TABLE lessons (
        id TEXT PRIMARY KEY, doc_type TEXT NOT NULL, module TEXT NOT NULL, title TEXT NOT NULL,
        content TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '[]', source_execution_id TEXT,
        source_plan_id TEXT, metadata TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    conn.execute(
        "INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "pre-1", "experience", "proj-fts", "Redis connection pool exhaustion",
            "Increasing max_connections prevented timeouts under 200 threads",
            '["redis", "pool"]', None, None, '{"confidence": 0.8}',
            "2026-01-01T00:00:00", "2026-01-01T00:00:00",
        ),
    )
    conn.commit()
    conn.close()

    store_inst = LessonStore(db_path=str(db_file))
    scores = store_inst.fts_scores("proj-fts", "redis exhaustion")
    assert "pre-1" in scores and scores["pre-1"] > 0


@pytest.mark.asyncio
async def test_retention_skips_mark_pruned_when_no_jtl_and_keeps_jtl_on_db_error(tmp_path, monkeypatch):
    """prune() must not mark_pruned when JTL is absent, and must keep JTL if mark_pruned raises."""
    from datetime import datetime, timedelta
    from pathlib import Path
    from types import SimpleNamespace
    from app.services import report_retention
    from app.services.ai.memory import fact_ledger as fl_mod

    monkeypatch.setattr(report_retention.settings, "BASE_DIR", str(tmp_path))
    reports_dir = Path(report_retention.settings.REPORTS_DIR)
    reports_dir.mkdir(parents=True, exist_ok=True)

    # Execution 1: no JTL file -> mark_pruned must NOT be called
    run1 = reports_dir / "exec-no-jtl"
    (run1 / "html").mkdir(parents=True)
    (run1 / "html" / "index.html").write_text("hi", encoding="utf-8")

    # Execution 2: has JTL, but mark_pruned raises -> JTL must NOT be deleted
    run2 = reports_dir / "exec-db-err"
    run2.mkdir()
    jtl2 = run2 / "result.jtl"
    jtl2.write_text("timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n", encoding="utf-8")

    old_time = datetime.now() - timedelta(days=40)
    exec1 = SimpleNamespace(id="exec-no-jtl", status="completed", report_dir=str(run1), end_time=old_time, start_time=old_time)
    exec2 = SimpleNamespace(id="exec-db-err", status="completed", report_dir=str(run2), end_time=old_time, start_time=old_time)

    monkeypatch.setattr(report_retention, "store", SimpleNamespace(executions={"exec-no-jtl": exec1, "exec-db-err": exec2}))
    async def _no_protected():
        return set()
    monkeypatch.setattr(report_retention, "_protected", _no_protected)

    called_ids = []
    async def _fake_mark_pruned(exec_id, *, raise_on_error=False):
        called_ids.append(exec_id)
        if exec_id == "exec-db-err":
            raise RuntimeError("db locked")
        return True

    monkeypatch.setattr(fl_mod, "mark_pruned", _fake_mark_pruned)

    await report_retention.prune(days=7, include_jtl=True)
    assert called_ids == ["exec-db-err"]
    assert jtl2.exists(), "JTL must be preserved when mark_pruned fails"
