"""Regression tests for baseline_compare async/timezone, server_metrics JSON/NaN, and run_diagnostics guards."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.models.schemas import DetailedTestSummary, TimelineSegment
from app.services import baseline_compare, run_diagnostics, server_metrics


def _make_summary(**overrides) -> DetailedTestSummary:
    base = dict(
        total_requests=100,
        success_requests=100,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        p95_response_time=120.0,
        p99_response_time=180.0,
        throughput=50.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        duration_seconds=2.0,
    )
    base.update(overrides)
    return DetailedTestSummary(**base)


def test_as_naive_utc_matches_local_naive_and_aware_equivalents():
    local_naive = datetime(2026, 6, 1, 12, 0, 0)
    aware_same_instant = local_naive.astimezone(timezone.utc)
    assert baseline_compare._as_naive_utc(local_naive) == baseline_compare._as_naive_utc(aware_same_instant)


@pytest.mark.asyncio
async def test_create_baseline_uses_get_execution_full(monkeypatch):
    full_summary = _make_summary(
        per_label={"GET /items": {"count": 100, "p95_response_time": 120.0, "error_rate": 0.0}},
    )
    full_exec = SimpleNamespace(id="exec-1", project_id="proj-1", summary=full_summary)
    from app.services import db_store, storage

    monkeypatch.setattr(storage.store, "get_execution_full", AsyncMock(return_value=full_exec))
    captured = {}

    async def fake_create_baseline(payload):
        captured.update(payload)
        return {"id": "base-1", **payload}

    monkeypatch.setattr(db_store.db_store, "create_baseline", fake_create_baseline)
    await baseline_compare.create_baseline(project_id="proj-1", name="v1", execution_id="exec-1")
    assert "GET /items" in (captured["metrics_snapshot"].get("per_label") or {})


@pytest.mark.asyncio
async def test_server_metrics_probe_and_query_range_handle_null_and_non_dict_json(monkeypatch):
    monkeypatch.setattr(server_metrics, "_validate_prometheus_url", lambda url: None)

    def make_transport(body_text: str):
        async def handler(request):
            return httpx.Response(200, text=body_text)

        return httpx.MockTransport(handler)

    res_list = await server_metrics.probe("http://prom.local:9090", transport=make_transport("[]"))
    assert res_list["reachable"] is False

    res_null_data = await server_metrics.probe(
        "http://prom.local:9090",
        transport=make_transport('{"status":"success","data":null}'),
    )
    assert res_null_data["reachable"] is True
    assert res_null_data["version"] is None

    async with httpx.AsyncClient(
        transport=make_transport('{"status":"success","data":{"result":null}}')
    ) as client:
        with pytest.raises(ValueError, match="malformed"):
            await server_metrics._query_range(client, "http://prom.local:9090", "up", 0, 10, 5)


def test_server_metrics_analyze_and_pearson_handle_non_finite_values():
    summary = _make_summary(
        duration_seconds=120.0,
        timeline_segments=[
            TimelineSegment(
                time_range="0-30s", request_count=25, avg_response_time=float("nan"),
                max_response_time=50.0, throughput=1.0, error_rate=0.0,
            ),
            TimelineSegment(
                time_range="30-60s", request_count=25, avg_response_time=20.0,
                max_response_time=50.0, throughput=1.0, error_rate=0.0,
            ),
            TimelineSegment(
                time_range="60-90s", request_count=25, avg_response_time=30.0,
                max_response_time=50.0, throughput=1.0, error_rate=0.0,
            ),
            TimelineSegment(
                time_range="90-120s", request_count=25, avg_response_time=40.0,
                max_response_time=50.0, throughput=1.0, error_rate=0.0,
            ),
        ],
    )
    assert server_metrics.analyze({"test_start": float("nan"), "test_end": 100}, summary)["status"] == "no_data"
    assert server_metrics.analyze({"test_start": True, "test_end": 100}, summary)["status"] == "no_data"
    assert server_metrics.analyze({"test_start": 200, "test_end": 100}, summary)["status"] == "no_data"
    assert server_metrics._pearson([1.0, 2.0, 3.0, float("nan")], [1.0, 2.0, 3.0, 4.0]) is None
    assert server_metrics._pearson([1e200, 2e200, 3e200, 4e200], [1.0, 2.0, 3.0, 4.0]) is None


def test_run_diagnostics_build_ignores_malformed_per_label_and_nan():
    summary = DetailedTestSummary.model_construct(
        total_requests=100,
        success_requests=95,
        failed_requests=5,
        error_rate=0.05,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        p95_response_time=120.0,
        p99_response_time=180.0,
        throughput=50.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        duration_seconds=2.0,
        success=True,
        percentiles={"p95": 120.0},
        diagnostics={},
        timeline_segments=[],
        per_label={
            "bad_entry": "not-a-dict",
            "nan_label": {"count": "bad", "error_rate": float("nan"), "p95_response_time": float("nan")},
            "worst_label": {"count": 50, "error_rate": 0.2, "p95_response_time": 300.0},
        },
    )
    diag = run_diagnostics.build(summary)
    assert [r["label"] for r in diag["labels"]] == ["worst_label", "nan_label"]
