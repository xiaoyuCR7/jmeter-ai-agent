"""Regression tests for local_guard path normalization, policy guardrails, and Prometheus SSRF."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import socket

import httpx
import pytest
from pydantic import ValidationError

from app.core import local_access
from app.core.config import settings
from app.middleware.local_guard import LocalAccessMiddleware, _is_report_dashboard_path
from app.models.schemas import DetailedTestSummary
from app.services import server_metrics
from app.services.policy import PolicyConfig, PolicyEvaluator


def _make_summary() -> DetailedTestSummary:
    return DetailedTestSummary(
        total_requests=10,
        successful_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=20.0,
        min_response_time=10.0,
        max_response_time=40.0,
        p50_response_time=20.0,
        p90_response_time=30.0,
        p95_response_time=35.0,
        p99_response_time=38.0,
        throughput=10.0,
        duration_seconds=10.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
    )


# ── 1. local_guard.py report dashboard traversal tests ────────────────────────


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/reports/exec1/html/index.html", True),
        ("/reports/exec1/html/", True),
        ("/reports/exec1/html", True),
        ("/reports/exec1/html/../result.jtl", False),
        ("/reports/x/html/../../exec1/result.jtl", False),
        ("/reports/exec1/html/..\\result.jtl", False),
        ("/reports/./html/index.html", False),
        ("/reports/exec1/result.jtl", False),
    ],
)
def test_report_dashboard_path_rejects_traversal(path, expected):
    assert _is_report_dashboard_path(path) is expected


@pytest.mark.asyncio
async def test_local_guard_blocks_unauthenticated_report_traversal(monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "local")
    monkeypatch.setattr(local_access, "is_authorized", lambda _scope: False)

    reached = []

    async def inner_app(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = LocalAccessMiddleware(inner_app)

    async def run_request(path: str) -> tuple[int, bytes]:
        events = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            events.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "client": ("127.0.0.1", 50000),
        }
        await middleware(scope, receive, send)
        status = next(e["status"] for e in events if e["type"] == "http.response.start")
        body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")
        return status, body

    for bad_path in (
        "/reports/exec1/html/../result.jtl",
        "/reports/x/html/../../exec1/jmeter.log",
        "/reports/exec1/html/..\\environment.json",
    ):
        status, body = await run_request(bad_path)
        assert status == 401
        assert json.loads(body)["code"] == "local_access_required"

    assert reached == []

    status, _ = await run_request("/reports/exec1/html/index.html")
    assert status == 200
    assert reached == ["/reports/exec1/html/index.html"]


# ── 2. policy.py SetupThreadGroup / distributed deny / non-finite numbers ────


def _write_jmx(tmp_path, name: str, xml_body: str) -> str:
    path = tmp_path / name
    path.write_text(xml_body, encoding="utf-8")
    return str(path)


def test_policy_inspects_setup_and_post_thread_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    evaluator = PolicyEvaluator(
        PolicyConfig(
            allowed_hosts=["api.example.com"],
            max_threads=50,
            max_duration_seconds=60,
            auto_approve_tools=["execute_test"],
        )
    )

    unresolved_setup = _write_jmx(
        tmp_path,
        "setup_unresolved.jmx",
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Plan"/>
    <hashTree>
      <SetupThreadGroup testname="Setup" enabled="true">
        <stringProp name="ThreadGroup.num_threads">${__P(users,5000)}</stringProp>
        <boolProp name="ThreadGroup.scheduler">false</boolProp>
        <elementProp name="ThreadGroup.main_controller">
          <stringProp name="LoopController.loops">1</stringProp>
          <boolProp name="LoopController.continue_forever">false</boolProp>
        </elementProp>
      </SetupThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Req" enabled="true">
          <stringProp name="HTTPSampler.domain">api.example.com</stringProp>
          <stringProp name="HTTPSampler.path">/health</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""",
    )
    decision = evaluator.evaluate("execute_test", {"jmx_path": unresolved_setup})
    assert decision.action == "require_approval"
    assert decision.matched_rule == "threads_exceed_budget"

    infinite_post = _write_jmx(
        tmp_path,
        "post_infinite.jmx",
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Plan"/>
    <hashTree>
      <PostThreadGroup testname="Teardown" enabled="true">
        <stringProp name="ThreadGroup.num_threads">2</stringProp>
        <boolProp name="ThreadGroup.scheduler">false</boolProp>
        <elementProp name="ThreadGroup.main_controller">
          <stringProp name="LoopController.loops">1</stringProp>
          <boolProp name="LoopController.continue_forever">true</boolProp>
        </elementProp>
      </PostThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Req" enabled="true">
          <stringProp name="HTTPSampler.domain">api.example.com</stringProp>
          <stringProp name="HTTPSampler.path">/cleanup</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""",
    )
    decision = evaluator.evaluate("execute_test", {"jmx_path": infinite_post})
    assert decision.action == "require_approval"
    assert decision.matched_rule == "duration_exceed_budget"

    bounded_setup = _write_jmx(
        tmp_path,
        "setup_bounded.jmx",
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Plan"/>
    <hashTree>
      <SetupThreadGroup testname="Setup" enabled="true">
        <stringProp name="ThreadGroup.num_threads">2</stringProp>
        <boolProp name="ThreadGroup.scheduler">false</boolProp>
        <elementProp name="ThreadGroup.main_controller">
          <stringProp name="LoopController.loops">1</stringProp>
          <boolProp name="LoopController.continue_forever">false</boolProp>
        </elementProp>
      </SetupThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Req" enabled="true">
          <stringProp name="HTTPSampler.domain">api.example.com</stringProp>
          <stringProp name="HTTPSampler.path">/init</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""",
    )
    decision = evaluator.evaluate("execute_test", {"jmx_path": bounded_setup})
    assert decision.action == "auto_approve"


