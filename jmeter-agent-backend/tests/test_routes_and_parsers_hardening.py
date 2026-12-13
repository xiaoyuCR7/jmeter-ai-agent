"""Regression tests for data_routes, project_routes, jmx_parser, jmx_builder, live_stats, and stream_metrics_parser."""
import json
import math

import pytest
from fastapi import HTTPException

from app.api.data_routes import _read_csv_preview
from app.api.project_routes import _persist_project_or_404
from app.services.jmeter.jmx_builder import build_jmx
from app.services.jmeter.jmx_parser import parse_jmx
from app.services.jmeter.live_stats import LiveStats
from app.services.jmeter.report_parser import ReportParser
from app.services.jmeter.stream_metrics_parser import parse_stream_metrics


def test_read_csv_preview_bounds_single_huge_line(tmp_path):
    csv_file = tmp_path / "huge_line.csv"
    csv_file.write_bytes(b"a,b,c\n" + b"x" * 10000)
    header, lines = _read_csv_preview(str(csv_file), rows=5, max_bytes=128)
    assert header == "a,b,c"
    assert len(lines) == 1
    assert len(lines[0]) < 128


@pytest.mark.asyncio
async def test_persist_project_or_404_converts_lookup_error(monkeypatch):
    async def fail_persist(_project):
        raise LookupError("Project not registered: gone")

    monkeypatch.setattr("app.api.project_routes._persist_project", fail_persist)
    with pytest.raises(HTTPException) as exc_info:
        await _persist_project_or_404(object())
    assert exc_info.value.status_code == 404


def test_parse_jmx_handles_utf16_bom_file(tmp_path):
    jmx_xml = """<?xml version="1.0" encoding="UTF-16"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="UTF16 Plan" enabled="true"/>
    <hashTree/>
  </hashTree>
</jmeterTestPlan>"""
    jmx_file = tmp_path / "utf16.jmx"
    jmx_file.write_bytes(jmx_xml.encode("utf-16"))
    tree = parse_jmx(str(jmx_file), allow_file_path=True)
    assert tree["testname"] == "UTF16 Plan"


def test_live_stats_add_row_ignores_non_finite_overflow():
    stats = LiveStats()
    stats.add_row({"timeStamp": float("inf"), "elapsed": 10, "success": "true", "label": "A", "allThreads": 1})
    assert stats.requests == 0

    stats.add_row({"timeStamp": 1700000000000, "elapsed": 15, "success": "true", "label": "A", "allThreads": float("inf")})
    assert stats.requests == 1


def test_build_jmx_raises_value_error_for_non_dict_tree_or_properties():
    with pytest.raises(ValueError, match="Invalid JMX tree"):
        build_jmx(["not", "a", "dict"])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Invalid JMX tree"):
        build_jmx({"properties": ["not-a-dict"]})


def test_parse_stream_metrics_guards_float_sum_overflow(tmp_path):
    jsonl = tmp_path / "stream.jsonl"
    rec = {
        "label": "chat",
        "protocol": "openai_sse",
        "ttft_ms": 1e308,
        "tpot_ms": 1e308,
        "output_tokens": 10,
        "elapsed_ms": 1000,
        "per_stream_tps": 1e308,
        "success": True,
    }
    jsonl.write_text(json.dumps(rec) + "\n" + json.dumps(rec) + "\n", encoding="utf-8")
    summary = parse_stream_metrics(ReportParser(), str(jsonl))
    assert summary is not None
    payload = summary.model_dump()
    # Must be strictly JSON-serializable without inf/nan
    json.dumps(payload, allow_nan=False)
    assert payload["ttft_avg_ms"] is None
    assert payload["tpot_avg_ms"] is None
    assert math.isfinite(payload["per_stream_tokens_per_sec_avg"])
