"""Regression tests for execution lifecycle cleanup, container trial mode,
detached project mutations, SQLite memory transactions, report trend division,
and concurrent reanalysis serialization."""
import asyncio
from datetime import datetime
from pathlib import Path
import sqlite3

import pytest

from app.api import project_routes
from app.core.errors import ServiceError
from app.models.schemas import (
    CreateEnvironmentRequest,
    DetailedTestSummary,
    EnvironmentConfig,
    ProjectEnvironments,
    ProjectInfo,
    TestExecutionInfo,
    TestExecutionStatus,
    TimelineSegment,
    UpdateEnvironmentRequest,
    UpdateProjectRequest,
)
from app.services import post_run
from app.services.ai.memory import experience
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.hypothesis_ledger import HypothesisLedger
from app.services.ai.memory.storage import MemoryDatabase
from app.services.execution_lifecycle import ExecutionLifecycle
from app.services.jmeter import live_stats, load_generator, run_guard
from app.services.jmeter.executor import JMeterExecutor
from app.services.jmeter.report_parser import ReportParser
from app.services.storage import store


# ── 1. executor.py container-mode trial run ──────────────────────────────────


def test_container_command_handles_trial_mode_without_html_output(tmp_path, monkeypatch):
    jmx = tmp_path / "plan.jmx"
    jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    jtl = out_dir / "result.jtl"
    log = out_dir / "jmeter.log"
    html = out_dir / "html"

    from app.core.config import settings
    monkeypatch.setattr(settings, "JMETER_EXECUTION_MODE", "container")
    monkeypatch.setattr(settings, "JMETER_CONTAINER_IMAGE", "justb4/jmeter@sha256:" + "a" * 64)
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    monkeypatch.setattr("app.services.jmeter.executor.shutil.which", lambda _name: "/usr/bin/docker")
    executor = JMeterExecutor()

    cmd, _, _, _ = executor._build_command(str(jmx), str(out_dir), trial=True)
    assert "-o" not in cmd

    entry = {"working_directory": str(tmp_path)}
    docker_cmd = executor._container_command(cmd, entry)
    assert "/usr/bin/docker" == docker_cmd[0]
    assert "-o" not in docker_cmd
    assert "/input/test.jmx" in docker_cmd
    assert "/output/result.jtl" in docker_cmd
    assert "/output/jmeter.log" in docker_cmd


# ── 2. execution_lifecycle.py cancel during sampler.start & deleted exec ─────


@pytest.mark.asyncio
async def test_cancel_when_execution_deleted_mid_cancel_cleans_maps(monkeypatch):
    lc = ExecutionLifecycle()
    exec_id = "exec-del-mid-cancel"
    lc._runtime_headers[exec_id] = {"Authorization": "Bearer secret"}
    lc._runtime_target_urls[exec_id] = "https://api.example.com"
    lc._ticket_approved_executions.add(exec_id)
    lc._prepared.add(exec_id)

    ex = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan-1",
        project_id="default",
        status=TestExecutionStatus.RUNNING,
        jmx_path="/tmp/test.jmx",
    )
    calls = {"n": 0}
    async def fake_get(_eid):
        calls["n"] += 1
        return ex if calls["n"] == 1 else None
    class DummyExec:
        def owns(self, eid):
            return eid == exec_id
        async def cancel(self, eid):
            return True
    lc._executors[exec_id] = DummyExec()
    monkeypatch.setattr(store, "get_execution_full", fake_get)
    ok = await lc.cancel(exec_id)
    assert ok is True
    assert exec_id not in lc._runtime_headers
    assert exec_id not in lc._runtime_target_urls
    assert exec_id not in lc._ticket_approved_executions
    assert exec_id not in lc._prepared


