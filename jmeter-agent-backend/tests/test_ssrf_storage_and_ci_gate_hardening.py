"""Regression tests for PR #81: IPv6 scope SSRF, model_limits DNS pin, ExecutionCache race, requirements finite floats, and ci_gate."""

from __future__ import annotations

import http.client
import ipaddress
import math
import socket
import threading

import httpx
import pytest

from app.services import http_safety, requirements
from app.services.ai import model_limits
from app.services.storage import ExecutionCache
from scripts import ci_gate


def test_ip_is_blocked_strips_ipv6_scope_id():
    scoped = ipaddress.IPv6Address("fd00:ec2::254%eth0")
    assert http_safety._ip_is_blocked(scoped, allow_private=True) is True


@pytest.mark.asyncio
async def test_pinned_backend_rejects_bool_and_nonfinite_timeout():
    recorded_timeouts = []

    class DummyInner:
        async def connect_tcp(self, _ip, _port, timeout=None, local_address=None, **kwargs):
            recorded_timeouts.append(timeout)
            return "conn"

    backend = http_safety._PinnedNetworkBackend(DummyInner(), "example.com", ("93.184.216.34", "93.184.216.35"))
    res_bool = await backend.connect_tcp("example.com", 443, timeout=True)
    res_nan = await backend.connect_tcp("example.com", 443, timeout=math.nan)
    assert res_bool == "conn"
    assert res_nan == "conn"
    # With multi-IP and invalid total_budget (None), first attempt uses per_ip_connect_cap instead of bool(True)=1.0 or NaN.
    assert recorded_timeouts == [backend._per_ip_connect_cap, backend._per_ip_connect_cap]


@pytest.mark.asyncio
async def test_model_limits_blocks_dns_resolving_to_metadata_ip(monkeypatch):
    def fake_getaddrinfo(_host, _port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]

    monkeypatch.setattr(model_limits.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="Blocked model provider api_base IP"):
        await model_limits._ask_provider(
            {"adapter_type": "openai", "api_base": "http://metadata.internal/v1", "model": "gpt-test"}
        )


@pytest.mark.asyncio
async def test_model_limits_url_encodes_anthropic_model():
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(200, json={"max_input_tokens": 200000})

    transport = httpx.MockTransport(handler)
    size = await model_limits._ask_provider(
        {"adapter_type": "anthropic", "api_base": "https://api.anthropic.com", "model": "claude/../../admin?x=1"},
        transport=transport,
    )
    assert size == 200000
    assert seen_paths == ["/v1/models/claude%2F..%2F..%2Fadmin%3Fx%3D1"]


def test_execution_cache_getitem_does_not_overwrite_concurrent_hot_put():
    entered_loader = threading.Event()
    release_loader = threading.Event()

    def slow_loader(eid: str):
        entered_loader.set()
        release_loader.wait(timeout=2.0)
        return {"id": eid, "version": "stale-from-db"}

    cache = ExecutionCache(loader=slow_loader, hot_limit=10)
    cache.add_headline("e1", {"id": "e1", "version": "headline"})

    results = []
    t = threading.Thread(target=lambda: results.append(cache["e1"]))
    t.start()
    assert entered_loader.wait(timeout=2.0)

    # Concurrent fresher write arrives while loader is reading stale DB row.
    cache.put("e1", {"id": "e1", "version": "fresh-in-memory"}, persisted=False)
    release_loader.set()
    t.join(timeout=2.0)

    assert cache["e1"]["version"] == "fresh-in-memory"
    assert results == [{"id": "e1", "version": "fresh-in-memory"}]


def test_requirements_rejects_bool_nan_and_unicode_digits():
    assert requirements._label_value({"avg_response_time": True}, "avg_response_time") is None
    assert requirements._label_value({"avg_response_time": math.nan}, "avg_response_time") is None
    assert requirements._label_value({"avg_response_time": math.inf}, "avg_response_time") is None
    assert requirements._label_value({"avg_response_time": 123.5}, "avg_response_time") == 123.5

    # Unicode superscript '²' has str.isdigit() == True but int('²') raises ValueError if unguarded.
    jmx = b"""<jmeterTestPlan><hashTree>
      <ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">\xc2\xb2</stringProp></ThreadGroup>
      <ConstantThroughputTimer enabled="true">
        <stringProp name="calcMode">0</stringProp>
        <doubleProp><name>throughput</name><value>600</value></doubleProp>
      </ConstantThroughputTimer>
    </hashTree></jmeterTestPlan>"""
    assert requirements._throughput_cap_cached(jmx) == pytest.approx(10.0)


def test_ci_gate_rejects_invalid_timeout_poll_and_handles_http_exception(monkeypatch):
    assert ci_gate.main(["--plan", "p1", "--token", "t", "--timeout", "nan"]) == 2
    assert ci_gate.main(["--plan", "p1", "--token", "t", "--timeout", "0"]) == 2
    assert ci_gate.main(["--plan", "p1", "--token", "t", "--poll", "-1"]) == 2

    def boom_urlopen(*_a, **_kw):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(ci_gate.urllib.request, "urlopen", boom_urlopen)
    assert ci_gate.main(["--plan", "plan/1?x=2", "--token", "t"]) == 2


