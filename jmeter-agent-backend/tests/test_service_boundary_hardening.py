"""Regression tests for backend service boundary handling (PR 5)."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services import baseline_compare, confirmations, http_safety, notifications, report_retention, trial_run
from app.services.jmeter.resource_monitor import ResourceMonitor, ResourceSnapshot
from app.services.jmeter.sla_engine import SLAConfig, SLAEngine, SLAThreshold, SLAVerdict
from app.services.storage import store


def test_url_helpers_handle_malformed_ipv6_without_raising():
    bad_url = "http://[::1"
    assert http_safety.sanitize_url(bad_url) == ""
    assert confirmations._redact_callback_url(bad_url) == "<redacted>"
    assert confirmations._redact_url_credentials(bad_url) == "<redacted>"
    assert notifications._host(bad_url) == "webhook"


def test_notifications_config_warnings_handle_malformed_urls(monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_URL", "http://[::1")
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "s3cr3t")
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "https://[::1")
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_URL", "")
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", "")

    warnings = notifications.config_warnings()
    assert any("WEBHOOK_URL" in w for w in warnings)
    assert any("SLACK_WEBHOOK_URL" in w for w in warnings)


@pytest.mark.asyncio
async def test_resource_monitor_honors_instance_thresholds():
    # Instance threshold (50% CPU, 50% mem) is stricter than global default (85/90)
    monitor = ResourceMonitor(cpu_threshold=50.0, memory_threshold=50.0)
    snap = ResourceSnapshot(
        cpu_percent=65.0,
        memory_percent=40.0,
        memory_used_gb=4.0,
        memory_total_gb=10.0,
        disk_percent=20.0,
    )
    monitor._latest_snapshot = snap
    assert monitor.is_safe(use_average=False) is False

    # Zero threshold must not fall back to settings default
    zero_monitor = ResourceMonitor(cpu_threshold=0.0, memory_threshold=0.0)
    assert zero_monitor.cpu_threshold == 0.0
    assert zero_monitor.memory_threshold == 0.0
    zero_monitor._latest_snapshot = ResourceSnapshot(1.0, 1.0, 0.1, 10.0, 10.0)
    assert zero_monitor.is_safe(use_average=False) is False


@pytest.mark.asyncio
async def test_baseline_compare_previous_run_handles_mixed_timezones():
    plan_id = "plan-tz-mix"
    project_id = "proj-tz-mix"
    summary = DetailedTestSummary(
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        p90_response_time=80.0,
        p95_response_time=90.0,
        p99_response_time=95.0,
        throughput=20.0,
        received_bytes_per_sec=1024.0,
        sent_bytes_per_sec=512.0,
    )
    earlier = TestExecutionInfo(
        id="exec-tz-1",
        project_id=project_id,
        test_plan_id=plan_id,
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc),
        summary=summary,
    )
    store.executions[earlier.id] = earlier
    try:
        # Naive datetime compared against tz-aware earlier execution must not raise TypeError
        prev = await baseline_compare._previous_run(
            "exec-tz-2",
            project_id,
            plan_id,
            datetime(2026, 1, 2, 11, 0, 0),
        )
        assert prev is not None
        assert prev.id == earlier.id
    finally:
        store.executions.pop(earlier.id, None)


@pytest.mark.asyncio
async def test_report_retention_prune_handles_tz_aware_now(tmp_path, monkeypatch):
    monkeypatch.setattr(type(settings), "REPORTS_DIR", property(lambda self: str(tmp_path)))
    run_dir = tmp_path / "exec-prune-tz"
    html_dir = run_dir / "html"
    html_dir.mkdir(parents=True)
    (html_dir / "index.html").write_text("<html>report</html>", encoding="utf-8")

    exec_info = TestExecutionInfo(
        id="exec-prune-tz",
        project_id="default",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        report_dir=str(run_dir),
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime(2025, 1, 1, 0, 0, 0),
        end_time=datetime(2025, 1, 1, 0, 5, 0),
    )
    store.executions[exec_info.id] = exec_info

    async def _no_protected():
        return set()

    monkeypatch.setattr(report_retention, "_protected", _no_protected)
    try:
        now_aware = datetime(2025, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
        res = await report_retention.prune(days=7, include_jtl=False, now=now_aware)
        assert res["pruned_runs"] >= 1
        assert not html_dir.exists()
    finally:
        store.executions.pop(exec_info.id, None)


def test_sla_engine_total_checks_matches_per_label_expansion():
    summary = SimpleNamespace(
        total_requests=100,
        per_label={
            "GET /a": {"custom_metric": 10.0},
            "GET /b": {"custom_metric": 20.0},
            "GET /c": {"custom_metric": 30.0},
        },
    )
    cfg = SLAConfig(
        thresholds=[
            SLAThreshold(metric="custom_metric", operator="lt", value=50.0, severity="fail"),
        ]
    )
    result = SLAEngine().evaluate(summary, cfg)
    assert result.verdict == SLAVerdict.PASS
    assert result.passed_checks == 3
    assert result.total_checks == 3
    assert "3/3 checks passed" in result.summary


def test_trial_run_handles_missing_hashtree_gracefully():
    no_tree_jmx = b"<jmeterTestPlan><TestPlan testname='Empty'/></jmeterTestPlan>"
    assert trial_run.outline(no_tree_jmx) == {"samplers": [], "headers": {}}

    orphan_sampler_jmx = (
        b"<jmeterTestPlan>"
        b"<HTTPSamplerProxy testname='Login'/>"
        b"</jmeterTestPlan>"
    )
    with pytest.raises(ValueError, match="hashTree"):
        trial_run.with_json_extractor(orphan_sampler_jmx, "Login", "token", "$.token")