@pytest.mark.asyncio
async def test_sampler_start_cancellation_cleans_guard_and_live_stats(tmp_path, monkeypatch):
    lc = ExecutionLifecycle()
    exec_id = "exec-cancel-sampler"
    plan_file = tmp_path / "p.jmx"
    plan_file.write_text("<jmeterTestPlan/>", encoding="utf-8")
    report_dir = tmp_path / "report"
    report_dir.mkdir()

    execution = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan-1",
        project_id="default",
        status=TestExecutionStatus.PENDING,
        jmx_path=str(plan_file),
        source_jmx_path=str(plan_file),
        source_sha256="be7613f4d08d4f49d35d35d59fd58d916a69f854e02e389ddab9f0f9fa49feba",
        report_dir=str(report_dir),
    )
    store.set_execution(exec_id, execution)

    guard_cancelled = asyncio.Event()

    async def fake_watch(_jtl, _cb, live=None):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            guard_cancelled.set()
            raise

    class FailingSampler:
        async def start(self):
            await asyncio.sleep(0)
            raise asyncio.CancelledError()

        async def stop(self):
            return None

    class DummySlot:
        async def aclose(self):
            return None

    class DummyScheduler:
        async def reserve(self, _eid):
            return DummySlot()
        def note_run_finished(self):
            return None

    monkeypatch.setattr(run_guard, "watch", fake_watch)
    monkeypatch.setattr(load_generator, "Sampler", FailingSampler)
    monkeypatch.setattr("app.services.execution_lifecycle.get_scheduler", lambda: DummyScheduler())
    monkeypatch.setattr("app.services.execution_lifecycle._planned_load", lambda _p: (10, 1))

    async def fake_persist(_ex):
        return None

    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", fake_persist)
    monkeypatch.setattr(lc, "_persist_owned_state", fake_persist)
    monkeypatch.setattr(lc, "emit", lambda *_a, **_kw: asyncio.sleep(0))

    try:
        with pytest.raises(asyncio.CancelledError):
            await lc.run(exec_id, executor=object())
        assert guard_cancelled.is_set()
        assert live_stats.get(exec_id) is None
    finally:
        live_stats.finish(exec_id)
        store.executions.pop(exec_id, None)


# ── 3. project_routes.py detached copy before DB persistence ─────────────────


@pytest.mark.asyncio
async def test_project_routes_do_not_mutate_cache_on_persist_failure(monkeypatch):
    pid = "proj-detach-test"
    env1 = EnvironmentConfig(id="env-1", name="Dev", base_url="http://dev.local")
    env2 = EnvironmentConfig(id="env-2", name="Stage", base_url="http://stage.local")
    original = ProjectInfo(
        id=pid,
        name="Original Name",
        description="Original Desc",
        environments=ProjectEnvironments(active_id="env-1", environments=[env1, env2]),
    )
    store.projects[pid] = original

    async def failing_persist(_project):
        raise ServiceError(409, "conflict")

    monkeypatch.setattr(project_routes, "_persist_project", failing_persist)

    try:
        with pytest.raises(ServiceError):
            await project_routes.update_project(pid, UpdateProjectRequest(name="Mutated"))
        assert store.projects[pid].name == "Original Name"

        with pytest.raises(ServiceError):
            await project_routes.create_environment(
                pid, CreateEnvironmentRequest(name="Prod", base_url="http://prod.local")
            )
        assert len(store.projects[pid].environments.environments) == 2

        with pytest.raises(ServiceError):
            await project_routes.update_environment(pid, "env-1", UpdateEnvironmentRequest(name="Changed"))
        assert store.projects[pid].environments.environments[0].name == "Dev"

        with pytest.raises(ServiceError):
            await project_routes.delete_environment(pid, "env-2")
        assert len(store.projects[pid].environments.environments) == 2

        with pytest.raises(ServiceError):
            await project_routes.set_active_environment(pid, "env-2")
        assert store.projects[pid].environments.active_id == "env-1"
    finally:
        store.projects.pop(pid, None)


# ── 4. SQLite memory rollback / DETACH / experience.forget_project >200 ──────


