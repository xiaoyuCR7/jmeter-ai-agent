"""PR-Q3 regression tests: FactValidator, CJK FTS5 trigram memory, provenance scope,
read-only console, IM findings formatting, Watchdog streaming metrics, GoalRuntime lease & cancel,
and post_run.record_hypotheses early-return guard.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.api import console_routes
from app.models.schemas import (
    DetailedTestSummary,
    FactSheet,
    Hypothesis,
    HypothesisCategory,
    HypothesisStatus,
    StreamingMetricsSummary,
)
from app.services import im_channels, post_run
from app.services.ai.agents.watchdog_agent import _extract_summary_metrics
from app.services.ai.memory import experience as experience_store
from app.services.ai.memory.hypothesis_ledger import HypothesisLedger
from app.services.ai.memory.provenance import snapshot_scope
from app.services.ai.memory.validators import FactValidator, MetricClaimExtractor


# ---------------------------------------------------------------------------
# 1. FactValidator / MetricClaimExtractor
# ---------------------------------------------------------------------------

def test_metric_extractor_markdown_ttft_cjk_commas_and_value_first():
    extractor = MetricClaimExtractor()
    text = (
        "**P95 latency**: 142 ms\n"
        "TTFT_P95: 380 ms, TTFT (P95) 为 410 ms, 首字延迟(TTFT) P95: 420 ms\n"
        "断流率 1.5%\n"
        "总请求数 1,250\n"
        "Observed 0.2% error rate and 84.5 TPS with 62.4 tok/s.\n"
        "\n"
        "| Metric | Value |\n"
        "| --- | --- |\n"
        "| TPOT Avg (ms/tok) | 18.5 ms/tok |\n"
        "| TTFT (P95) | 395 ms |\n"
        "| 总请求数 | 1,250 |\n"
        "| 断流率 | 0.8% |\n"
    )
    claims = extractor.extract(text)
    by_name: dict[str, list[float]] = {}
    for c in claims:
        by_name.setdefault(c.metric_name, []).append(c.claimed_value)

    assert 142.0 in by_name.get("p95", [])
    # TTFT variants must NOT bleed into generic p95
    for ttft_val in (380.0, 410.0, 420.0, 395.0):
        assert ttft_val in by_name.get("ttft_p95", [])
        assert ttft_val not in by_name.get("p95", [])
    assert 1.5 in by_name.get("stream_interruption_rate", [])
    assert 0.8 in by_name.get("stream_interruption_rate", [])
    assert 1250.0 in by_name.get("total_requests", [])
    assert 0.2 in by_name.get("error_rate", [])
    assert 84.5 in by_name.get("throughput", [])
    assert 62.4 in by_name.get("tokens_per_sec", [])
    assert 18.5 in by_name.get("tpot_avg", [])


def test_fact_validator_accepts_markdown_and_streaming_claims():
    fact = FactSheet(
        execution_id="exec-val-1",
        total_requests=1250,
        error_rate=0.2,
        throughput=84.5,
        avg_response_time=95.0,
        min_response_time=12.0,
        max_response_time=520.0,
        percentiles={"p50": 80.0, "p90": 120.0, "p95": 142.0, "p99": 310.0},
        streaming_metrics=StreamingMetricsSummary(
            kind="llm_sse",
            ttft_avg_ms=210.0,
            ttft_percentiles={"p50": 190.0, "p95": 380.0, "p99": 490.0},
            tpot_avg_ms=18.5,
            tpot_p95_ms=28.0,
            tokens_per_sec=62.4,
            total_output_tokens=15000,
            stream_interruption_rate=1.5,
        ),
    )
    validator = FactValidator()
    report = (
        "**P95 latency**: 142 ms, 首字延迟(TTFT) P95 380 ms, 断流率 1.5%, "
        "总请求数 1,250, 0.2% error rate, 84.5 TPS."
    )
    res = validator.validate(report, fact)
    assert res.is_valid is True
    assert res.mismatches == []
    assert len(res.claims) >= 6


# ---------------------------------------------------------------------------
# 2. CJK FTS5 trigram migration & short-term substring fallback
# ---------------------------------------------------------------------------

def test_experience_fts5_migrates_legacy_unicode61_to_trigram_and_matches_cjk(tmp_path):
    db_file = str(tmp_path / "legacy_lessons.db")
    # Simulate a legacy database created with tokenize='unicode61'
    conn = sqlite3.connect(db_file)
    conn.execute("""CREATE TABLE lessons (
        id TEXT PRIMARY KEY, doc_type TEXT NOT NULL, module TEXT NOT NULL, title TEXT NOT NULL,
        content TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '[]', source_execution_id TEXT,
        source_plan_id TEXT, metadata TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    conn.execute("""CREATE VIRTUAL TABLE lessons_fts USING fts5(
        lesson_id UNINDEXED, project_id UNINDEXED, title, content, keywords, tokenize='unicode61'
    )""")
    now = datetime.now().isoformat()
    conn.execute(
        "INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "l1", "known_issue", "proj-cjk",
            "数据库连接池耗尽导致超时",
            "高并发下单时连接池满载，GC 停顿明显上升。",
            '["/api/orders"]', None, None, '{"status": "active"}', now, now,
        ),
    )
    conn.commit()
    conn.close()

    store_inst = experience_store.LessonStore(db_path=db_file)
    # Trigger _create() migration
    docs = store_inst.for_project("proj-cjk")
    assert len(docs) == 1
    assert store_inst.project_ids() == ["proj-cjk"]

    # Check sqlite_master upgraded to trigram (if SQLite supports trigram)
    check_conn = sqlite3.connect(db_file)
    sql = check_conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='lessons_fts'"
    ).fetchone()[0]
    check_conn.close()
    if store_inst._fts_tokenizer == "trigram":
        assert "trigram" in sql.lower()

    # CJK substring without spaces (3+ chars)
    scores_cjk = store_inst.fts_scores("proj-cjk", "连接池耗尽")
    assert "l1" in scores_cjk and scores_cjk["l1"] > 0

    # Short <3-char term ("GC" and "连接") must still match via substring merge
    scores_gc = store_inst.fts_scores("proj-cjk", "GC")
    assert "l1" in scores_gc and scores_gc["l1"] > 0
    scores_short_cjk = store_inst.fts_scores("proj-cjk", "连接")
    assert "l1" in scores_short_cjk and scores_short_cjk["l1"] > 0


