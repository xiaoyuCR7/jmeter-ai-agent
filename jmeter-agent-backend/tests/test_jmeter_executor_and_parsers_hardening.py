"""Regression tests for JMeter executor, MCP template, load_variants, and stream_metrics_parser hardening."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from app.services.jmeter import load_variants
from app.services.jmeter.executor import JMeterExecutor
from app.services.jmeter.mcp_template import generate_mcp_jmx
from app.services.jmeter.report_parser import ReportParser
from app.services.jmeter.stream_metrics_parser import parse_stream_metrics


def test_generate_mcp_jmx_preserves_query_string():
    jmx = generate_mcp_jmx(
        "https://mcp.example.com/mcp?tenant=abc&mode=fast",
        [{"name": "ping", "arguments": {}}],
        pinned_ips=["93.184.216.34"],
    )
    root = ET.fromstring(jmx)
    sampler_paths = [
        prop.text
        for sampler in root.iter("HTTPSamplerProxy")
        for prop in sampler.iter("stringProp")
        if prop.get("name") == "HTTPSampler.path"
    ]
    assert sampler_paths
    assert all(p == "/mcp?tenant=abc&mode=fast" for p in sampler_paths)


@pytest.mark.asyncio
async def test_executor_rechecks_running_processes_under_lock(monkeypatch, tmp_path):
    jmx_file = tmp_path / "plan.jmx"
    jmx_file.write_text("<jmeterTestPlan/>", encoding="utf-8")

    from app.core import config as cfg

    monkeypatch.setattr(cfg.settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))

    monkeypatch.setattr(JMeterExecutor, "_find_jmeter_executable", lambda self: "jmeter")
    ex = JMeterExecutor()
    existing_entry = {"pid": 99999, "cancel_requested": False}

    def fake_build_command(jmx_path, rdir, trial):
        with ex._registry_lock:
            ex._running_processes["exec-race"] = existing_entry
        return (["jmeter"], f"{rdir}/result.jtl", f"{rdir}/jmeter.log", None)

    monkeypatch.setattr(ex, "_build_command", fake_build_command)

    with pytest.raises(ValueError, match="already running"):
        await ex.execute(str(jmx_file), "exec-race")

    assert ex._running_processes["exec-race"] is existing_entry


def test_load_variants_rejects_non_ascii_digits():
    jmx = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Test"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">\xc2\xb2</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">\xc2\xb2</stringProp>
        <stringProp name="ThreadGroup.delay">0</stringProp>
      </ThreadGroup>
    </hashTree>
  </hashTree>
</jmeterTestPlan>"""
    assert load_variants.planned_seconds(jmx) is None
    with pytest.raises(ValueError):
        load_variants.scale_threads(jmx, 10)


def test_stream_metrics_parser_tolerates_corrupt_utf8_output_tokens(tmp_path):
    sidecar = tmp_path / "stream_metrics.jsonl"
    rec1 = json.dumps({
        "label": "gpt-test",
        "kind": "llm_sse",
        "ttft_ms": 120.0,
        "total_ms": 500.0,
        "output_tokens": "12\ufffd",
        "stream_completed": True,
    })
    rec2 = json.dumps({
        "label": "gpt-test",
        "kind": "llm_sse",
        "ttft_ms": 100.0,
        "total_ms": 400.0,
        "output_tokens": 20,
        "stream_completed": True,
    })
    sidecar.write_text(f"{rec1}\n{rec2}\n", encoding="utf-8")

    summary = parse_stream_metrics(ReportParser(), str(sidecar))
    assert summary is not None
    assert summary.total_streams == 2
    assert summary.total_output_tokens == 20


def test_planned_seconds_preserves_unicode_decimal_duration():
    jmx = """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Test"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">10</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">٧٢٠٠</stringProp>
        <stringProp name="ThreadGroup.delay">0</stringProp>
      </ThreadGroup>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""".encode("utf-8")
    assert load_variants.planned_seconds(jmx) == 7200