@pytest.mark.asyncio
async def test_adopt_legacy_rolls_back_and_detaches_on_insert_failure(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    legacy_path = tmp_path / "legacy_items.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.execute("CREATE TABLE items (id TEXT, required_val TEXT)")
    conn.execute("INSERT INTO items VALUES ('k1', NULL)")  # violates NOT NULL in main
    conn.commit()
    conn.close()

    class DummyMemoryDB(MemoryDatabase):
        TABLE = "items"
        LEGACY_FILE = "legacy_items.db"

        async def _ensure_table(self):
            db = await self._get_db()
            await db.execute("CREATE TABLE IF NOT EXISTS items (id TEXT PRIMARY KEY, required_val TEXT)")
            await db.execute(
                "CREATE TRIGGER IF NOT EXISTS fail_insert BEFORE INSERT ON items "
                "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END;"
            )
            await self._adopt_legacy(db)

    mdb = DummyMemoryDB(str(tmp_path / "main.db"))
    mdb._adopted = False
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await mdb._ensure_table()

        db = await mdb._get_db()
        assert not db.in_transaction
        dbs = [row[1] async for row in await db.execute("PRAGMA database_list")]
        assert "legacy" not in dbs
    finally:
        await mdb.close()


@pytest.mark.asyncio
async def test_fact_and_hypothesis_ledgers_rollback_on_commit_error(tmp_path):
    fl = FactLedger(str(tmp_path / "facts.db"))
    hl = HypothesisLedger(str(tmp_path / "hyps.db"))
    try:
        await fl._ensure_table()
        db = await fl._get_db()
        await db.execute(
            "INSERT INTO fact_sheets (execution_id, schema_version, computed_at, project_id, facts_json, jtl_status) "
            "VALUES ('e1', '1.0', '2026-12-10T00:00:00', 'p1', '{\"execution_id\": \"e1\"}', 'ok')"
        )
        await db.commit()

        async def noop_ensure():
            return None

        fl._ensure_table = noop_ensure
        orig_commit = db.commit

        async def boom_commit():
            raise asyncio.CancelledError()

        db.commit = boom_commit
        with pytest.raises(asyncio.CancelledError):
            await fl.annotate("e1", version="abc123")
        db.commit = orig_commit
        assert not db.in_transaction

        await hl._ensure_table()
        hl._ensure_table = noop_ensure
        hdb = await hl._get_db()
        orig_hcommit = hdb.commit
        hdb.commit = boom_commit
        with pytest.raises(asyncio.CancelledError):
            await hl.expire("p1", 30)
        hdb.commit = orig_hcommit
        assert not hdb.in_transaction
    finally:
        await fl.close()
        await hl.close()


def test_experience_forget_project_deletes_more_than_200_lessons(tmp_path, monkeypatch):
    ls = experience.LessonStore(str(tmp_path / "lessons.db"))
    monkeypatch.setattr(experience, "lesson_store", ls)

    for idx in range(205):
        ls.add(
            experience.Lesson(
                id=f"lesson-{idx}",
                doc_type=next(iter(experience.KINDS)),
                module="proj-many",
                title=f"Lesson {idx}",
                content=f"Detail {idx}",
                keywords=["api"],
                metadata={"status": "retired" if idx % 2 == 0 else "active"},
            )
        )

    removed = experience.forget_project("proj-many")
    assert removed == 205
    assert ls.for_project("proj-many") == []
    assert ls.fts_scores("proj-many", "Lesson") == {}


# ── 5. report_parser.py ZeroDivisionError when first_half_avg == 0 ───────────


def test_report_parser_analyze_trend_handles_zero_first_half_avg():
    parser = ReportParser()
    segments = [
        TimelineSegment(
            time_range="0-10s",
            request_count=50,
            error_count=0,
            error_rate=0.0,
            avg_response_time=0.0,
            p95_response_time=0.0,
            max_response_time=0.0,
            throughput=5.0,
        ),
        TimelineSegment(
            time_range="10-20s",
            request_count=50,
            error_count=0,
            error_rate=0.0,
            avg_response_time=2.0,
            p95_response_time=3.0,
            max_response_time=4.0,
            throughput=5.0,
        ),
        TimelineSegment(
            time_range="20-30s",
            request_count=50,
            error_count=0,
            error_rate=0.0,
            avg_response_time=5.0,
            p95_response_time=8.0,
            max_response_time=10.0,
            throughput=5.0,
        ),
    ]
    trend = parser._analyze_trend(segments)
    assert trend.trend_direction in ("stable", "fluctuating", "degrading", "improving")


# ── 6. post_run.py concurrent start_reanalysis serialization ─────────────────


@pytest.mark.asyncio
async def test_concurrent_start_reanalysis_allows_only_one(tmp_path, monkeypatch):
    exec_id = "exec-reanalyze-race"
    execution = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan-1",
        project_id="default",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(tmp_path / "plan.jmx"),
        report_dir=str(tmp_path),
        summary=DetailedTestSummary(
            total_requests=10,
            successful_requests=10,
            failed_requests=0,
            error_rate=0.0,
            avg_response_time=20.0,
            min_response_time=10.0,
            max_response_time=40.0,
            p50_response_time=20.0,
            p90_response_time=30.0,
            p95_response_time=35.0,
            p99_response_time=38.0,
            throughput=10.0,
            duration_seconds=10.0,
            received_bytes_per_sec=0.0,
            sent_bytes_per_sec=0.0,
        ),
    )
    store.set_execution(exec_id, execution)

    async def slow_persist(_ex):
        await asyncio.sleep(0.05)

    async def fake_reanalyze(_ex, _model, _lang=None):
        await asyncio.sleep(0.01)

    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", slow_persist)
    monkeypatch.setattr(post_run, "_reanalyze", fake_reanalyze)

    try:
        results = await asyncio.gather(
            post_run.start_reanalysis(exec_id),
            post_run.start_reanalysis(exec_id),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, TestExecutionInfo)]
        errors = [r for r in results if isinstance(r, RuntimeError)]
        assert len(successes) == 1
        assert len(errors) == 1
        task = post_run._reanalyses.get(exec_id)
        if task:
            await asyncio.gather(task, return_exceptions=True)
    finally:
        post_run._reanalyses.pop(exec_id, None)
        post_run._starting_reanalyses.discard(exec_id)
        store.executions.pop(exec_id, None)