# ---------------------------------------------------------------------------
# 3. Provenance snapshot_scope excludes volatile fields
# ---------------------------------------------------------------------------

def test_snapshot_scope_ignores_volatile_git_callback_and_purpose():
    base = {
        "project_id": "proj-1",
        "environment_fingerprint": "env-fp-1",
        "engine": "async_stream",
        "test_config": {"concurrent_users": 8, "duration_seconds": 30},
    }
    run_a = {
        **base,
        "git": {"git_sha": "aaaa1111", "branch": "feat/a"},
        "callback": {"url": "https://hooks.example.com/a"},
        "purpose": "pr-101-gate",
    }
    run_b = {
        **base,
        "git": {"git_sha": "bbbb2222", "branch": "feat/b"},
        "git_context": {"head_sha": "bbbb2222"},
        "callback_url": "https://hooks.example.com/b",
        "purpose": "pr-102-gate",
    }
    run_diff_load = {
        **base,
        "test_config": {"concurrent_users": 16, "duration_seconds": 30},
    }

    assert snapshot_scope(run_a) == snapshot_scope(run_b)
    assert snapshot_scope(run_a) != ""
    assert snapshot_scope(run_a) != snapshot_scope(run_diff_load)


# ---------------------------------------------------------------------------
# 4. HypothesisLedger locked reads & console_routes serialization/experiences
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hypothesis_ledger_locked_reads_and_console_helpers(tmp_path):
    ledger = HypothesisLedger(db_path=str(tmp_path / "hyp.db"))
    h1 = Hypothesis(
        hypothesis_id="h-exec-1",
        source_execution_id="exec-1",
        project_id="proj-a",
        module="plan-a",
        category=HypothesisCategory.BOTTLENECK,
        statement="Pool saturation at 16 threads",
        confidence=0.7,
        status=HypothesisStatus.UNTESTED,
    )
    h2 = Hypothesis(
        hypothesis_id="h-exec-2",
        source_execution_id="exec-2",
        project_id="proj-b",
        module="plan-b",
        category=HypothesisCategory.ROOT_CAUSE,
        statement="Verified on exec-1",
        confidence=0.8,
        status=HypothesisStatus.CONFIRMED,
        verified_by_execution_id="exec-1",
    )
    await ledger.add(h1)
    await ledger.add(h2)

    recent = await ledger.list_recent(limit=10)
    assert {h.hypothesis_id for h in recent} == {"h-exec-1", "h-exec-2"}

    for_exec1 = await ledger.list_for_execution("exec-1", limit=10)
    assert {h.hypothesis_id for h in for_exec1} == {"h-exec-1", "h-exec-2"}
    await ledger.close()