@pytest.mark.asyncio
async def test_model_limits_pinned_transport_preserves_trust_env_false_and_wire_host(monkeypatch, tmp_path):
    bad_cert = tmp_path / "bad_cert.pem"
    bad_cert.write_text("not a certificate", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_FILE", str(bad_cert))

    seen_hosts = []

    def fake_getaddrinfo(host, port, type=None):
        seen_hosts.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(model_limits.socket, "getaddrinfo", fake_getaddrinfo)
    transport = await model_limits._resolve_pinned_transport("https://api.example.com./v1", trust_env=False)
    try:
        assert seen_hosts == ["api.example.com."]
        assert transport._pool._network_backend._expected_host == "api.example.com."
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_model_limits_dns_resolution_respects_connect_timeout(monkeypatch):
    import asyncio
    import time

    def slow_getaddrinfo(_host, _port, type=None):
        time.sleep(0.3)
        return []

    monkeypatch.setattr(model_limits.socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(model_limits, "_TIMEOUT", model_limits.httpx.Timeout(1.0, connect=0.05))
    with pytest.raises(asyncio.TimeoutError):
        await model_limits._resolve_pinned_transport("https://api.example.com/v1", trust_env=False)
def test_each_scope_marks_missing_when_any_candidate_has_invalid_or_bool_reading():
    from app.models.schemas import DetailedTestSummary
    from app.services.requirements import RequirementItem, PerformanceRequirements, evaluate

    reqs = PerformanceRequirements(
        items=[
            RequirementItem(
                id="R-each",
                scope="each",
                metric="error_rate",
                operator="lte",
                value=0.5,
            )
        ]
    )
    summary = DetailedTestSummary(
        total_requests=10,
        avg_response_time=10.0,
        min_response_time=5.0,
        max_response_time=20.0,
        error_rate=0.0,
        throughput=10.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        per_label={
            "GET /ok": {"error_rate": 0.0, "success": {"p95_response_time": 10.0}},
            "GET /bad": {"error_rate": True, "success": {"p95_response_time": float("inf")}},
        },
    )
    res = evaluate(reqs, summary)
    assert res.verdict == "incomplete"
    assert res.items[0].status == "missing"
    assert res.items[0].actual is None


def test_throughput_cap_accepts_unicode_decimal_digits_and_rejects_superscript():
    from app.services.requirements import _throughput_cap_cached

    jmx_arabic = (
        b'<jmeterTestPlan><hashTree>'
        b'<ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">'
        + "١٠".encode("utf-8")
        + b'</stringProp></ThreadGroup>'
        b'<ConstantThroughputTimer enabled="true">'
        b'<doubleProp><name>throughput</name><value>60</value></doubleProp>'
        b'<stringProp name="calcMode">0</stringProp>'
        b'</ConstantThroughputTimer>'
        b'</hashTree></jmeterTestPlan>'
    )
    assert _throughput_cap_cached(jmx_arabic) == pytest.approx(10.0)

    jmx_super = (
        b'<jmeterTestPlan><hashTree>'
        b'<ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">'
        + "²".encode("utf-8")
        + b'</stringProp></ThreadGroup>'
        b'<ConstantThroughputTimer enabled="true">'
        b'<doubleProp><name>throughput</name><value>60</value></doubleProp>'
        b'<stringProp name="calcMode">0</stringProp>'
        b'</ConstantThroughputTimer>'
        b'</hashTree></jmeterTestPlan>'
    )
    assert _throughput_cap_cached(jmx_super) == pytest.approx(1.0)


def test_each_scope_preserves_fail_when_another_endpoint_is_unmeasured():
    """A definitive threshold violation must yield fail even if another matched endpoint lacks a reading."""
    from app.models.schemas import DetailedTestSummary
    from app.services.requirements import PerformanceRequirements, RequirementItem, evaluate

    summary = DetailedTestSummary(
        total_requests=20,
        successful_requests=10,
        failed_requests=10,
        error_rate=50.0,
        avg_response_time=250.0,
        min_response_time=10.0,
        max_response_time=800.0,
        throughput=10.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
        percentiles={"p95": 500.0},
        per_label={
            "GET /slow": {"count": 10, "p95_response_time": 500.0, "error_rate": 0.0},
            "GET /unmeasured": {"count": 10, "error_rate": 100.0},
        },
    )
    reqs = PerformanceRequirements(
        items=[
            RequirementItem(
                id="r-each-fail-wins",
                scope="each",
                metric="p95",
                operator="lte",
                value=200.0,
            )
        ]
    )
    ev = evaluate(reqs, summary)
    assert ev.verdict == "fail"
    assert ev.items[0].status == "fail"
    assert ev.items[0].actual == 500.0
    assert ev.items[0].matched_labels == ["GET /slow"]