def test_policy_distributed_engine_limit_denies_even_when_tool_not_auto_approved(monkeypatch):
    monkeypatch.setattr(settings, "JMETER_DISTRIBUTED_MAX_ENGINES", 2)
    evaluator = PolicyEvaluator(
        PolicyConfig(
            allowed_hosts=["api.example.com"],
            auto_approve_tools=[],  # default opt-in empty list
        )
    )
    decision = evaluator.evaluate(
        "execute_distributed",
        {
            "remote_engines": "10.0.0.1:1099,10.0.0.2:1099,10.0.0.3:1099",
        },
    )
    assert decision.action == "deny"
    assert decision.matched_rule == "distributed_engines_exceed_limit"


def test_policy_handles_non_finite_numeric_arguments_without_overflow():
    evaluator = PolicyEvaluator(
        PolicyConfig(
            allowed_hosts=["api.example.com"],
            auto_approve_tools=["run_llm_benchmark", "start_capacity_search", "update_jmx"],
        )
    )
    for bad_val in (float("inf"), float("-inf"), float("nan")):
        decision = evaluator.evaluate(
            "run_llm_benchmark",
            {
                "target_url": "https://api.example.com/v1/chat/completions",
                "concurrency": bad_val,
                "duration_seconds": bad_val,
            },
        )
        assert decision.action == "require_approval"

        cap_decision = evaluator.evaluate(
            "start_capacity_search",
            {
                "target_hosts": ["api.example.com"],
                "start_threads": 1,
                "max_threads": 10,
                "factor": bad_val,
            },
        )
        assert cap_decision.action == "require_approval"


# ── 3. server_metrics.py SSRF / DNS pinning / atomic cache / mixed tz ───────


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254",
        "http://169.254.170.2",
        "http://100.100.100.200",
        "http://[::ffff:169.254.169.254]",
        "http://[fd00:ec2::254]",
    ],
)
def test_monitoring_config_rejects_cloud_metadata_ips(bad_url):
    with pytest.raises(ValidationError):
        server_metrics.MonitoringConfig(prometheus_url=bad_url)


