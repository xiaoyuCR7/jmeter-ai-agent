"""Tests for execution_lifecycle, evidence, and experiments async/validation hardening."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.models.schemas import TestConfig, TestPlanInfo, TestType
from app.services import evidence as evidence_service
from app.services import execution_lifecycle as lifecycle_mod
from app.services import experiments as experiments_mod
from app.services.storage import store


def test_parse_finite_int_handles_overflow_as_value_error():
    assert lifecycle_mod._parse_finite_int(10, "concurrency") == 10
    assert lifecycle_mod._parse_finite_int("", "concurrency", default=5) == 5

    with pytest.raises(ValueError, match="finite number"):
        lifecycle_mod._parse_finite_int(10**400, "concurrency")

    with pytest.raises(ValueError, match="finite number"):
        lifecycle_mod._parse_finite_int(float("inf"), "concurrency")

    with pytest.raises(ValueError, match="finite number"):
        lifecycle_mod._parse_finite_int(True, "concurrency")


@pytest.mark.asyncio
async def test_lifecycle_wait_and_cancel_use_async_get_execution_full(monkeypatch):
    called: list[str] = []

    def forbid_sync_get(execution_id: str):
        raise AssertionError("sync store.get_execution should not be called")

    async def fake_get_full(execution_id: str):
        called.append(execution_id)
        return None

    monkeypatch.setattr(store, "get_execution", forbid_sync_get)
    monkeypatch.setattr(store, "get_execution_full", fake_get_full)

    assert await lifecycle_mod.execution_lifecycle.wait("exec123") is None
    assert await lifecycle_mod.execution_lifecycle.cancel("exec123") is False
    assert called == ["exec123", "exec123"]


@pytest.mark.asyncio
async def test_evidence_baseline_lookup_uses_async_get_execution_full(monkeypatch):
    def forbid_sync_get(execution_id: str):
        raise AssertionError("sync store.get_execution should not be called in evidence.build")

    async def fake_get_full(execution_id: str):
        return SimpleNamespace(context_snapshot={"git": {"git_sha": "base111"}})

    monkeypatch.setattr(store, "get_execution", forbid_sync_get)
    monkeypatch.setattr(store, "get_execution_full", fake_get_full)
    async def fake_baseline(*_a, **_k):
        return {"baseline": {"execution_id": "base_exec_1"}}

    async def fake_reqs(*_a, **_k):
        return None

    async def fake_server(*_a, **_k):
        return None

    monkeypatch.setattr(evidence_service.baseline_compare, "evidence_for", fake_baseline)
    monkeypatch.setattr(evidence_service.requirement_service, "get_requirements", fake_reqs)
    monkeypatch.setattr(evidence_service.server_metrics, "evidence_for", fake_server)
    monkeypatch.setattr(evidence_service.run_diagnostics, "build", lambda *_a, **_k: {})

    execution = {
        "id": "cur_exec_1",
        "project_id": "p1",
        "test_plan_id": "tp1",
        "status": "completed",
        "summary": {"total_requests": 10, "error_rate": 0.0},
        "context_snapshot": {"git": {"git_sha": "head222"}},
    }
    from app.models.schemas import DetailedTestSummary

    summary = DetailedTestSummary(
        total_requests=10,
        successful_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=10.0,
        min_response_time=5.0,
        max_response_time=20.0,
        p50=10.0,
        p90=15.0,
        p95=18.0,
        p99=20.0,
        throughput=5.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
    )
    report = await evidence_service.build_evidence(execution, summary)
    assert report.git_context["base_sha"] == "base111"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_duration",
    [True, False, float("nan"), float("inf"), 1.5, 10**400, "not-a-number", 0, 3601],
)
async def test_experiments_rejects_invalid_step_duration_seconds(bad_duration, tmp_path, monkeypatch):
    plan_file = tmp_path / "native.workload.json"
    plan_file.write_text('{"workload_kind": "stream"}', encoding="utf-8")
    plan = TestPlanInfo(
        id="np1",
        project_id="default",
        name="Native Plan",
        jmx_path=str(plan_file),
        created_at=datetime.now(),
        test_config=TestConfig(test_type=next(iter(TestType))),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, "np1", plan)

    with pytest.raises(ValueError, match="step_duration_seconds must be between 1 and 3600"):
        await experiments_mod.start_capacity_search(
            "np1",
            start_threads=1,
            max_threads=4,
            factor=2.0,
            step_duration_seconds=bad_duration,
        )


def test_experiments_recover_searches_remains_synchronous(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments_mod, "_searches_dir", lambda: str(tmp_path))
    experiments_mod.recover_searches()


@pytest.mark.asyncio
async def test_experiments_save_is_offloaded_in_async_run_step(monkeypatch):
    saved: list = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        saved.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(experiments_mod.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(experiments_mod, "_save", lambda search: None)
    monkeypatch.setattr(experiments_mod, "_check_step_policy", lambda *a, **k: "policy denied")

    search = experiments_mod.CapacitySearch(
        id="s1",
        plan_id="p1",
        project_id="default",
        max_error_rate=5.0,
        steps=[experiments_mod.CapacityStep(threads=10)],
    )
    ok = await experiments_mod._run_step(search, None, search.steps[0], {})
    assert ok is False
    assert experiments_mod._save in saved
