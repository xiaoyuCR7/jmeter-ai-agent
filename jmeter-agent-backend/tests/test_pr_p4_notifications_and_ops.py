"""PR-P4 verification tests: approval IM notifications & ticket hardening, post_run ordering &
universal zero-LLM-key skip & atomic writes, policy XML/cache/deny_windows/capacity duration,
GoalRuntime DB lease/outbox/goal.recovered/bounded concurrency, local_guard K8s/TLS & token cache,
and read-only console project filter & Team Experiences panel.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.core import local_access
from app.core.config import settings
from app.main import app
from app.models.db import ApprovalTicketRow, WatchGoalModel, get_session_factory, init_db
from app.models.schemas import (
    DetailedTestSummary,
    ReportAnalysis,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services import im_channels, notifications, policy, post_run
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.confirmations import ConfirmationManager, confirmations
from app.services.goal_runtime import GoalRuntime
from app.services.storage import store


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_summary() -> DetailedTestSummary:
    return DetailedTestSummary(
        total_requests=100,
        avg_response_time=120.0,
        min_response_time=20.0,
        max_response_time=300.0,
        error_rate=0.0,
        throughput=50.0,
        received_bytes_per_sec=1000.0,
        sent_bytes_per_sec=500.0,
        percentiles={"p50": 100.0, "p95": 220.0, "p99": 280.0},
    )


# ── 1. Approval IM Cards, details_json Redaction, Pagination & Stale Approved Expiry ──


def test_im_approval_and_recovered_cards_render_cleanly():
    slack = im_channels.SlackWebhookAdapter()
    feishu = im_channels.FeishuWebhookAdapter()

    ticket_payload = {
        "ticket_id": "tkt-1234567890",
        "tool_name": "run_test_plan",
        "project": "checkout-api",
        "source": "mcp",
        "status": "pending",
        "reason": "threads exceed budget",
        "expires_at": "2026-12-08T12:00:00",
    }
    s_req = slack.build_body("approval.required", ticket_payload)
    f_req = feishu.build_body("approval.required", ticket_payload)
    assert "APPROVAL REQUIRED" in s_req["text"]
    assert "POST /api/v1/approvals/tkt-1234567890/decide" in str(s_req["blocks"])
    assert f_req["card"]["header"]["template"] == "orange"
    assert "单向只读审批通知" in str(f_req["card"]["elements"])

    decided_ok = dict(ticket_payload, status="approved")
    assert feishu.build_body("approval.decided", decided_ok)["card"]["header"]["template"] == "green"
    decided_no = dict(ticket_payload, status="denied")
    assert feishu.build_body("approval.decided", decided_no)["card"]["header"]["template"] == "red"

    rec_payload = {
        "goal_id": "goal-abc",
        "goal_name": "Checkout Watch",
        "gate_status": "pass",
        "narrative": "P95 returned below 200ms.",
    }
    assert "RECOVERED" in slack.build_body("goal.recovered", rec_payload)["text"]
    assert feishu.build_body("goal.recovered", rec_payload)["card"]["header"]["template"] == "green"


@pytest.mark.asyncio
async def test_approval_ticket_details_redaction_pagination_expiry_and_notifications(monkeypatch):
    await init_db()
    mgr = ConfirmationManager()
    sent_events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        notifications,
        "notify_approval_event",
        lambda event, ticket: sent_events.append((event, dict(ticket))),
    )

    t1 = await mgr._create_ticket(
        tool_name="run_llm_benchmark",
        arguments={"target_url": "https://user:pass@api.example.com/v1?token=abc", "api_key": "sk-secret-1"},
        details={
            "callback_url": "https://hooks.example.com/secret/path?k=1",
            "headers": {"Authorization": "Bearer secret-header"},
            "nested": {"password": "pw-value", "safe": "ok"},
        },
        reason="needs review",
        ttl_seconds=3600,
    )
    assert len(sent_events) == 1 and sent_events[0][0] == "approval.required"

    tickets = await mgr.list_tickets(status="pending", limit=50, offset=0)
    row_t1 = next(t for t in tickets if t["ticket_id"] == t1)
    assert row_t1["arguments"]["api_key"] == "<redacted>"
    assert "pass@" not in row_t1["arguments"]["target_url"]
    assert row_t1["details"]["callback_url"] == "https://hooks.example.com"
    assert row_t1["details"]["headers"]["Authorization"] == "<redacted>"
    assert row_t1["details"]["nested"]["password"] == "<redacted>"
    assert row_t1["details"]["nested"]["safe"] == "ok"

    # Decide t1 -> emits approval.decided
    decided = await mgr.decide_ticket(t1, approved=True)
    assert decided["status"] == "approved"
    assert len(sent_events) == 2 and sent_events[1][0] == "approval.decided"

    # Force t1's expires_at into the past and verify list_tickets() expires stale 'approved' tickets too
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    async with get_session_factory()() as session:
        await session.execute(
            update(ApprovalTicketRow)
            .where(ApprovalTicketRow.ticket_id == t1)
            .values(expires_at=past)
        )
        await session.commit()

    approved_after = await mgr.list_tickets(status="approved", limit=50, offset=0)
    assert all(t["ticket_id"] != t1 for t in approved_after)
    expired_after = await mgr.list_tickets(status="expired", limit=50, offset=0)
    assert any(t["ticket_id"] == t1 for t in expired_after)

    # Pagination check on GET /api/v1/approvals
    t2 = await mgr._create_ticket(
        tool_name="run_test_plan", arguments={"plan_id": "p2"}, details=None, reason="r2", ttl_seconds=3600
    )
    t3 = await mgr._create_ticket(
        tool_name="run_test_plan", arguments={"plan_id": "p3"}, details=None, reason="r3", ttl_seconds=3600
    )
    page1 = await mgr.list_tickets(status="pending", limit=1, offset=0)
    page2 = await mgr.list_tickets(status="pending", limit=1, offset=1)
    assert len(page1) == 1 and len(page2) == 1
    assert page1[0]["ticket_id"] != page2[0]["ticket_id"]
    assert {page1[0]["ticket_id"], page2[0]["ticket_id"]}.issubset({t2, t3} | {t["ticket_id"] for t in await mgr.list_tickets(status="pending", limit=50)})


# ── 2. post_run.py Ordering, Universal Zero-LLM-Key Skip & Atomic Write ──


@pytest.mark.asyncio
async def test_post_run_universal_zero_llm_key_skip_and_atomic_markdown(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "local")
    monkeypatch.setattr(post_run, "_has_usable_llm_config", lambda ai_model=None: False)
    called_analysis_for = False

    async def _fail_if_called(*args, **kwargs):
        nonlocal called_analysis_for
        called_analysis_for = True
        raise AssertionError("analysis_for must not be called in Zero-LLM-Key mode")

    monkeypatch.setattr(post_run, "analysis_for", _fail_if_called)

    exe = TestExecutionInfo(
        id="exec-zero-key-local",
        project_id="default",
        test_plan_id="plan-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(tmp_path / "plan.jmx"),
        report_dir=str(tmp_path),
        summary=_make_summary(),
    )
    await post_run._write_analysis(exe, None)
    assert not called_analysis_for
    assert exe.ai_analysis is None

    # Atomic write verification
    analysis = ReportAnalysis(
        analysis_status="completed",
        overall_assessment="Solid performance.",
        conclusion="Pass.",
        language="en",
    )
    saved = post_run.save_analysis_markdown(str(tmp_path), "exec-atomic", analysis)
    assert saved and Path(saved).is_file()
    assert "Solid performance." in Path(saved).read_text(encoding="utf-8")
    assert not list(tmp_path.glob(".ai_analysis.md.*.tmp"))


@pytest.mark.asyncio
async def test_post_run_emits_analysis_completed_after_persist_and_record_facts(tmp_path, monkeypatch):
    events: list[str] = []
    exe = TestExecutionInfo(
        id="exec-order-check",
        project_id="default",
        test_plan_id="plan-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(tmp_path / "plan.jmx"),
        report_dir=str(tmp_path),
        summary=_make_summary(),
    )
    monkeypatch.setitem(store.executions, exe.id, exe)
    monkeypatch.setattr(post_run, "_has_usable_llm_config", lambda ai_model=None: True)

    async def fake_analysis_for(e, ai_model=None, lang=None):
        events.append("analysis_for")
        return ReportAnalysis(analysis_status="completed", overall_assessment="ok", conclusion="ok", language="en")

    async def fake_persist(e):
        events.append("persist_execution")

    async def fake_record_facts(e):
        events.append("record_facts")

    async def fake_emit(ev, e):
        events.append(f"emit:{ev}")

    monkeypatch.setattr(post_run, "analysis_for", fake_analysis_for)
    monkeypatch.setattr("app.services.execution_lifecycle.persist_execution", fake_persist)
    monkeypatch.setattr(post_run, "record_facts", fake_record_facts)
    monkeypatch.setattr(post_run.execution_lifecycle, "emit", fake_emit)

    await post_run.finish_run(exe)
    assert events == ["analysis_for", "persist_execution", "record_facts", "emit:analysis_completed"]


# ── 3. policy.py XML Hardening, mtime_ns Cache, deny_windows & Capacity Cumulative Duration ──


def test_policy_xml_disabled_propagation_unknown_tg_and_non_http_sampler(tmp_path):
    # Disabled ThreadGroup with following <hashTree> containing a denied host must be ignored
    disabled_jmx = tmp_path / "disabled_tg.jmx"
    disabled_jmx.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="Disabled" enabled="false">
        <stringProp name="ThreadGroup.num_threads">9999</stringProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="ProdCall" enabled="true">
          <stringProp name="HTTPSampler.domain">prod.secret.internal</stringProp>
        </HTTPSamplerProxy>
      </hashTree>
      <ThreadGroup testname="Active" enabled="true">
        <stringProp name="ThreadGroup.num_threads">10</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">60</stringProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="StagingCall" enabled="true">
          <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
        </HTTPSamplerProxy>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""",
        encoding="utf-8",
    )

    cfg = policy.PolicyConfig(
        allowed_hosts=["staging.example.com"],
        denied_hosts=["prod.*"],
        max_threads=50,
        max_duration_seconds=300,
        auto_approve_tools=["run_test_plan", "start_capacity_search"],
    )
    evaluator = policy.PolicyEvaluator(cfg)
    import xml.etree.ElementTree as ET
    root = ET.fromstring(disabled_jmx.read_bytes())
    hosts, unresolved = policy._extract_jmx_hosts(root)
    assert hosts == ["staging.example.com"]
    assert not unresolved
    threads, _, max_sched, unbounded, enabled_groups = policy._inspect_thread_groups(root)
    assert threads == 10 and max_sched == 60 and not unbounded and enabled_groups == 1

    # Plugin ThreadGroup (ConcurrencyThreadGroup) -> fail-closed
    plugin_root = ET.fromstring(
        """<jmeterTestPlan><hashTree>
        <com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroup enabled="true"/>
        <hashTree><HTTPSamplerProxy enabled="true"><stringProp name="HTTPSampler.domain">staging.example.com</stringProp></HTTPSamplerProxy></hashTree>
        </hashTree></jmeterTestPlan>"""
    )
    unknown_tg, non_http = policy._inspect_nonstandard_elements(plugin_root)
    assert unknown_tg is True and non_http is False

    # Non-HTTP sampler (JDBCSampler) -> fail-closed
    jdbc_root = ET.fromstring(
        """<jmeterTestPlan><hashTree>
        <ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">5</stringProp></ThreadGroup>
        <hashTree><JDBCSampler enabled="true"/></hashTree>
        </hashTree></jmeterTestPlan>"""
    )
    unknown_tg2, non_http2 = policy._inspect_nonstandard_elements(jdbc_root)
    assert unknown_tg2 is False and non_http2 is True

    # Capacity search cumulative duration uses experiments.capacity_steps(10, 30, 1.5) -> [10, 15, 23, 30] (4 steps * 100s = 400s > 300s)
    dec = evaluator.evaluate(
        "start_capacity_search",
        {
            "target_url": "https://staging.example.com/api",
            "start_threads": 10,
            "max_threads": 30,
            "factor": 1.5,
            "step_duration_seconds": 100,
        },
    )
    assert dec.action == "require_approval"
    assert dec.matched_rule == "duration_exceed_budget"