def test_lesson_store_commits_initialization_before_delete_project_failure(tmp_path, monkeypatch):
    from app.services.ai.memory.experience import Lesson, LessonStore

    legacy = [
        Lesson(id="leg-1", doc_type="known_issue", module="other-proj", title="Legacy", content="Keep me"),
        Lesson(id="leg-2", doc_type="known_issue", module="del-proj", title="Delete", content="Target"),
    ]
    monkeypatch.setattr("app.services.ai.memory.experience._legacy_lessons", lambda: list(legacy))
    ls = LessonStore(db_path=str(tmp_path / "lessons.db"))
    ls._adopt = True

    def boom(_db, _lid):
        raise RuntimeError("simulated fts delete failure")

    monkeypatch.setattr(ls, "_fts_delete", boom)
    with pytest.raises(RuntimeError, match="simulated fts delete failure"):
        ls.delete_project("del-proj")

    # Initialization and legacy imports were committed prior to delete_project, and failed delete rolled back cleanly.
    assert ls.get("leg-1") is not None
    assert ls.get("leg-2") is not None


@pytest.mark.asyncio
async def test_cancel_retains_prepared_when_terminal_persistence_fails(monkeypatch):
    from app.models.schemas import TestExecutionInfo, TestExecutionStatus
    from app.services.execution_lifecycle import ExecutionLifecycle
    from app.services.storage import store

    lc = ExecutionLifecycle()
    exec_id = "exec-cancel-persist-fail"
    store.executions[exec_id] = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.RUNNING,
    )
    lc._prepared.add(exec_id)
    lc._runtime_headers[exec_id] = {"Authorization": "Bearer secret"}

    async def fail_persist(_execution):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", fail_persist)
    monkeypatch.setattr("app.services.execution_lifecycle.get_executor", lambda: object())
    try:
        with pytest.raises(RuntimeError, match="db unavailable"):
            await lc.cancel(exec_id)
        assert exec_id in lc._prepared
        assert exec_id not in lc._runtime_headers
    finally:
        store.executions.pop(exec_id, None)
        lc._prepared.discard(exec_id)
