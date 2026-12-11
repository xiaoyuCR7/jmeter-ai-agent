import asyncio
from unittest.mock import AsyncMock, MagicMock

from app.models.schemas import DetailedTestSummary
from app.services import server_metrics
from app.services.ai.agent.tools import memory as memory_tools


def test_server_metrics_analyze_handles_missing_keys_gracefully():
    summary = DetailedTestSummary(
        total_requests=10,
        error_count=0,
        error_rate=0.0,
        avg_response_time=100.0,
        min_response_time=50.0,
        max_response_time=200.0,
        throughput=10.0,
        percentiles={},
        per_label={},
        timeline_segments=[],
        error_details=[],
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
    )
    res_missing_window = server_metrics.analyze({"metrics": [{"name": "cpu"}]}, summary)
    assert res_missing_window["status"] == "no_data"
    assert res_missing_window["metrics"] == []

    res_partial = server_metrics.analyze(
        {
            "test_start": 1000.0,
            "test_end": 1060.0,
            "metrics": [
                {"series": [{"points": [(1010.0, 42.0)]}]},
                {"name": "empty_series", "series": [{}]},
            ],
        },
        summary,
    )
    assert res_partial["status"] == "ok"
    assert len(res_partial["metrics"]) == 2
    assert res_partial["metrics"][0]["name"] == "metric"
    assert res_partial["metrics"][0]["series"] == ""
    assert res_partial["metrics"][1]["no_data"] is True


def test_decide_hypothesis_handles_deleted_record_after_update(monkeypatch):
    fake_hyp = MagicMock()
    get_mock = AsyncMock(side_effect=[fake_hyp, None])
    update_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(memory_tools.hypothesis_ledger, "get", get_mock)
    monkeypatch.setattr(memory_tools.hypothesis_ledger, "update_status", update_mock)

    res = asyncio.run(memory_tools.decide_hypothesis("hyp-1", "confirmed", note="ok"))
    assert "error" in res
    assert "hyp-1" in res["error"]