def test_policy_deny_windows_and_mtime_cache(tmp_path, monkeypatch):
    now_utc = datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)  # Monday 14:30 UTC
    assert policy._matches_deny_window(["Mon-Fri 09:00-18:00 UTC"], now_utc) == "Mon-Fri 09:00-18:00 UTC"
    assert policy._matches_deny_window(["Sat-Sun 09:00-18:00 UTC"], now_utc) is None
    assert policy._matches_deny_window(["22:00-06:00 UTC"], datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)) is not None

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - staging.example.com\ndeny_windows:\n  - 'Mon-Fri 09:00-18:00 UTC'\n",
        encoding="utf-8",
    )
    policy.clear_policy_cache()
    ev1 = policy.load_policy(str(policy_file))
    ev2 = policy.load_policy(str(policy_file))
    assert ev1 is ev2  # served from mtime_ns cache
    orig_match = policy._matches_deny_window
    monkeypatch.setattr(policy, "_matches_deny_window", lambda windows, _now=None: orig_match(windows, now_utc))
    dec = ev1.evaluate("run_test_plan", {"target_url": "https://staging.example.com"})
    assert dec.action == "deny" and dec.matched_rule == "deny_window"


# ── 4. GoalRuntime DB Lease, Outbox Pattern, goal.recovered & Bounded Concurrency ──


