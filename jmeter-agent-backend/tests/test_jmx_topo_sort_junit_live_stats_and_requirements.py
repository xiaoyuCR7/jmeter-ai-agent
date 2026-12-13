"""Regression tests for jmx_generator topo sort/mutation, junit, live_stats, and requirements load gaps."""
from __future__ import annotations

import xml.etree.ElementTree as ET

from app.models.schemas import (
    APIEndpoint,
    DetailedTestSummary,
    ExtractionRule,
    ExtractionType,
    TestConfig,
)
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.jmeter.junit import junit_xml
from app.services.jmeter.live_stats import LiveStats
from app.services.requirements import LoadProfile, _load_gaps


def test_topological_sort_preserves_duplicate_endpoint_names_and_dependencies():
    gen = JMXGenerator()
    ep1 = APIEndpoint(name="Login", method="POST", path="/login-a", order_hint=1)
    ep2 = APIEndpoint(name="Login", method="POST", path="/login-b", order_hint=2)
    ep3 = APIEndpoint(name="Profile", method="GET", path="/profile", depends_on=["Login"], order_hint=0)

    ordered = gen._topological_sort([ep3, ep1, ep2])
    assert len(ordered) == 3
    assert [e.path for e in ordered[:2]] == ["/login-a", "/login-b"]
    assert ordered[2].path == "/profile"


def test_jmx_generator_does_not_mutate_caller_headers_or_extraction_rules():
    gen = JMXGenerator()
    caller_headers = {"X-Trace": "1"}
    ext = ExtractionRule(
        ref_name="session_id",
        extract_type=ExtractionType.HEADER,
        expression="",
        target_field="body",
        template="$0$",
        match_number=2,
    )
    ep = APIEndpoint(
        name="Init",
        method="GET",
        path="/init",
        headers=caller_headers,
        extractions=[ext],
    )
    gen.generate_basic_jmx([ep], TestConfig(test_type="baseline", threads=1, ramp_up=1, duration=10), "https://example.com", test_name="NoMutate")

    # _resolve_header_bindings must return a copy, not caller_headers directly
    resolved_hdrs = gen._resolve_header_bindings(ep)
    resolved_hdrs["X-Extra"] = "2"
    assert "X-Extra" not in caller_headers

    # _create_header_extractor must not mutate ext in place
    assert ext.target_field == "body"
    assert ext.expression == ""
    assert ext.template == "$0$"
    assert ext.match_number == 2


def test_junit_xml_handles_non_numeric_count_and_subnormal_throughput():
    summary = DetailedTestSummary(
        total_requests=100,
        failed_requests=5,
        error_rate=5.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=200.0,
        throughput=1e-320,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        per_label={
            "GET /bad": {
                "count": "not-a-number",
                "error_rate": 10.0,
                "avg_response_time": 45.0,
            }
        },
    )
    raw_xml = junit_xml(summary, name="Suite")
    root = ET.fromstring(raw_xml)
    assert root.get("time") == "0.000"
    assert root.get("failures") == "1"


def test_live_stats_add_row_ignores_non_scalar_all_threads():
    stats = LiveStats()
    stats.add_row(
        {
            "timeStamp": "1700000000000",
            "elapsed": "25",
            "success": "true",
            "label": "GET /items",
            "allThreads": {"bad": 1},
        }
    )
    assert stats.requests == 1
    assert stats.errors == 0


def test_requirements_load_gaps_ignores_non_numeric_load_and_bool_loop_limit():
    summary = DetailedTestSummary(
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=20.0,
        min_response_time=5.0,
        max_response_time=50.0,
        throughput=100.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        diagnostics={
            "load": {
                "peak_threads": "invalid",
                "duration_seconds": float("nan"),
            }
        },
    )
    profile = LoadProfile(concurrency=50, duration_seconds=60, iterations=10)
    gaps = _load_gaps(profile, summary, loop_limit=True)
    assert gaps == []
