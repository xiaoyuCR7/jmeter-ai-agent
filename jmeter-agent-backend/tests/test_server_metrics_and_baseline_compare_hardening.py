"""Regression tests for server_metrics non-finite/malformed point guards and baseline_compare count coercion."""

from __future__ import annotations

import asyncio

import httpx

from app.models.schemas import DetailedTestSummary
from app.services import baseline_compare, server_metrics


def _summary(per_label: dict) -> DetailedTestSummary:
    return DetailedTestSummary(
        total_requests=100,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        error_rate=0.0,
        throughput=10.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
        per_label=per_label,
    )


def test_query_range_skips_malformed_and_non_finite_timestamps():
    payload = {
        "status": "success",
        "data": {
            "result": [
                {
                    "metric": {"instance": "app-1"},
                    "values": [
                        ["not-a-number", "12.5"],
                        [float("inf"), "12.5"],
                        [True, "12.5"],
                        [1000.0, "NaN"],
                        [1000.0, "42.5"],
                    ],
                }
            ]
        },
    }

    async def _run():
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            return await server_metrics._query_range(client, "http://prom.local", "up", 900.0, 1100.0, 15)

    series = asyncio.run(_run())
    assert len(series) == 1
    assert series[0]["points"] == [[1000.0, 42.5]]


def test_analyze_skips_non_finite_points_in_stored_payload():
    raw = {
        "test_start": 1000.0,
        "test_end": 1060.0,
        "metrics": [
            {
                "name": "CPU",
                "unit": "%",
                "series": [
                    {
                        "labels": "app-1",
                        "points": [
                            [1010.0, float("nan")],
                            [float("inf"), 50.0],
                            ["bad", 50.0],
                            [1020.0, 40.0],
                            [1040.0, 60.0],
                        ],
                    }
                ],
            }
        ],
    }
    summary = _summary({})
    result = server_metrics.analyze(raw, summary)
    assert result["status"] == "ok"
    assert len(result["metrics"]) == 1
    assert result["metrics"][0]["avg"] == 50.0
    assert result["metrics"][0]["max"] == 60.0


def test_compare_transactions_handles_none_and_bool_counts():
    base = _summary({
        "GET /none": {"count": None, "p95_response_time": 100.0, "avg_response_time": 50.0, "error_rate": 0.0},
        "GET /bool": {"count": True, "p95_response_time": 100.0, "avg_response_time": 50.0, "error_rate": 0.0},
        "GET /ok": {"count": 50, "p95_response_time": 100.0, "avg_response_time": 50.0, "error_rate": 0.0},
    })
    target = _summary({
        "GET /none": {"count": 50, "p95_response_time": 300.0, "avg_response_time": 150.0, "error_rate": 5.0},
        "GET /bool": {"count": 50, "p95_response_time": 300.0, "avg_response_time": 150.0, "error_rate": 5.0},
        "GET /ok": {"count": 50, "p95_response_time": 200.0, "avg_response_time": 100.0, "error_rate": 0.0},
    })
    rows = baseline_compare.compare_transactions(base, target)
    labels = {r["label"] for r in rows}
    assert labels == {"GET /ok"}


def test_analyze_skips_oversized_int_timestamp_without_dropping_other_series():
    raw = {
        "test_start": 1000.0,
        "test_end": 1060.0,
        "metrics": [
            {
                "name": "CPU",
                "unit": "%",
                "series": [
                    {
                        "labels": "bad-series",
                        "points": [
                            [10**400, 99.0],
                        ],
                    },
                    {
                        "labels": "good-series",
                        "points": [
                            [1020.0, 35.0],
                            [1040.0, 45.0],
                        ],
                    },
                ],
            }
        ],
    }
    summary = _summary({})
    result = server_metrics.analyze(raw, summary)
    assert result["status"] == "ok"
    assert len(result["metrics"]) == 1
    assert result["metrics"][0]["series"] == "good-series"
    assert result["metrics"][0]["avg"] == 40.0