@pytest.mark.asyncio
async def test_goal_runtime_lease_outbox_recovered_and_lock_guard(monkeypatch):
    await init_db()
    rt = GoalRuntime()
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(settings, "WEBHOOK_URL", "https://hooks.example.com/global")

    # Nonexistent goal must not leak into _locks
    with pytest.raises(LookupError):
        await rt.run_goal_once("goal-does-not-exist")
    assert "goal-does-not-exist" not in rt._locks

    goal = await rt.create_goal(project_id="proj-p4-goal", name="P4 Watch", interval_seconds=1)
    gid = goal["id"]

    # Simulate another worker holding a live DB lease
    future_lease = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    async with get_session_factory()() as session:
        await session.execute(
            update(WatchGoalModel)
            .where(WatchGoalModel.id == gid)
            .values(lease_owner="other-worker-999", lease_until=future_lease)
        )
        await session.commit()

    skipped = await rt.run_goal_once(gid, force=True)
    assert skipped["skipped"] is True and skipped["reason"] == "lease_held"

    # Clear lease and test Outbox + goal.recovered
    async with get_session_factory()() as session:
        await session.execute(
            update(WatchGoalModel)
            .where(WatchGoalModel.id == gid)
            .values(lease_owner=None, lease_until=None)
        )
        await session.commit()

    monkeypatch.setattr(rt, "_find_latest_completed_execution_id", AsyncMock(side_effect=["exec-fail-1", "exec-pass-2"]))
    emitted: list[tuple[str, str | None]] = []
    outbox_seen_before_send: list[bool] = []

    async def fake_send_goal_event(event, payload, **kwargs):
        if event == "goal.alert":
            async with get_session_factory()() as s:
                row = await s.get(WatchGoalModel, gid)
                pending = (row.checkpoint_json or {}).get("pending_alerts") or []
                outbox_seen_before_send.append(
                    any(item.get("delivery_id") == kwargs.get("delivery_id") for item in pending)
                )
        emitted.append((event, kwargs.get("delivery_id")))
        return {
            "delivered": True,
            "attempted": 1,
            "succeeded": 1,
            "delivery_id": kwargs.get("delivery_id") or "did",
            "succeeded_destinations": ["global"],
            "failed_destinations": [],
        }

    monkeypatch.setattr(notifications, "send_goal_event", fake_send_goal_event)

    fail_report = SimpleNamespace(
        gate_status="fail",
        gate_reasons=["p95_exceeded"],
        summary_metrics={"p95_response_time": 950.0},
        regression_findings=[{"kind": "latency", "metric": "p95"}],
        suspect_commits=[],
        recommended_verification=None,
        narrative="Latency regressed.",
    )
    pass_report = SimpleNamespace(
        gate_status="pass",
        gate_reasons=[],
        summary_metrics={"p95_response_time": 120.0},
        regression_findings=[],
        suspect_commits=[],
        recommended_verification=None,
        narrative="Latency recovered.",
    )
    monkeypatch.setattr(WatchdogAgent, "investigate", AsyncMock(side_effect=[fail_report, pass_report]))

    res1 = await rt.run_goal_once(gid, force=True)
    assert res1["run"]["status"] == "alerted"
    assert outbox_seen_before_send == [True]  # Outbox committed BEFORE external send!

    res2 = await rt.run_goal_once(gid, force=True)
    assert res2["run"]["summary"]["recovered"] is True
    assert [ev for ev, _ in emitted] == ["goal.alert", "goal.recovered"]
    await rt.update_status(gid, "cancel")


