"""Regression tests for async_stream_engine/server_metrics thread offload and policy size bounds."""
from __future__ import annotations

import asyncio
import time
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

    def slow_store_cache(_report_dir, _raw):
        time.sleep(0.15)

    monkeypatch.setattr(server_metrics, "store_cache", slow_store_cache)

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.02)
            ticks += 1

    hb_task = asyncio.create_task(heartbeat())
    res = await server_metrics.evidence_for(execution, 'default', force_refresh=True)
    await hb_task
    assert res["status"] in ("no_data", "ok")
    assert ticks == 5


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