def test_monitoring_config_allows_private_and_loopback_urls():
    cfg_local = server_metrics.MonitoringConfig(prometheus_url="http://127.0.0.1:9090/")
    cfg_private = server_metrics.MonitoringConfig(prometheus_url="http://10.0.0.10:9090")
    assert cfg_local.prometheus_url == "http://127.0.0.1:9090"
    assert cfg_private.prometheus_url == "http://10.0.0.10:9090"


@pytest.mark.asyncio
async def test_probe_and_collect_block_metadata_dns_resolution(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(server_metrics.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(server_metrics, "resolve_validated_env_proxy", lambda _url: None)

    probe_result = await server_metrics.probe("http://prom.internal:9090")
    assert probe_result["reachable"] is False
    assert "metadata" in (probe_result["error"] or "").lower()

    cfg = server_metrics.MonitoringConfig(
        prometheus_url="http://prom.internal:9090",
        queries=[server_metrics.MetricQuery(name="CPU", promql="up")],
    )
    now = datetime.now()
    collected = await server_metrics.collect(cfg, now - timedelta(seconds=30), now)
    assert len(collected["metrics"]) == 1
    assert "metadata" in (collected["metrics"][0].get("error") or "").lower()


@pytest.mark.asyncio
async def test_probe_allows_injected_transport_for_normal_url():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"status": "success", "data": {"version": "2.51.0"}})
    )
    result = await server_metrics.probe("http://127.0.0.1:9090", transport=transport)
    assert result == {"reachable": True, "version": "2.51.0", "error": None}


@pytest.mark.asyncio
async def test_evidence_for_validates_environment_url_and_mixed_tz(tmp_path, monkeypatch):
    report_dir = tmp_path / "run1"
    report_dir.mkdir()
    (report_dir / "environment.json").write_text(
        json.dumps({"prometheus_url": "http://169.254.169.254"}), encoding="utf-8"
    )

    cfg = server_metrics.MonitoringConfig(
        prometheus_url="http://127.0.0.1:9090",
        queries=[server_metrics.MetricQuery(name="CPU", promql="up")],
    )

    async def fake_get_config(_project_id):
        return cfg

    monkeypatch.setattr(server_metrics, "get_config", fake_get_config)

    res = await server_metrics.evidence_for(
        {
            "project_id": "default",
            "report_dir": str(report_dir),
            "start_time": "2026-12-10T10:00:00+00:00",
            "end_time": "2026-12-10T10:05:00+00:00",
        },
        _make_summary(),
    )
    assert res["status"] == "error"
    assert "metadata" in res["error"].lower()

    # Now use a valid environment URL and verify mixed tz-aware/naive datetimes do not raise TypeError.
    (report_dir / "environment.json").write_text(
        json.dumps({"prometheus_url": "http://127.0.0.1:9090"}), encoding="utf-8"
    )
    start_dt = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    end_dt = (start_dt + timedelta(minutes=5)).astimezone().replace(tzinfo=None)  # naive local

    async def fake_collect(config, s, e, *, transport=None):
        return {
            "collected_at": "2026-12-10T10:06:00",
            "prometheus_url": config.prometheus_url,
            "test_start": s.timestamp(),
            "test_end": e.timestamp(),
            "step": 5,
            "metrics": [{"name": "CPU", "unit": "%", "series": []}],
        }

    monkeypatch.setattr(server_metrics, "collect", fake_collect)
    res_ok = await server_metrics.evidence_for(
        {
            "project_id": "default",
            "report_dir": str(report_dir),
            "start_time": start_dt,
            "end_time": end_dt,
        },
        _make_summary(),
    )
    assert res_ok["status"] == "no_data"


def test_store_cache_concurrent_writes_are_atomic(tmp_path):
    def write_one(idx: int):
        payload = {
            "prometheus_url": "http://127.0.0.1:9090",
            "metrics": [{"name": f"m{idx}", "series": []}],
        }
        server_metrics.store_cache(str(tmp_path), payload)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_one, range(24)))

    cached = server_metrics.load_cached(str(tmp_path))
    assert cached is not None
    assert cached["prometheus_url"] == "http://127.0.0.1:9090"
    assert len(cached["metrics"]) == 1