# ── 5. local_guard K8s/ALB /health Probe, X-Forwarded-Proto & local_access mtime Cache ──


@pytest.mark.asyncio
async def test_local_guard_headless_health_and_forwarded_proto_and_token_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["api.internal"])
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-tok-1"])

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://10.244.0.15:8000") as client:
        # K8s kubelet / ALB sends pod IP as Host header -> /health must return 200 in headless mode
        r_health = await client.get("/health", headers={"Host": "10.244.0.15:8000"})
        assert r_health.status_code == 200

        # Non-health routes still enforce TrustedHostMiddleware
        r_api_bad_host = await client.get("/api/v1/approvals", headers={"Host": "10.244.0.15:8000"})
        assert r_api_bad_host.status_code == 400

    # OriginGuard honors X-Forwarded-Proto: https behind TLS-terminating proxy
    async with AsyncClient(transport=transport, base_url="http://api.internal") as client:
        r_ok = await client.post(
            "/api/v1/mcp/unknown",
            headers={
                "Host": "api.internal",
                "Origin": "https://api.internal",
                "X-Forwarded-Proto": "https",
                "Authorization": "Bearer mcp-tok-1",
            },
        )
        assert r_ok.status_code != 403 or r_ok.json().get("detail") != "Origin not allowed"

    # local_access.get_token() mtime_ns cache
    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    local_access.clear_token_cache()
    t1 = local_access.get_token()
    t2 = local_access.get_token()
    assert t1 == t2 and len(t1) >= 32


