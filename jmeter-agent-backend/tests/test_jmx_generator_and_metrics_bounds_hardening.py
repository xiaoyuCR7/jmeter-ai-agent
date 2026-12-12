"""Regression tests for JMX extractor match_number=0, Prometheus bounds, and baseline_compare."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import ValidationError

from app.models.schemas import DetailedTestSummary, ExtractionRule, ExtractionType
from app.services import baseline_compare, server_metrics
from app.services.jmeter.jmx_generator import JMXGenerator


def test_jmx_generator_preserves_match_number_zero_for_all_extractors():
    gen = JMXGenerator()
    cases = [
        (ExtractionType.JSON_PATH, gen._create_json_extractor, "JSONPostProcessor.match_numbers"),
        (ExtractionType.REGEX, gen._create_regex_extractor, "RegexExtractor.match_number"),
        (ExtractionType.BOUNDARY, gen._create_boundary_extractor, "BoundaryExtractor.match_number"),
        (ExtractionType.X_PATH, gen._create_xpath_extractor, "XPathExtractor2.matchNumber"),
    ]
    for extract_type, builder, prop_name in cases:
        parent = ET.Element("hashTree")
        rule = ExtractionRule(
            ref_name="item_id",
            extract_type=extract_type,
            expression="$.items[*].id" if extract_type != ExtractionType.BOUNDARY else "a|b",
            match_number=0,
        )
        builder(parent, rule)
        prop = parent.find(f".//stringProp[@name='{prop_name}']")
        assert prop is not None
        assert prop.text == "0", f"{extract_type} should preserve match_number=0"

        parent_none = ET.Element("hashTree")
        rule_none = ExtractionRule(
            ref_name="item_id",
            extract_type=extract_type,
            expression="$.items[*].id" if extract_type != ExtractionType.BOUNDARY else "a|b",
            match_number=None,
        )
        builder(parent_none, rule_none)
        prop_none = parent_none.find(f".//stringProp[@name='{prop_name}']")
        assert prop_none is not None
        assert prop_none.text == "1", f"{extract_type} should default None to 1"


def test_metric_query_rejects_nonfinite_saturation():
    with pytest.raises(ValidationError):
        server_metrics.MetricQuery(name="cpu", promql="up", saturation=float("nan"))
    with pytest.raises(ValidationError):
        server_metrics.MetricQuery(name="cpu", promql="up", saturation=float("inf"))


@pytest.mark.asyncio
async def test_server_metrics_rejects_oversized_probe_and_query_responses(monkeypatch):
    monkeypatch.setattr(server_metrics, "_validate_prometheus_url", lambda _url: None)
    monkeypatch.setattr(server_metrics, "MAX_PROBE_RESPONSE_BYTES", 64)
    monkeypatch.setattr(server_metrics, "MAX_QUERY_RESPONSE_BYTES", 64)

    oversized_body = b'{"status":"success","data":{"version":"' + b"x" * 128 + b'"}}'
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=oversized_body))

    probe_res = await server_metrics.probe("http://prom.local:9090", transport=transport)
    assert probe_res["reachable"] is False
    assert "exceeds" in (probe_res["error"] or "")

    cfg = server_metrics.MonitoringConfig.model_construct(
        prometheus_url="http://prom.local:9090",
        queries=[server_metrics.MetricQuery(name="cpu", promql="up")],
        step_seconds=15,
    )
    now = datetime.now(timezone.utc)
    collected = await server_metrics.collect(cfg, now, now, transport=transport)
    assert collected["metrics"][0]["series"] == []
    assert "exceeds" in (collected["metrics"][0]["error"] or "")


def test_server_metrics_cache_locks_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(server_metrics, "MAX_CACHE_LOCKS", 4)
    server_metrics._CACHE_LOCKS.clear()
    for i in range(10):
        server_metrics._cache_lock_for(str(tmp_path / f"run_{i}" / "server_metrics.json"))
    assert len(server_metrics._CACHE_LOCKS) <= 4


def test_server_metrics_analyze_ignores_nonfinite_or_bool_saturation():
    summary = DetailedTestSummary(
        total_requests=100,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        error_rate=0.0,
        throughput=10.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
    )
    raw = {
        "test_start": 1000.0,
        "test_end": 1060.0,
        "metrics": [
            {
                "name": "cpu",
                "unit": "%",
                "saturation": float("nan"),
                "series": [{"labels": "all", "points": [[1010.0, 50.0]]}],
            },
            {
                "name": "mem",
                "unit": "%",
                "saturation": True,
                "series": [{"labels": "all", "points": [[1010.0, 50.0]]}],
            },
        ],
    }
    res = server_metrics.analyze(raw, summary)
    assert res["metrics"][0]["saturation"] is None
    assert res["metrics"][0]["above_saturation_pct"] is None
    assert res["metrics"][1]["saturation"] is None
    assert res["metrics"][1]["above_saturation_pct"] is None


def test_baseline_compare_ignores_bool_and_nonfinite_transaction_metrics():
    def _make_summary(per_label):
        return DetailedTestSummary(
            total_requests=200,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            error_rate=0.0,
            throughput=10.0,
            received_bytes_per_sec=100.0,
            sent_bytes_per_sec=50.0,
            per_label=per_label,
        )

    base = _make_summary(
        {
            "GET /a": {"count": 50, "p95_response_time": True, "avg_response_time": float("nan"), "error_rate": 0.0},
            "GET /b": {"count": 50, "p95_response_time": 100.0, "avg_response_time": 50.0, "error_rate": 0.0},
        }
    )
    target = _make_summary(
        {
            "GET /a": {"count": 50, "p95_response_time": 10.0, "avg_response_time": 50.0, "error_rate": float("inf")},
            "GET /b": {"count": 50, "p95_response_time": 200.0, "avg_response_time": 50.0, "error_rate": 0.0},
        }
    )
    rows = baseline_compare.compare_transactions(base, target)
    assert len(rows) == 1
    assert rows[0]["label"] == "GET /b"
    assert rows[0]["metric"] == "p95_response_time"


def test_compare_transactions_handles_oversized_int():
    from types import SimpleNamespace
    from app.services.baseline_compare import compare_transactions

    base = SimpleNamespace(per_label={"/big": {"count": 100, "p95_response_time": 10**400}})
    target = SimpleNamespace(per_label={"/big": {"count": 100, "p95_response_time": 2 * 10**400}})
    rows = compare_transactions(base, target)
    assert len(rows) == 1
    assert rows[0]["delta_pct"] == 100.0


def test_metric_query_rejects_boolean_saturation():
    from pydantic import ValidationError
    from app.services.server_metrics import MetricQuery

    with pytest.raises(ValidationError):
        MetricQuery(name='cpu', promql='up', saturation=True)
    with pytest.raises(ValidationError):
        MetricQuery(name='cpu', promql='up', saturation=False)
    assert MetricQuery(name='cpu', promql='up', saturation=80.5).saturation == 80.5
    assert MetricQuery(name='cpu', promql='up', saturation=None).saturation is None


def test_jmx_lint_recognizes_xpath_extractor2_and_legacy_refname():
    from app.services.jmeter import jmx_lint

    for prop_name in ('XPathExtractor2.refname', 'XPath2Extractor.refname'):
        jmx = f'''<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan testname="Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">1</stringProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Step1" enabled="true">
          <stringProp name="HTTPSampler.path">/step1</stringProp>
        </HTTPSamplerProxy>
        <hashTree>
          <XPath2Extractor testname="Extract" enabled="true">
            <stringProp name="{prop_name}">item_id</stringProp>
          </XPath2Extractor>
          <hashTree/>
        </hashTree>
        <HTTPSamplerProxy testname="Step2" enabled="true">
          <stringProp name="HTTPSampler.path">/items/${{item_id}}</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>'''
        issues = jmx_lint.lint(jmx)
        undef = [i for i in issues if i.get('code') == 'undefined_variable']
        assert undef == [], f"Unexpected undefined_variable for {prop_name}: {undef}"
