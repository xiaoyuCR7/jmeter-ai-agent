"""Regression tests for async_stream_engine/server_metrics thread offload and policy size bounds."""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.services import policy, server_metrics
from app.services.engines.async_stream_engine import AsyncStreamEngine


@pytest.mark.asyncio
async def test_async_stream_engine_rejects_oversized_workload_spec(tmp_path):
    big = tmp_path / "huge.json"
    with open(big, "wb") as f:
        f.truncate(5 * 1024 * 1024 + 10)

    engine = AsyncStreamEngine()
    with pytest.raises(ValueError, match="exceeds size limit"):
        await engine.execute(str(big), execution_id="exec-oversize-1")


@pytest.mark.asyncio
async def test_server_metrics_evidence_for_offloads_blocking_store_cache(tmp_path, monkeypatch):
    cfg = server_metrics.MonitoringConfig(
        prometheus_url="http://127.0.0.1:9090",
        queries=[server_metrics.MetricQuery(name="cpu", promql="up", unit="%")],
        step_seconds=15,
    )
    now = datetime(2026, 1, 1, 12, 0, 0)
    execution = {
        "report_dir": str(tmp_path),
        "start_time": now,
        "end_time": now + timedelta(minutes=1),
        "summary": {"timeline_segments": []},
    }
    monkeypatch.setattr(server_metrics, "get_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(
        server_metrics,
        "collect",
        AsyncMock(return_value={"prometheus_url": "http://127.0.0.1:9090", "step_seconds": 15, "results": []}),
    )

    store_started = threading.Event()
    allow_store_finish = threading.Event()

    def slow_store_cache(_report_dir, _raw, **_kwargs):
        store_started.set()
        assert allow_store_finish.wait(timeout=2.0), "event loop did not progress while store_cache blocked"

    monkeypatch.setattr(server_metrics, "store_cache", slow_store_cache)

    ticks_during_store = 0

    async def heartbeat():
        nonlocal ticks_during_store
        deadline = asyncio.get_running_loop().time() + 2.0
        while not store_started.is_set():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.005)
        for _ in range(3):
            await asyncio.sleep(0.005)
            ticks_during_store += 1
        allow_store_finish.set()

    hb_task = asyncio.create_task(heartbeat())
    res = await server_metrics.evidence_for(execution, 'default', force_refresh=True)
    await hb_task
    assert res["status"] in ("no_data", "ok")
    assert ticks_during_store == 3


def test_store_cache_ignores_stale_generation(tmp_path):
    older_gen = server_metrics._next_cache_generation(str(tmp_path))
    newer_gen = server_metrics._next_cache_generation(str(tmp_path))
    assert older_gen is not None and newer_gen is not None and newer_gen > older_gen

    server_metrics.store_cache(str(tmp_path), {"prometheus_url": "http://new", "metrics": []}, generation=newer_gen)
    server_metrics.store_cache(str(tmp_path), {"prometheus_url": "http://old", "metrics": []}, generation=older_gen)

    cached = server_metrics.load_cached(str(tmp_path))
    assert cached is not None
    assert cached["prometheus_url"] == "http://new"


def test_load_policy_fails_closed_on_oversized_file(tmp_path, monkeypatch):
    big_policy = tmp_path / "policy.yaml"
    with open(big_policy, "wb") as f:
        f.truncate(1 * 1024 * 1024 + 64)

    policy.clear_policy_cache()

    def boom(*_args, **_kwargs):
        raise AssertionError("yaml.safe_load must not be called on oversized policy file")

    monkeypatch.setattr(policy.yaml, "safe_load", boom)
    ev = policy.load_policy(str(big_policy))
    assert ev.config is None
    assert ev.load_error and "size limit" in ev.load_error


def test_policy_denies_oversized_plan_file(tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    big_plan = tmp_path / "huge.jmx"
    with open(big_plan, "wb") as f:
        f.truncate(20 * 1024 * 1024 + 64)

    ev = policy.PolicyEvaluator(policy.PolicyConfig(allowed_hosts=["*"]))
    decision = ev.evaluate("execute_test", {"jmx_path": str(big_plan)})
    assert decision.action == "deny"
    assert decision.matched_rule == "plan_exceeds_size_limit"