# ── 6. Read-Only Console Project Filter, Team Experiences & Nginx Allowlist ──


def test_console_pr_p4_project_filter_experiences_and_zero_xss():
    nginx_conf = (REPO_ROOT / "deploy" / "console" / "nginx.conf").read_text(encoding="utf-8")
    assert "location = /api/v1/console/experiences" in nginx_conf

    html = (REPO_ROOT / "deploy" / "console" / "public" / "index.html").read_text(encoding="utf-8")
    assert 'id="projectFilterSelect"' in html
    assert 'id="expList"' in html
    assert 'id="expReviewBadge"' in html

    js = (REPO_ROOT / "deploy" / "console" / "public" / "app.js").read_text(encoding="utf-8")
    assert "/api/v1/console/experiences" in js
    assert "project_id=" in js
    assert "needs_review" in js
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "localStorage", "sessionStorage", "document.cookie"):
        assert forbidden not in js


def test_capacity_search_duration_accounts_for_confirm_and_refine(tmp_path):
    """Cumulative capacity search duration includes confirm_stop and refine_steps runs."""
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        """
max_threads: 100
max_duration_seconds: 250
allowed_hosts:
  - "staging.example.com"
auto_approve_tools:
  - start_capacity_search
""".strip(),
        encoding="utf-8",
    )
    from app.services.policy import load_policy
    evaluator = load_policy(str(policy_file))
    # 2 ramp steps (10 -> 15 at factor=1.5) * 100s = 200s <= 250s when confirm_stop=False, refine_steps=0
    dec_bare = evaluator.evaluate(
        "start_capacity_search",
        {
            "start_threads": 10,
            "max_threads": 15,
            "factor": 1.5,
            "duration_seconds": 100,
            "confirm_stop": False,
            "refine_steps": 0,
            "target_url": "https://staging.example.com/api",
        },
    )
    assert dec_bare.action == "auto_approve"

    # With confirm_stop=True (+1 run => 300s > 250s), must require_approval
    dec_confirm = evaluator.evaluate(
        "start_capacity_search",
        {
            "start_threads": 10,
            "max_threads": 15,
            "factor": 1.5,
            "duration_seconds": 100,
            "confirm_stop": True,
            "refine_steps": 0,
            "target_url": "https://staging.example.com/api",
        },
    )
    assert dec_confirm.action == "require_approval"
    assert dec_confirm.matched_rule == "duration_exceed_budget"

    # With confirm_stop=False and refine_steps=1 (+1 run => 300s > 250s), must require_approval
    dec_refine = evaluator.evaluate(
        "start_capacity_search",
        {
            "start_threads": 10,
            "max_threads": 15,
            "factor": 1.5,
            "duration_seconds": 100,
            "confirm_stop": False,
            "refine_steps": 1,
            "target_url": "https://staging.example.com/api",
        },
    )
    assert dec_refine.action == "require_approval"
    assert dec_refine.matched_rule == "duration_exceed_budget"