def test_console_serialize_fact_sheet_maps_error_count_and_computed_at():
    raw_sum = DetailedTestSummary(
        total_requests=200,
        error_count=4,
        error_rate=2.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        throughput=40.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
    )
    ts = datetime(2026, 12, 8, 12, 0, 0)
    fact = FactSheet(
        execution_id="exec-f1",
        module="plan-1",
        total_requests=200,
        error_rate=2.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        throughput=40.0,
        computed_at=ts,
        raw_summary=raw_sum,
    )
    ser = console_routes._serialize_fact_sheet(fact)
    assert ser["error_count"] == 4
    assert ser["failed_requests"] == 4
    assert ser["computed_at"] == ts.isoformat()
    assert ser["created_at"] == ts.isoformat()


@pytest.mark.asyncio
async def test_console_experiences_covers_persisted_projects_not_in_memory(tmp_path, monkeypatch):
    tmp_store = experience_store.LessonStore(db_path=str(tmp_path / "exp.db"))
    monkeypatch.setattr(experience_store, "lesson_store", tmp_store)
    experience_store.save("persisted-only-proj", "known_issue", "Cold start spike", "First run slow", ["POST /chat"])

    monkeypatch.setattr(console_routes, "store", SimpleNamespace(projects={}))
    items = await console_routes._load_console_experiences(None, limit=20)
    assert any(it["project_id"] == "persisted-only-proj" and it["labels"] == ["POST /chat"] for it in items)


def test_console_app_js_fixes_labels_project_dropdown_and_dedup():
    js_path = Path(__file__).resolve().parents[2] / "deploy" / "console" / "public" / "app.js"
    js = js_path.read_text(encoding="utf-8")
    assert "knownProjectIds" in js
    assert "exp.labels" in js
    assert "Array.isArray(data.experiences)" in js


# ---------------------------------------------------------------------------
# 5. IM formatting & Watchdog streaming metrics pass-through
# ---------------------------------------------------------------------------

def test_im_channels_formats_regression_findings_cleanly_without_raw_dict():
    findings = [
        {
            "kind": "requirement_failure",
            "requirement_id": "R1",
            "transaction": "chat-completions",
            "metric": "ttft_p95",
            "actual": 850.0,
            "operator": "<=",
            "expected": 500.0,
        },
        {
            "kind": "baseline_overall_regression",
            "metric": "p95",
            "baseline": 120.0,
            "target": 240.0,
            "delta_pct": 100.0,
        },
    ]
    payload = {
        "goal_id": "g-1",
        "goal_name": "LLM Watchdog",
        "gate_status": "fail",
        "narrative": "TTFT regression detected",
        "summary_metrics": {"p95_response_time": 240.0, "ttft_p95_ms": 850.0, "tokens_per_sec": 32.5},
        "regression_findings": findings,
    }
    slack_body = im_channels.SlackWebhookAdapter().build_body("goal.alert", payload)
    feishu_body = im_channels.FeishuWebhookAdapter().build_body("goal.alert", payload)
    slack_text = str(slack_body)
    feishu_text = str(feishu_body)
    for rendered in (slack_text, feishu_text):
        assert "{'kind':" not in rendered
        assert "Req R1 [chat-completions] ttft_p95 actual=850 vs <= 500" in rendered
        assert "Baseline p95: 120 -> 240 (+100.0%)" in rendered
        assert "850ms" in rendered
        assert "32.5 tok/s" in rendered


