"""Tests for PR-J: read-only GoalRuntime periodic regression watch, HMAC goal.alert, and crash-resume."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import settings
from app.core.time import utc_now_naive
from app.main import app
from app.models.db import GoalRunLogModel, WatchGoalModel, get_session_factory, init_db
from app.models.schemas import (
    DetailedTestSummary,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services.ai.agents.watchdog_agent import WatchdogAgent, WatchdogReport
from app.services.execution_lifecycle import ExecutionLifecycle, execution_lifecycle
from app.services.goal_runtime import GoalRuntime, MAX_CONSECUTIVE_FAILURES
from app.services.storage import store


@pytest.fixture
def webhook_receiver():
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw_body": raw,
                    "body": json.loads(raw.decode("utf-8")),
                }
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}", received
    finally:
        srv.shutdown()


def _seed_execution(
    execution_id: str,
    *,
    project_id: str = "goal-proj",
    test_plan_id: str = "plan-1",
    end_time: datetime | None = None,
    p95: float = 120.0,
) -> TestExecutionInfo:
    now = end_time or utc_now_naive()
    exe = TestExecutionInfo(
        id=execution_id,
        project_id=project_id,
        test_plan_id=test_plan_id,
        status=TestExecutionStatus.COMPLETED,
        start_time=now - timedelta(seconds=10),
        end_time=now,
        jmx_path="plan.jmx",
        report_dir="",
        summary=DetailedTestSummary(
            total_requests=100,
            avg_response_time=p95 * 0.6,
            min_response_time=10.0,
            max_response_time=p95 * 1.5,
            p95_response_time=p95,
            p99_response_time=p95 * 1.2,
            error_rate=0.0,
            throughput=10.0,
            received_bytes_per_sec=1024.0,
            sent_bytes_per_sec=512.0,
            percentiles={"p50": p95 * 0.5, "p90": p95 * 0.9, "p95": p95, "p99": p95 * 1.2},
        ),
    )
    store.executions[execution_id] = exe
    return exe


@pytest.mark.asyncio
async def test_goal_creation_validation_and_limits(monkeypatch):
    await init_db()
    rt = GoalRuntime()
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(settings, "GOAL_MAX_ACTIVE", 2)
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["hooks.example.com"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", False)

    # Interval below minimum rejected
    with pytest.raises(ValueError, match="interval_seconds"):
        await rt.create_goal(project_id="goal-proj", name="Too Fast", interval_seconds=10)

    # watch_plan without test_plan_id rejected
    with pytest.raises(ValueError, match="test_plan_id"):
        await rt.create_goal(project_id="goal-proj", name="Missing Plan", goal_type="watch_plan")

    # Non-whitelisted / metadata callback URL rejected
    with pytest.raises(ValueError, match="not allowed|metadata|https"):
        await rt.create_goal(
            project_id="goal-proj",
            name="Bad CB",
            callback_url="http://169.254.169.254/latest/meta-data",
        )

    # Active goal limit enforced
    g1 = await rt.create_goal(project_id="goal-proj", name="Active 1", interval_seconds=60)
    g2 = await rt.create_goal(project_id="goal-proj", name="Active 2", interval_seconds=60)
    with pytest.raises(ValueError, match="Active watch goal limit"):
        await rt.create_goal(project_id="goal-proj", name="Active 3", interval_seconds=60)
    # Clean up
    await rt.update_status(g1["id"], "cancel")
    await rt.update_status(g2["id"], "cancel")


@pytest.mark.asyncio
async def test_goal_watch_hmac_alert_dedup_cooldown_and_readonly_invariant(webhook_receiver, monkeypatch):
    await init_db()
    base_url, received = webhook_receiver
    rt = GoalRuntime()

    monkeypatch.setattr(settings, "WEBHOOK_URL", None)
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "top-secret-hmac-key")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)

    # Strictly read-only ironclad check: ExecutionLifecycle.run & submit must NEVER be called.
    run_spy = AsyncMock(side_effect=AssertionError("GoalRuntime must never trigger ExecutionLifecycle.run"))
    submit_spy = AsyncMock(side_effect=AssertionError("GoalRuntime must never trigger execution_lifecycle.submit"))
    monkeypatch.setattr(ExecutionLifecycle, "run", run_spy)
    monkeypatch.setattr(execution_lifecycle, "submit", submit_spy)

    secret_cb = f"{base_url}/hooks/alert?token=super-secret-callback-token"
    goal = await rt.create_goal(
        project_id="goal-proj-watch",
        name="Checkout Regression Watch",
        goal_type="watch_project",
        interval_seconds=60,
        max_runs=4,
        cooldown_seconds=1800,
        deterministic_only=True,
        callback_url=secret_cb,
    )
    assert goal["callback_host"] == "127.0.0.1"
    assert goal["has_callback"] is True
    assert "super-secret-callback-token" not in json.dumps(goal)
    assert "callback_url_internal" not in goal

    # Seed regression execution #1
    t0 = utc_now_naive() - timedelta(minutes=2)
    _seed_execution("exec-reg-1", project_id="goal-proj-watch", end_time=t0, p95=950.0)

    async def fake_investigate(self, execution_id: str, *, deterministic_only: bool = False, persist_hypotheses: bool = True, **kwargs):
        assert deterministic_only is True
        assert persist_hypotheses is True
        return WatchdogReport(
            execution_id=execution_id,
            project_id="goal-proj-watch",
            test_plan_id="plan-1",
            mode="deterministic",
            gate_status="fail",
            gate_reasons=["P95 regression exceeded threshold"],
            summary_metrics={"total_requests": 100, "p95_response_time": 950.0, "error_rate": 0.0},
            regression_findings=[{"metric": "p95", "delta_pct": 85.0}],
            narrative=f"Execution `{execution_id}` gate=fail.",
        )

    monkeypatch.setattr(WatchdogAgent, "investigate", fake_investigate)

    # 1. First tick detects exec-reg-1 regression and sends HMAC-signed goal.alert
    processed = await rt.tick_once()
    assert processed >= 1
    assert len(received) == 1
    evt = received[0]
    assert evt["headers"]["x-jmeter-agent-event"] == "goal.alert"
    ts = evt["headers"]["x-jmeter-agent-timestamp"]
    sig = evt["headers"]["x-jmeter-agent-signature"]
    expected_sig = "sha256=" + hmac.new(
        b"top-secret-hmac-key",
        ts.encode("ascii") + b"." + evt["raw_body"],
        hashlib.sha256,
    ).hexdigest()
    assert hmac.compare_digest(sig, expected_sig)
    assert evt["body"]["event"] == "goal.alert"
    assert evt["body"]["execution_id"] == "exec-reg-1"
    assert "super-secret-callback-token" not in evt["raw_body"].decode("utf-8")

    # 2. Watermark dedup: running again with no new execution -> noop (no duplicate alert)
    res_noop = await rt.run_goal_once(goal["id"], force=False)
    assert res_noop["run"]["status"] == "noop"
    assert res_noop["goal"]["runs_completed"] == 1
    assert len(received) == 1

    # 3. Forced re-check of the SAME execution within cooldown suppresses duplicate alert
    res_cd = await rt.run_goal_once(goal["id"], force=True)
    assert res_cd["run"]["status"] == "ok"
    assert res_cd["run"]["summary"]["cooldown_suppressed"] is True
    assert res_cd["goal"]["runs_completed"] == 2
    assert len(received) == 1

    # 4. New regression execution #2 with SAME fingerprint within cooldown is SUPPRESSED
    _seed_execution("exec-reg-2", project_id="goal-proj-watch", end_time=t0 + timedelta(minutes=1), p95=1200.0)
    res_same_fp = await rt.run_goal_once(goal["id"], force=False)
    assert res_same_fp["run"]["status"] == "ok"
    assert res_same_fp["run"]["summary"]["cooldown_suppressed"] is True
    assert res_same_fp["run"]["execution_id"] == "exec-reg-2"
    assert res_same_fp["goal"]["runs_completed"] == 3
    assert len(received) == 1

    # 5. New regression execution #3 with DIFFERENT fingerprint breaks through cooldown and hits max_runs=4 -> completed
    async def fake_investigate_new_fp(self, execution_id: str, *, deterministic_only: bool = False, persist_hypotheses: bool = True, **kwargs):
        return WatchdogReport(
            execution_id=execution_id,
            project_id="goal-proj-watch",
            test_plan_id="plan-1",
            mode="deterministic",
            gate_status="fail",
            gate_reasons=["Error rate spike exceeded threshold"],
            summary_metrics={"total_requests": 100, "p95_response_time": 1200.0, "error_rate": 15.0},
            regression_findings=[{"kind": "requirement_failure", "metric": "error_rate", "delta_pct": 100.0}],
            narrative=f"Execution `{execution_id}` error_rate regression.",
        )

    monkeypatch.setattr(WatchdogAgent, "investigate", fake_investigate_new_fp)
    _seed_execution("exec-reg-3", project_id="goal-proj-watch", end_time=t0 + timedelta(minutes=2), p95=1200.0)
    res_new = await rt.run_goal_once(goal["id"], force=False)
    assert res_new["run"]["status"] == "alerted"
    assert res_new["run"]["execution_id"] == "exec-reg-3"
    assert res_new["goal"]["runs_completed"] == 4
    assert res_new["goal"]["status"] == "completed"
    assert [e["headers"]["x-jmeter-agent-event"] for e in received] == [
        "goal.alert",
        "goal.alert",
        "goal.completed",
    ]

    # Confirm strictly read-only invariant
    assert run_spy.await_count == 0
    assert submit_spy.await_count == 0


@pytest.mark.asyncio
async def test_goal_restart_recovery_and_consecutive_failure_pause(monkeypatch):
    await init_db()
    rt = GoalRuntime()
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)

    goal = await rt.create_goal(
        project_id="goal-proj-recover",
        name="Crash Resume Watch",
        interval_seconds=60,
    )
    gid = goal["id"]

    # Simulate a process crash mid-run: leave a "running" log and a persisted checkpoint in SQLite.
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(WatchGoalModel, gid)
        assert row is not None
        row.checkpoint_json = {"last_seen_execution_id": "exec-prev", "last_gate_status": "pass"}
        row.next_run_at = None
        session.add(
            GoalRunLogModel(
                id="grun-crashed-1",
                goal_id=gid,
                execution_id=None,
                status="running",
                started_at=utc_now_naive() - timedelta(minutes=3),
            )
        )
        await session.commit()

    rec = await rt.recover_interrupted()
    assert rec["interrupted_runs"] >= 1
    assert rec["active_goals"] >= 1

    runs = await rt.list_goal_runs(gid)
    crashed = next(r for r in runs if r["id"] == "grun-crashed-1")
    assert crashed["status"] == "interrupted"
    assert crashed["finished_at"] is not None

    recovered_goal = await rt.get_goal(gid)
    assert recovered_goal is not None
    assert recovered_goal["checkpoint"]["last_seen_execution_id"] == "exec-prev"
    assert recovered_goal["next_run_at"] is not None

    # Consecutive failures auto-pause after MAX_CONSECUTIVE_FAILURES
    _seed_execution("exec-boom", project_id="goal-proj-recover")

    async def boom_investigate(self, *args, **kwargs):
        raise RuntimeError("simulated watchdog failure")

    monkeypatch.setattr(WatchdogAgent, "investigate", boom_investigate)
    last_res = None
    for _ in range(MAX_CONSECUTIVE_FAILURES):
        last_res = await rt.run_goal_once(gid, force=True)
    assert last_res is not None
    assert last_res["goal"]["consecutive_failures"] == MAX_CONSECUTIVE_FAILURES
    assert last_res["goal"]["status"] == "paused"

    # Resume resets consecutive_failures and restores active status
    resumed = await rt.update_status(gid, "resume")
    assert resumed["status"] == "active"
    assert resumed["consecutive_failures"] == 0
    await rt.update_status(gid, "cancel")


@pytest.mark.asyncio
async def test_goal_http_routes_headless_auth_and_zero_callback_echo(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["testserver", "localhost", "127.0.0.1"])
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-reader-token"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "approval-admin-token")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)

    mcp_headers = {"Authorization": "Bearer mcp-reader-token"}
    admin_headers = {"Authorization": "Bearer approval-admin-token"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # 1. MCP token is forbidden from creating a watch goal (403 privileged_token_required)
        r_deny = await client.post(
            "/api/v1/goals",
            headers=mcp_headers,
            json={"project_id": "goal-http", "name": "Denied", "interval_seconds": 60},
        )
        assert r_deny.status_code == 403
        assert r_deny.json().get("code") == "privileged_token_required"

        # 2. Approval token creates a watch goal with tokenized callback_url; zero echo verified
        secret_url = "http://127.0.0.1:9999/hook?api_key=never-echo-me"
        r_create = await client.post(
            "/api/v1/goals",
            headers=admin_headers,
            json={
                "project_id": "goal-http",
                "name": "Headless Watch",
                "interval_seconds": 60,
                "callback_url": secret_url,
            },
        )
        assert r_create.status_code == 200
        created = r_create.json()
        gid = created["id"]
        assert created["callback_host"] == "127.0.0.1"
        assert created["has_callback"] is True
        assert "never-echo-me" not in r_create.text
        assert "callback_url_internal" not in r_create.text

        # 3. MCP token can read GET /goals, GET /goals/{id}, GET /goals/{id}/runs (200)
        for path in ("/api/v1/goals", f"/api/v1/goals/{gid}", f"/api/v1/goals/{gid}/runs"):
            resp = await client.get(path, headers=mcp_headers)
            assert resp.status_code == 200, f"{path} failed: {resp.text}"
            assert "never-echo-me" not in resp.text
            assert "callback_url_internal" not in resp.text

        # 4. MCP token is blocked from POST lifecycle/run-now endpoints (403)
        for path in (
            f"/api/v1/goals/{gid}/pause",
            f"/api/v1/goals/{gid}/resume",
            f"/api/v1/goals/{gid}/cancel",
            f"/api/v1/goals/{gid}/run-now",
        ):
            resp = await client.post(path, headers=mcp_headers)
            assert resp.status_code == 403

        # 5. Approval token can pause & cancel cleanly
        r_pause = await client.post(f"/api/v1/goals/{gid}/pause", headers=admin_headers)
        assert r_pause.status_code == 200 and r_pause.json()["status"] == "paused"
        r_cancel = await client.post(f"/api/v1/goals/{gid}/cancel", headers=admin_headers)
        assert r_cancel.status_code == 200 and r_cancel.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_failed_alert_delivery_retries_per_destination_reuses_delivery_id_and_drains_after_max_runs(monkeypatch):
    await init_db()
    rt = GoalRuntime()
    monkeypatch.setattr(settings, "WEBHOOK_URL", "http://127.0.0.1:9998/global")
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "retry-secret")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)

    goal = await rt.create_goal(
        project_id="goal-proj-retry",
        name="Retry Alert Watch",
        interval_seconds=60,
        max_runs=1,
        callback_url="http://127.0.0.1:9999/hook",
    )
    gid = goal["id"]
    _seed_execution("exec-retry-1", project_id="goal-proj-retry", p95=999.0)

    investigate_calls = 0

    async def fake_investigate(self, execution_id: str, **kwargs):
        nonlocal investigate_calls
        investigate_calls += 1
        return WatchdogReport(
            execution_id=execution_id,
            project_id="goal-proj-retry",
            test_plan_id="plan-1",
            mode="deterministic",
            gate_status="fail",
            gate_reasons=["P95 spike"],
            summary_metrics={"total_requests": 100, "p95_response_time": 999.0},
            regression_findings=[{"metric": "p95", "delta_pct": 100.0}],
            narrative="Regression detected.",
        )

    monkeypatch.setattr(WatchdogAgent, "investigate", fake_investigate)

    from app.services import notifications as notif_mod

    # Attempt 1: global succeeds, callback fails -> pending_alerts retains ONLY 'callback'
    # Attempt 2: goal.completed fires
    # Attempt 3: drain retries ONLY 'callback' with the exact same delivery_id and succeeds
    recorded_calls: list[dict] = []

    async def fake_send_goal_event(event_type, payload, **kwargs):
        recorded_calls.append(
            {
                "event": event_type,
                "delivery_id": kwargs.get("delivery_id"),
                "only_destinations": kwargs.get("only_destinations"),
            }
        )
        if event_type == "goal.alert" and len([c for c in recorded_calls if c["event"] == "goal.alert"]) == 1:
            return {
                "delivered": False,
                "attempted": 2,
                "succeeded": 1,
                "delivery_id": kwargs.get("delivery_id"),
                "succeeded_destinations": ["global"],
                "failed_destinations": ["callback"],
            }
        return {
            "delivered": True,
            "attempted": 1,
            "succeeded": 1,
            "delivery_id": kwargs.get("delivery_id"),
            "succeeded_destinations": list(kwargs.get("only_destinations") or ["global", "callback"]),
            "failed_destinations": [],
        }

    monkeypatch.setattr(notif_mod, "send_goal_event", fake_send_goal_event)

    # First run hits max_runs=1 -> status='completed', yet keeps next_run_at so pending alert can drain
    res1 = await rt.run_goal_once(gid, force=False)
    assert res1["run"]["status"] == "alert_pending"
    assert res1["goal"]["status"] == "completed"
    assert res1["goal"]["runs_completed"] == 1
    assert res1["goal"]["next_run_at"] is not None
    cp1 = res1["goal"]["checkpoint"]
    assert cp1["pending_alerts_count"] == 1
    assert cp1["pending_alerts"][0]["failed_destinations"] == ["callback"]
    # Raw outbound payload is never exposed in serialized checkpoint
    assert "payload" not in cp1["pending_alerts"][0]
    assert investigate_calls == 1

    # Drain cycle on completed goal retries ONLY 'callback' with identical delivery_id, no re-investigation
    res2 = await rt.run_goal_once(gid, force=False)
    assert res2["run"]["status"] == "alerted"
    assert res2["run"]["summary"]["alert_retry"] is True
    assert res2["goal"]["status"] == "completed"
    assert res2["goal"]["runs_completed"] == 1
    assert res2["goal"]["next_run_at"] is None
    assert "pending_alerts" not in res2["goal"]["checkpoint"]
    assert investigate_calls == 1

    alert_calls = [c for c in recorded_calls if c["event"] == "goal.alert"]
    assert len(alert_calls) == 2
    assert alert_calls[0]["delivery_id"] == alert_calls[1]["delivery_id"]
    assert alert_calls[1]["only_destinations"] == ["callback"]


@pytest.mark.asyncio
async def test_persisted_newer_execution_beats_older_cached_execution():
    from app.models.db import ExecutionModel, ProjectModel, TestPlanModel

    await init_db()
    rt = GoalRuntime()
    t_old = utc_now_naive() - timedelta(minutes=10)
    t_new = utc_now_naive() - timedelta(minutes=1)

    # Older execution only in memory cache
    _seed_execution("exec-mem-old", project_id="goal-proj-merge", test_plan_id="plan-merge-1", end_time=t_old, p95=100.0)

    # Newer execution only in SQLite (with valid FK rows so later store.sync_from_dbstore() stays valid)
    factory = get_session_factory()
    async with factory() as session:
        if await session.get(ProjectModel, "goal-proj-merge") is None:
            session.add(ProjectModel(id="goal-proj-merge", name="Merge Project"))
            await session.flush()
        if await session.get(TestPlanModel, "plan-merge-1") is None:
            session.add(
                TestPlanModel(
                    id="plan-merge-1",
                    project_id="goal-proj-merge",
                    name="Merge Plan",
                    jmx_path="plan.jmx",
                )
            )
            await session.flush()
        if await session.get(ExecutionModel, "exec-db-new") is None:
            session.add(
                ExecutionModel(
                    id="exec-db-new",
                    project_id="goal-proj-merge",
                    test_plan_id="plan-merge-1",
                    status=TestExecutionStatus.COMPLETED.value,
                    start_time=t_new - timedelta(seconds=10),
                    end_time=t_new,
                    jmx_path="plan.jmx",
                    report_dir="",
                    summary_data={"total_requests": 50, "p95_response_time": 250.0},
                )
            )
        await session.commit()

    try:
        latest = await rt._find_latest_completed_execution_id("goal-proj-merge", None)
        assert latest == "exec-db-new"
    finally:
        store.executions.pop("exec-mem-old", None)
        async with factory() as session:
            row = await session.get(ExecutionModel, "exec-db-new")
            if row is not None:
                await session.delete(row)
                await session.commit()


@pytest.mark.asyncio
async def test_auto_pause_emits_goal_failed_and_cancel_tool_envelope(webhook_receiver, monkeypatch):
    from app.services.ai.agent.tools.goal import update_watch_goal_status

    await init_db()
    base_url, received = webhook_receiver
    rt = GoalRuntime()
    monkeypatch.setattr(settings, "WEBHOOK_URL", None)
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "fail-secret")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 60)

    goal = await rt.create_goal(
        project_id="goal-proj-fail-hook",
        name="Fail Hook Watch",
        interval_seconds=60,
        callback_url=f"{base_url}/hooks/fail",
    )
    gid = goal["id"]
    _seed_execution("exec-fail-hook", project_id="goal-proj-fail-hook")

    async def boom_investigate(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(WatchdogAgent, "investigate", boom_investigate)
    for _ in range(MAX_CONSECUTIVE_FAILURES):
        await rt.run_goal_once(gid, force=True)

    assert len(received) == 1
    assert received[0]["headers"]["x-jmeter-agent-event"] == "goal.failed"
    assert received[0]["body"]["status"] == "paused"

    # Cancel via MCP tool wrapper returns {"goal": {"status": "cancelled", ...}} so ToolRegistry sees success
    res = await update_watch_goal_status(gid, "cancel")
    assert "goal" in res
    assert res["goal"]["status"] == "cancelled"
    assert "status" not in res


@pytest.mark.asyncio
async def test_send_goal_event_real_destination_filtering_equal_urls_and_delivery_id(monkeypatch):
    from app.services import notifications as notif_mod

    monkeypatch.setattr(settings, "WEBHOOK_URL", "http://127.0.0.1:9991/global")
    delivered_urls: list[str] = []

    async def fake_deliver_payload(url, event, payload, *, subject_id, validate_ssrf=False):
        delivered_urls.append(url)
        return url.endswith("/global")

    monkeypatch.setattr(notif_mod, "_deliver_payload", fake_deliver_payload)

    # 1. Mixed success: global succeeds, callback fails; delivery_id preserved unchanged
    res_mixed = await notif_mod.send_goal_event(
        "goal.alert",
        {"goal_id": "goal-1"},
        callback_url="http://127.0.0.1:9992/cb",
        delivery_id="fixed-delivery-id-123",
    )
    assert res_mixed["delivered"] is False
    assert res_mixed["delivery_id"] == "fixed-delivery-id-123"
    assert res_mixed["succeeded_destinations"] == ["global"]
    assert res_mixed["failed_destinations"] == ["callback"]
    assert delivered_urls == ["http://127.0.0.1:9991/global", "http://127.0.0.1:9992/cb"]

    # 2. Callback-only retry sends only to callback URL
    delivered_urls.clear()
    res_cb_only = await notif_mod.send_goal_event(
        "goal.alert",
        {"goal_id": "goal-1"},
        callback_url="http://127.0.0.1:9992/cb",
        delivery_id="fixed-delivery-id-123",
        only_destinations=["callback"],
    )
    assert delivered_urls == ["http://127.0.0.1:9992/cb"]
    assert res_cb_only["failed_destinations"] == ["callback"]

    # 3. Equal global & callback URL sends once but preserves both destination keys
    delivered_urls.clear()
    res_eq = await notif_mod.send_goal_event(
        "goal.alert",
        {"goal_id": "goal-1"},
        callback_url="http://127.0.0.1:9991/global",
        delivery_id="fixed-delivery-id-456",
    )
    assert delivered_urls == ["http://127.0.0.1:9991/global"]
    assert res_eq["delivered"] is True
    assert res_eq["succeeded_destinations"] == ["global", "callback"]
    assert res_eq["failed_destinations"] == []