def test_load_policy_does_not_cache_transient_oserror(tmp_path, monkeypatch):
    from pathlib import Path as _Path
    from app.services.policy import clear_policy_cache, load_policy

    clear_policy_cache()
    policy_file = tmp_path / "transient.yaml"
    policy_file.write_text("auto_approve_tools: ['execute_test']\n", encoding="utf-8")

    orig_read_text = _Path.read_text
    calls = {"n": 0}

    def _flaky_read_text(self, *args, **kwargs):
        if self == policy_file and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError("transient read error")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(_Path, "read_text", _flaky_read_text)
    ev1 = load_policy(str(policy_file))
    assert ev1.config is None
    assert ev1.load_error is not None

    ev2 = load_policy(str(policy_file))
    assert ev2.config is not None
    assert ev2.config.auto_approve_tools == ["execute_test"]


@pytest.mark.asyncio
async def test_goal_runtime_fences_stale_lease_owner_before_commit(monkeypatch):
    """If another worker takes the lease during investigate(), stale owner aborts without committing or alerting."""
    from types import SimpleNamespace
    from sqlalchemy import update
    from app.models.db import WatchGoalModel, get_session_factory, init_db
    from app.services.goal_runtime import GoalRuntime
    from app.services.ai.agents.watchdog_agent import WatchdogAgent
    from app.services import notifications

    await init_db()
    rt = GoalRuntime()
    goal = await rt.create_goal(
        project_id="proj-fence",
        name="fence-test",
        goal_type="watch_project",
        interval_seconds=60,
        max_runs=1,
    )
    gid = goal["id"]

    async def _fake_latest(self, project_id, test_plan_id):
        return "exec-fence-1"

    sent_events = []

    async def _fake_send(event, payload, **kwargs):
        sent_events.append((event, payload))
        return {"attempted": 1, "delivered": True, "failed_destinations": []}

    async def _steal_lease_and_investigate(self, execution_id, **kwargs):
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(
                update(WatchGoalModel)
                .where(WatchGoalModel.id == gid)
                .values(lease_owner="other-worker:deadbeef")
            )
            await session.commit()
        return SimpleNamespace(
            gate_status="fail",
            gate_reasons=["regression"],
            summary_metrics={},
            regression_findings=[{"kind": "p95", "metric": "p95", "label": "api"}],
            suspect_commits=[],
            recommended_verification=None,
            narrative="regressed",
        )

    monkeypatch.setattr(GoalRuntime, "_find_latest_completed_execution_id", _fake_latest)
    monkeypatch.setattr(WatchdogAgent, "investigate", _steal_lease_and_investigate)
    monkeypatch.setattr(notifications, "send_goal_event", _fake_send)

    res = await rt.run_goal_once(gid, force=True)
    assert res["skipped"] is True
    assert res["reason"] == "lease_lost"
    assert sent_events == []
    after = await rt.get_goal(gid)
    assert after["runs_completed"] == 0
    await rt.update_status(gid, "cancel")