def test_watchdog_extract_summary_metrics_includes_streaming_metrics():
    summary = DetailedTestSummary(
        total_requests=100,
        error_rate=0.5,
        avg_response_time=120.0,
        min_response_time=20.0,
        max_response_time=400.0,
        p95_response_time=280.0,
        throughput=25.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        streaming_metrics=StreamingMetricsSummary(
            kind="llm_sse",
            ttft_avg_ms=150.0,
            ttft_percentiles={"p95": 310.0},
            tpot_avg_ms=22.5,
            tokens_per_sec=48.0,
            stream_interruption_rate=0.2,
        ),
    )
    metrics = _extract_summary_metrics(summary)
    assert metrics["ttft_p95_ms"] == 310.0
    assert metrics["tpot_avg_ms"] == 22.5
    assert metrics["tokens_per_sec"] == 48.0
    assert metrics["stream_interruption_rate"] == 0.2


# ---------------------------------------------------------------------------
# 6. post_run.record_hypotheses early-return guard
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_post_run_record_hypotheses_early_returns_without_ai_analysis(tmp_path):
    ledger = HypothesisLedger(db_path=str(tmp_path / "post_run_hyp.db"))
    ext_hyp = Hypothesis(
        hypothesis_id="ext-hyp-1",
        source_execution_id="exec-zero-key",
        project_id="proj-z",
        module="plan-z",
        category=HypothesisCategory.BOTTLENECK,
        statement="External LLM proposed hypothesis",
        confidence=0.8,
        status=HypothesisStatus.UNTESTED,
    )
    await ledger.add(ext_hyp)

    fake_exec = SimpleNamespace(id="exec-zero-key", ai_analysis=None)
    fake_fact = SimpleNamespace(project_id="proj-z", module="plan-z", version="v1", test_type="load", per_label={})

    with patch("app.services.ai.memory.hypothesis_ledger", ledger):
        await post_run.record_hypotheses(fake_exec, fake_fact)

    still_open = await ledger.get("ext-hyp-1")
    assert still_open is not None
    assert still_open.status == HypothesisStatus.UNTESTED
    await ledger.close()


# ---------------------------------------------------------------------------
# 7. GoalRuntime stale-lease guard after _drain_pending_alerts
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_goal_runtime_aborts_commit_when_lease_lost_during_drain():
    from app.models.db import GoalRunLogModel, WatchGoalModel, get_session_factory, init_db
    from app.services.goal_runtime import GoalRuntime

    await init_db()
    factory = get_session_factory()
    runtime = GoalRuntime()
    goal_id = "goal-pr-q3-lease-guard"

    async with factory() as session:
        existing = await session.get(WatchGoalModel, goal_id)
        if existing is not None:
            await session.delete(existing)
            await session.commit()
        goal = WatchGoalModel(
            id=goal_id,
            name="Lease Guard Goal",
            project_id="proj-lease",
            interval_seconds=60,
            status="active",
        )
        session.add(goal)
        await session.commit()

    async def _steal_lease_and_return(*args, **kwargs):
        async with factory() as s:
            g = await s.get(WatchGoalModel, goal_id)
            assert g is not None
            g.lease_owner = "other-worker-token"
            await s.commit()
        return {"attempted": 1, "delivered_count": 1, "remaining_count": 0, "last_execution_id": "exec-drain-1", "last_error": None, "last_gate_status": "fail", "last_summary": "regressed"}

    try:
        with patch.object(runtime, "_drain_pending_alerts", side_effect=_steal_lease_and_return):
            res = await runtime.run_goal_once(goal_id, force=True)
        assert res["skipped"] is True
        assert res["reason"] == "lease_lost"

        async with factory() as session:
            g = await session.get(WatchGoalModel, goal_id)
            assert g is not None
            assert g.lease_owner == "other-worker-token"
    finally:
        async with factory() as session:
            g = await session.get(WatchGoalModel, goal_id)
            if g is not None:
                await session.delete(g)
                await session.commit()