def test_policy_handles_huge_integers_without_overflow():
    cfg = PolicyConfig(
        allowed_hosts=["api.example.com"],
        max_threads=50,
        max_duration_seconds=60,
        auto_approve_tools=["run_llm_benchmark"],
    )
    decision = PolicyEvaluator(cfg).evaluate(
        "run_llm_benchmark",
        {
            "base_url": "https://api.example.com/v1/chat/completions",
            "concurrency": 10**400,
            "duration_seconds": 10**400,
        },
    )
    assert decision.action == "require_approval"


def test_normalize_dt_preserves_instant_for_mixed_aware_and_naive():
    aware_start = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    naive_local_end = (aware_start + timedelta(minutes=5)).astimezone().replace(tzinfo=None)
    norm_start = server_metrics._normalize_dt(aware_start)
    norm_end = server_metrics._normalize_dt(naive_local_end)
    assert norm_start.tzinfo is not None and norm_end.tzinfo is not None
    assert int(norm_end.timestamp() - norm_start.timestamp()) == 300


def test_store_cache_retries_transient_permission_error(tmp_path, monkeypatch):
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src_p, dst_p):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("simulated Windows sharing violation")
        return real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(server_metrics.time, "sleep", lambda _s: None)
    payload = {"prometheus_url": "http://127.0.0.1:9090", "metrics": [{"name": "cpu", "series": []}]}
    server_metrics.store_cache(str(tmp_path), payload)
    assert attempts["count"] == 3
    assert server_metrics.load_cached(str(tmp_path)) == payload


@pytest.mark.asyncio
async def test_evidence_for_reads_cached_snapshot_offline_and_refresh_preserves_cache(tmp_path, monkeypatch):
    report_dir = tmp_path / "hist_run"
    report_dir.mkdir()
    blocked_url = "http://169.254.169.254"
    (report_dir / "environment.json").write_text(
        json.dumps({"prometheus_url": blocked_url}), encoding="utf-8"
    )
    cached_payload = {
        "collected_at": "2026-12-10T10:06:00",
        "prometheus_url": blocked_url,
        "test_start": 1700000000.0,
        "test_end": 1700000300.0,
        "step": 5,
        "metrics": [
            {
                "name": "CPU",
                "unit": "%",
                "series": [{"labels": "instance=app", "points": [[1700000060.0, 42.0]]}],
            }
        ],
    }
    server_metrics.store_cache(str(report_dir), cached_payload)

    cfg = server_metrics.MonitoringConfig(
        prometheus_url="http://127.0.0.1:9090",
        queries=[server_metrics.MetricQuery(name="CPU", promql="up")],
    )

    async def fake_get_config(_project_id):
        return cfg

    monkeypatch.setattr(server_metrics, "get_config", fake_get_config)
    exec_obj = {
        "project_id": "default",
        "report_dir": str(report_dir),
        "start_time": datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2026, 12, 10, 10, 5, 0, tzinfo=timezone.utc),
    }

    # Offline read succeeds from valid cached snapshot even though URL is now rejected for new requests.
    res = await server_metrics.evidence_for(exec_obj, _make_summary())
    assert res["status"] == "ok"
    assert res["metrics"][0]["avg"] == 42.0

    # Force refresh fails validation for blocked URL, but leaves the existing cached snapshot intact on disk.
    refreshed = await server_metrics.evidence_for(exec_obj, _make_summary(), force_refresh=True)
    assert refreshed["status"] == "error"
    assert server_metrics.load_cached(str(report_dir)) == cached_payload


def test_describe_adds_proxy_opt_in_hint_when_ambient_proxy_set(monkeypatch):
    monkeypatch.delenv("BENCH_USE_ENV_PROXY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    msg = server_metrics._describe(ValueError("Prometheus host could not be resolved"))
    assert "BENCH_USE_ENV_PROXY=1" in msg
