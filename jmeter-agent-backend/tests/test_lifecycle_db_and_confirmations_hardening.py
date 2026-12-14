import asyncio
import hashlib
import math
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.ids import validate_id
from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services.confirmations import confirmations, resolve_plan_sha256
from app.services.db_store import db_store
from app.services.execution_lifecycle import ExecutionLifecycle


@pytest.mark.asyncio
async def test_get_active_baseline_none_only_returns_project_level(tmp_path, monkeypatch):
    """Project-level get_active_baseline(project_id, None) must not return a plan-scoped baseline."""
    from app.models import db as db_mod
    from app.core.config import settings

    db_file = tmp_path / "test_baselines.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    db_mod._engine = None
    db_mod._session_factory = None
    await db_mod.init_db()

    await db_store.create_project({"id": "proj-b", "name": "Proj B"})
    await db_store.create_test_plan({
        "id": "plan-1",
        "project_id": "proj-b",
        "name": "Plan 1",
        "jmx_path": str(tmp_path / "plan.jmx"),
    })
    await db_store.create_baseline({
        "project_id": "proj-b",
        "test_plan_id": "plan-1",
        "name": "Plan Baseline",
        "is_active": True,
    })

    assert await db_store.get_active_baseline("proj-b", None) is None
    plan_active = await db_store.get_active_baseline("proj-b", "plan-1")
    assert plan_active is not None
    assert plan_active["name"] == "Plan Baseline"

    # Out-of-range int64 baseline IDs must return False/None instead of OverflowError
    assert await db_store.delete_baseline(1 << 80) is False
    assert await db_store.set_active_baseline(1 << 80) is None
    assert await db_store.delete_baseline(0) is False
    assert await db_store.set_active_baseline(-5) is None


@pytest.mark.asyncio
async def test_validate_source_skips_unresolvable_db_paths(tmp_path, monkeypatch):
    """_validate_source should use lightweight path queries and skip broken historical paths."""
    from app.core.config import settings

    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    target_jmx = outside_dir / "valid.jmx"
    target_jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")

    # Create a symlink loop to force OSError(ELOOP) on Path.resolve()
    loop_a = tmp_path / "loop_a.jmx"
    loop_b = tmp_path / "loop_b.jmx"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    monkeypatch.setattr(type(settings), "TEST_PLANS_DIR", property(lambda _self: str(plans_dir)))
    monkeypatch.setattr(db_store, "find_test_plan_by_path", AsyncMock(return_value=None))
    monkeypatch.setattr(db_store, "execution_source_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(
        db_store,
        "list_test_plan_paths",
        AsyncMock(return_value=[("p-bad", str(loop_a)), ("p-null", "bad\x00path"), ("p-ok", str(target_jmx))]),
    )
    monkeypatch.setattr(db_store, "list_execution_source_paths", AsyncMock(return_value=[]))

    lifecycle = ExecutionLifecycle()
    resolved = await lifecycle._validate_source(str(target_jmx))
    assert resolved == target_jmx.resolve()


@pytest.mark.asyncio
async def test_prepare_native_workload_bounds_plan_id_and_rejects_bad_concurrency(tmp_path, monkeypatch):
    """Auto-generated native plan_id must stay <= 50 chars and reject non-finite/bool concurrency."""
    from app.core.config import settings
    from app.services import execution_lifecycle as lc_mod

    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    monkeypatch.setattr(type(settings), "REPORTS_DIR", property(lambda _self: str(reports_dir)))

    long_project_id = "proj-" + ("a" * 40)  # 45 chars, valid under validate_id
    validate_id(long_project_id)

    monkeypatch.setattr(db_store, "get_project", AsyncMock(return_value={"id": long_project_id, "name": "Long"}))
    monkeypatch.setattr(db_store, "get_test_plan", AsyncMock(return_value=None))
    monkeypatch.setattr(db_store, "create_test_plan", AsyncMock(return_value={"storage_version": 1}))
    monkeypatch.setattr(lc_mod, "persist_execution", AsyncMock(return_value=None))

    lifecycle = ExecutionLifecycle()

    with pytest.raises(ValueError, match="concurrency"):
        await lifecycle.prepare_native_workload(
            {"workload_kind": "llm_sse", "target_url": "https://example.com/v1", "concurrency": math.inf},
            project_id=long_project_id,
        )

    with pytest.raises(ValueError, match="concurrency"):
        await lifecycle.prepare_native_workload(
            {"workload_kind": "llm_sse", "target_url": "https://example.com/v1", "concurrency": True},
            project_id=long_project_id,
        )

    execution = await lifecycle.prepare_native_workload(
        {"workload_kind": "llm_sse", "target_url": "https://example.com/v1", "concurrency": 2},
        project_id=long_project_id,
    )
    assert len(execution.test_plan_id) <= 50
    validate_id(execution.test_plan_id)


@pytest.mark.asyncio
async def test_run_emits_finished_and_preserves_cancelled_error_when_persist_fails(monkeypatch):
    """If _persist_owned_state fails during cancellation, finished must still emit and CancelledError propagate."""
    from app.services.storage import store

    lifecycle = ExecutionLifecycle()
    execution = TestExecutionInfo(
        id="exec-cancel-1",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/fake.jmx",
        status=TestExecutionStatus.PENDING,
    )
    async def fake_get_full(eid):
        return execution if eid == execution.id else None

    monkeypatch.setattr(store, "get_execution_full", fake_get_full)
    finished_events: list[str] = []

    async def fake_emit(ev: str, ex, *_args, **_kwargs):
        if ev == "finished":
            finished_events.append(ex.id)

    monkeypatch.setattr(lifecycle, "emit", fake_emit)
    monkeypatch.setattr(lifecycle, "_persist_owned_state", AsyncMock(side_effect=RuntimeError("db conflict")))

    async def cancel_before(_execution):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await lifecycle.run(execution.id, before_execute=cancel_before)

    assert finished_events == ["exec-cancel-1"]


@pytest.mark.asyncio
async def test_confirmations_streaming_sha256_and_bounded_offset(tmp_path, monkeypatch):
    """resolve_plan_sha256 matches sha256 digest and list_tickets clamps huge offsets."""
    from app.models import db as db_mod
    from app.core.config import settings

    plans_dir = Path(settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    jmx = plans_dir / "sample_streaming_sha256.jmx"
    payload = b"<jmeterTestPlan>" + (b"x" * 100_000) + b"</jmeterTestPlan>"
    jmx.write_bytes(payload)
    try:
        assert resolve_plan_sha256({"jmx_path": str(jmx)}) == hashlib.sha256(payload).hexdigest()
    finally:
        jmx.unlink(missing_ok=True)

    db_file = tmp_path / "test_conf.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    db_mod._engine = None
    db_mod._session_factory = None
    await db_mod.init_db()

    rows = await confirmations.list_tickets(status="pending", limit=10, offset=1 << 80)
    assert rows == []
