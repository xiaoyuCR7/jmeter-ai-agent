"""Regression tests for JMX generator normalization, parser finite double handling, and regression threshold validation."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from app.models.schemas import APIEndpoint
from app.services.jmeter.jmx_generator import normalize_scenario
from app.services.jmeter.jmx_parser import _parse_property
from app.services.jmeter.regression_engine import RegressionEngine


def test_normalize_scenario_preserves_distinct_labels_on_duplicate_endpoint_names():
    endpoints = [
        APIEndpoint(name="Query", method="GET", path="/orders"),
        APIEndpoint(name="Query", method="GET", path="/orders"),
        APIEndpoint(name="Submit", method="POST", path="/orders", depends_on=["Query"]),
    ]
    normalized = normalize_scenario(endpoints)
    assert [ep.name for ep in normalized] == ["GET /orders", "GET /orders #2", "POST /orders"]
    assert normalized[2].depends_on == ["GET /orders"]


def test_parse_property_double_prop_rejects_non_finite_floats():
    for raw in ("NaN", "Infinity", "-Infinity", "1e500"):
        elem = ET.fromstring(f"<doubleProp><name>throughput</name><value>{raw}</value></doubleProp>")
        name, val = _parse_property(elem)
        assert name == "throughput"
        assert val == raw
        assert isinstance(val, str)

    finite_elem = ET.fromstring("<doubleProp><name>throughput</name><value>12.5</value></doubleProp>")
    assert _parse_property(finite_elem) == ("throughput", 12.5)


@pytest.mark.parametrize("bad_threshold", [True, False, float("nan"), float("inf"), float("-inf"), -1.0, "bad"])
def test_regression_engine_rejects_invalid_threshold(bad_threshold):
    with pytest.raises(ValueError):
        RegressionEngine(regression_threshold_pct=bad_threshold)


def test_regression_engine_accepts_zero_and_positive_thresholds():
    assert RegressionEngine(0).regression_threshold_pct == 0.0
    assert RegressionEngine(15.5).regression_threshold_pct == 15.5
