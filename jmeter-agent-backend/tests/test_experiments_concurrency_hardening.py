import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import experiments


def test_prepare_native_spec_rejects_bool_and_non_positive_concurrency(tmp_path):
    spec_file = tmp_path / "workload.json"
    plan = SimpleNamespace(jmx_path=str(spec_file))

    for bad in (True, False, 0, -5):
        spec_file.write_text(json.dumps({"target_url": "http://localhost:8080/v1", "concurrency": bad}), encoding="utf-8")
        with pytest.raises(ValueError, match="concurrency"):
            experiments._prepare_native_spec_and_headers(plan)


def test_start_capacity_search_serializes_concurrent_starts_and_cleans_up_on_save_error(monkeypatch):
    fake_plan = SimpleNamespace(id="plan-1", project_id="proj-1", jmx_path="/tmp/plan.jmx")
    monkeypatch.setattr(experiments.store, "get_test_plan", lambda pid: fake_plan if pid == "plan-1" else None)
    monkeypatch.setattr(experiments, "_check_step_policy", lambda *a, **kw: None)
    monkeypatch.setattr(experiments, "_running", {})

    async def slow_prepare(*args, **kwargs):
        await asyncio.sleep(0.05)
        return SimpleNamespace(id="exec-1", jmx_path="/tmp/plan.jmx")

    monkeypatch.setattr(experiments.execution_lifecycle, "prepare", slow_prepare)
    cancel_mock = AsyncMock()
    monkeypatch.setattr(experiments.execution_lifecycle, "cancel", cancel_mock)

    # 1. If _save fails, prepared execution must be cancelled.
    monkeypatch.setattr(experiments, "_save", lambda _search: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(experiments.start_capacity_search("plan-1", start_threads=10, max_threads=20))
    cancel_mock.assert_awaited_once_with("exec-1")

    # 2. Concurrent starts must not both succeed (second must hit RuntimeError).
    saved = []
    monkeypatch.setattr(experiments, "_save", lambda search: saved.append(search))

    async def fake_search(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(experiments, "_search", fake_search)

    async def run_both():
        results = await asyncio.gather(
            experiments.start_capacity_search("plan-1", start_threads=10, max_threads=20),
            experiments.start_capacity_search("plan-1", start_threads=10, max_threads=20),
            return_exceptions=True,
        )
        for task in list(experiments._running.values()):
            task.cancel()
        await asyncio.gather(*experiments._running.values(), return_exceptions=True)
        experiments._running.clear()
        return results

    results = asyncio.run(run_both())
    successes = [r for r in results if isinstance(r, experiments.CapacitySearch)]
    errors = [r for r in results if isinstance(r, RuntimeError)]
    assert len(successes) == 1
    assert len(errors) == 1
