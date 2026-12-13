"""Regression tests for post_run, baseline_compare, analysis_grounding, workflow_agent, and openapi_importer hardening."""
import asyncio
import json
import math
from datetime import datetime, timezone

import pytest

from app.models.schemas import DetailedTestSummary
from app.services.analysis_grounding import planned_requests
from app.services.baseline_compare import _as_naive_utc, compare_transactions
from app.services.openapi_importer import endpoints_from_document
from app.services.post_run import _read_jmx_bytes_bounded


def test_read_jmx_bytes_bounded_caps_oversized_file(tmp_path):
    small = tmp_path / "small.jmx"
    small.write_bytes(b"<jmeterTestPlan/>")
    assert _read_jmx_bytes_bounded(str(small), max_bytes=64) == b"<jmeterTestPlan/>"

    large = tmp_path / "large.jmx"
    large.write_bytes(b"x" * 100)
    assert _read_jmx_bytes_bounded(str(large), max_bytes=64) == b""


def test_as_naive_utc_does_not_shift_naive_utc_timestamps():
    naive_utc = datetime(2026, 6, 1, 12, 0, 0)
    aware_utc = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    aware_local = datetime(2026, 6, 1, 18, 0, 0, tzinfo=datetime.now().astimezone().tzinfo)
    assert _as_naive_utc(naive_utc) == naive_utc
    assert _as_naive_utc(aware_utc) == datetime(2026, 6, 1, 10, 0, 0)
    assert _as_naive_utc(naive_utc) > _as_naive_utc(aware_utc)
    assert _as_naive_utc(aware_local).tzinfo is None


def test_compare_transactions_skips_overflow_inf():
    common = dict(
        total_requests=100,
        avg_response_time=10.0,
        min_response_time=1.0,
        max_response_time=50.0,
        error_rate=0.0,
        throughput=10.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
    )
    base = DetailedTestSummary(
        **common,
        per_label={
            "GET /api": {
                "samples": 50,
                "avg_response_time": 1e-308,
                "p95_response_time": 10.0,
                "p99_response_time": 20.0,
                "error_rate": 0.0,
            }
        },
    )
    target = DetailedTestSummary(
        **common,
        per_label={
            "GET /api": {
                "samples": 50,
                "avg_response_time": 1e10,
                "p95_response_time": 10.0,
                "p99_response_time": 20.0,
                "error_rate": 0.0,
            }
        },
    )
    rows = compare_transactions(base, target)
    json.dumps(rows, allow_nan=False)
    for row in rows:
        if row["delta_pct"] is not None:
            assert math.isfinite(row["delta_pct"])


def test_planned_requests_skips_disabled_parent_and_matches_legacy_sampler():
    jmx = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan testname="Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="Disabled TG" enabled="FALSE">
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Ghost Request" enabled="true">
          <stringProp name="HTTPSampler.path">/ghost?a=1</stringProp>
          <stringProp name="HTTPSampler.method">POST</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
      <ThreadGroup testname="Active TG" enabled="true"/>
      <hashTree>
        <HTTPSamplerProxy testname="Active Proxy" enabled="true">
          <stringProp name="HTTPSampler.path">/active?foo=bar</stringProp>
          <stringProp name="HTTPSampler.method">get</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
        <HTTPSampler testname="Legacy Sampler" enabled="true">
          <stringProp name="HTTPSampler.path">/legacy</stringProp>
          <stringProp name="HTTPSampler.method">PUT</stringProp>
        </HTTPSampler>
        <hashTree/>
        <HTTPSamplerProxy testname="Disabled Case" enabled="False">
          <stringProp name="HTTPSampler.path">/disabled</stringProp>
          <stringProp name="HTTPSampler.method">DELETE</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>"""
    items = planned_requests(jmx)
    assert items == [
        {"label": "Active Proxy", "method": "GET", "path": "/active"},
        {"label": "Legacy Sampler", "method": "PUT", "path": "/legacy"},
    ]


def test_openapi_endpoints_from_document_ignores_unicode_superscript_status_code():
    spec = json.dumps({
        "openapi": "3.0.3",
        "info": {"title": "Unicode Status", "version": "1.0"},
        "paths": {
            "/items": {
                "get": {
                    "responses": {
                        "²": {"description": "weird unicode superscript digit"},
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "integer"}}}
                                }
                            },
                        },
                    }
                }
            }
        },
    })
    parsed = endpoints_from_document(spec)
    assert parsed is not None
    assert len(parsed["endpoints"]) == 1
    assert parsed["endpoints"][0]["path"] == "/items"


@pytest.mark.asyncio
async def test_workflow_agent_offloads_endpoints_from_document(monkeypatch):
    from app.services.ai.agents.workflow_agent import DocumentTooLarge, WorkflowAgent

    called_in_thread = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        called_in_thread.append(getattr(func, "__name__", ""))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("app.services.ai.agents.workflow_agent.asyncio.to_thread", spy_to_thread)

    agent = WorkflowAgent.__new__(WorkflowAgent)
    agent.en = True

    def fail_size(_task):
        raise DocumentTooLarge(tokens=999999, limit=1000)

    monkeypatch.setattr(agent, "check_document_size", fail_size)
    res = await agent._run("not an openapi doc", "test goal", lambda _p: None)
    assert res["error_code"] == "document_too_large"
    assert "endpoints_from_document" in called_in_thread
