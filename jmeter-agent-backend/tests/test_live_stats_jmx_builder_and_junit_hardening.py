import json
import xml.etree.ElementTree as ET
import pytest

from app.models.schemas import DetailedTestSummary
from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.jmeter.jmx_builder import build_jmx
from app.services.jmeter.junit import _failed, junit_xml
from app.services.jmeter.live_stats import BUCKET_MS, KEEP_BUCKETS, LiveStats


def test_live_stats_add_tidies_without_snapshot_polling():
    stats = LiveStats()
    for i in range(KEEP_BUCKETS + 50):
        stats.add(stamp=i * BUCKET_MS, elapsed=10, success=True, label="GET /api", threads=5)
    assert len(stats.buckets) <= KEEP_BUCKETS
    oldest_bucket = next(iter(stats.buckets.values()))
    assert oldest_bucket.times is None


def test_jmx_builder_blocks_non_prop_tag_smuggling_in_source_props():
    malicious_tree = {
        "type": "TestPlan",
        "name": "Plan",
        "enabled": True,
        "properties": {
            "__source": {
                "snapshot": {},
                "props": [
                    ("", '<JSR223Sampler testname="evil"><stringProp name="script">rm -rf /</stringProp></JSR223Sampler>'),
                ],
            }
        },
        "children": [],
    }
    with pytest.raises(ValueError, match="Invalid JMX tree"):
        build_jmx(malicious_tree)


def test_junit_handles_non_finite_and_negative_values():
    assert _failed(100, float("nan")) == 0
    assert _failed(100, float("inf")) == 0
    assert _failed(100, -10.0) == 0
    assert _failed(100, 250.0) == 100

    summary = DetailedTestSummary(
        total_requests=10,
        error_rate=float("nan"),
        avg_response_time=float("nan"),
        min_response_time=1.0,
        max_response_time=10.0,
        throughput=-5.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        percentiles={"p95": float("inf"), "p99": 20.0},
        per_label={
            "GET /items": {
                "count": 10,
                "avg_response_time": float("nan"),
                "error_rate": float("nan"),
            }
        },
    )
    xml_bytes = junit_xml(summary)
    root = ET.fromstring(xml_bytes)
    assert root.attrib["time"] == "0.000"
    props = {p.attrib["name"]: p.attrib["value"] for p in root.findall("./properties/property")}
    assert "error_rate_percent" not in props
    assert "p95_response_time_ms" not in props
    assert props["p99_response_time_ms"] == "20"


@pytest.mark.asyncio
async def test_async_stream_engine_rejects_non_finite_first_token_timeout_and_bool_max_connections(
    tmp_path, monkeypatch
):
    engine = AsyncStreamEngine()
    monkeypatch.setattr(
        "app.services.engines.async_stream_engine.resolve_and_validate_stream_target_url",
        lambda url, **_kw: (url, ("127.0.0.1",)),
    )
    plan1 = tmp_path / "ft_nan.json"
    plan1.write_text(
        json.dumps(
            {
                "target_url": "https://example.com/v1/chat/completions",
                "concurrency": 1,
                "duration_seconds": 1,
                "first_token_timeout_seconds": float("nan"),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="first_token_timeout_seconds"):
        await engine.execute(str(plan1), execution_id="exec-ft-nan")

    plan2 = tmp_path / "mc_bool.json"
    plan2.write_text(
        json.dumps(
            {
                "target_url": "https://example.com/v1/chat/completions",
                "concurrency": 1,
                "duration_seconds": 1,
                "max_connections": True,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="max_connections"):
        await engine.execute(str(plan2), execution_id="exec-mc-bool")


def test_live_stats_scrolled_off_late_row_still_updates_totals():
    from app.services.jmeter.live_stats import BUCKET_MS, KEEP_BUCKETS, LiveStats

    stats = LiveStats()
    base = 1_000_000
    for i in range(KEEP_BUCKETS + 5):
        stats.add(base + i * BUCKET_MS, 10, True, label="ok")
    before_requests = stats.requests
    before_errors = stats.errors
    before_buckets = len(stats.buckets)
    # Row older than oldest retained bucket must still update totals/labels without re-inserting bucket.
    stats.add(base - BUCKET_MS * 10, 250, False, label="late")
    assert stats.requests == before_requests + 1
    assert stats.errors == before_errors + 1
    assert stats.labels["late"] == [1, 1, 250]
    assert len(stats.buckets) == before_buckets


def test_jmx_builder_allows_map_prop_tag():
    tree = {
        "type": "TestPlan",
        "name": "Plan",
        "enabled": True,
        "properties": {
            "__source": {
                "snapshot": {},
                "props": [
                    ("", '<mapProp name="custom.map"/>'),
                ],
            }
        },
        "children": [],
    }
    xml = build_jmx(tree)
    assert '<mapProp name="custom.map"' in xml


def test_jmx_builder_preserves_float_property_on_weighted_plan_round_trip():
    from app.models.schemas import APIEndpoint, TestConfig
    from app.services.jmeter.jmx_generator import JMXGenerator
    from app.services.jmeter.jmx_parser import parse_jmx

    endpoints = [
        APIEndpoint(name="Light", method="GET", path="/light", weight=30),
        APIEndpoint(name="Heavy", method="GET", path="/heavy", weight=70),
    ]
    raw_jmx = JMXGenerator().generate_basic_jmx(
        endpoints,
        TestConfig(test_type="baseline", concurrent_users=2, duration_seconds=10),
        "https://example.com",
    )
    assert "<FloatProperty>" in raw_jmx
    tree = parse_jmx(raw_jmx)
    rebuilt = build_jmx(tree)
    assert "<FloatProperty>" in rebuilt


def test_live_stats_late_duration_updates_settled_bucket_p95():
    stats = LiveStats()
    for _ in range(5):
        stats.add(stamp=0, elapsed=100, success=True, label="GET /slow")
    # Advance > SETTLE_MS so bucket 0 is settled.
    stats.add(stamp=40_000, elapsed=50, success=True, label="GET /slow")
    assert stats.buckets[0].times is None
    # Late completion belonging to bucket 0 must still contribute to its p95.
    stats.add(stamp=2_000, elapsed=60_000, success=True, label="GET /slow")
    snap = stats.snapshot()
    bucket0 = snap["series"][0]
    assert bucket0["requests"] == 6
    assert bucket0["p95"] == 60_000.0
    assert stats.buckets[0].times is None
