"""Regression tests for PR-P1: P0 security, SQLite concurrency, and GoalRuntime guards."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import func, select, text

from app.core.config import settings, validate_deployment_security
from app.main import app as fastapi_app
from app.models.db import GoalRunLogModel, get_engine, get_session_factory, init_db
from app.models.schemas import (
    DetailedTestSummary,
    EnvironmentConfig,
    ProjectEnvironments,
    ProjectInfo,
    SECRET_MASK,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services import notifications
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.confirmations import confirmations
from app.services.db_store import db_store
from app.services.execution_lifecycle import (
    ExecutionLifecycle,
    ProductionRunNeedsConfirmation,
    persist_execution,
    persist_project,
)
from app.services.goal_runtime import GoalRuntime
from app.services.mcp_server import MCPServer
from app.services.policy import PolicyConfig, PolicyEvaluator
from app.services.storage import ExecutionCache, store


@pytest.mark.asyncio
async def test_mcp_resource_projects_masks_secret_keys():
    await init_db()
    secret_val = "sk-LIVE-SUPER-SECRET-PROJECT-ENV-KEY-999"
    env_profile = EnvironmentConfig(
        id="env-sec-1",
        name="Staging Secret Env",
        kind="staging",
        base_url="https://staging.example.com",
        headers={"Authorization": f"Bearer {secret_val}"},
        variables={"api_token": secret_val},
        secret_keys=["Authorization", "api_token"],
    )
    project = ProjectInfo(
        id="proj-mcp-secret-test",
        name="Secret Mask Project",
        environments=ProjectEnvironments(active_id="env-sec-1", environments=[env_profile]),
    )
    await persist_project(project, create=True)

    server = MCPServer()
    res = await server._handle_resources_read({"uri": "resource://projects"})
    raw_text = res["contents"][0]["text"]
    assert secret_val not in raw_text
    assert SECRET_MASK in raw_text


def test_policy_distributed_multiplies_threads_and_enforces_max_engines(tmp_path, monkeypatch):
    jmx_dir = Path(settings.TEST_PLANS_DIR)
    jmx_dir.mkdir(parents=True, exist_ok=True)
    jmx_path = jmx_dir / "dist_200.jmx"
    jmx_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan testname="Dist Plan"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">200</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">60</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController">
          <stringProp name="LoopController.loops">1</stringProp>
        </elementProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy testname="Req" enabled="true">
          <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>""",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "JMETER_DISTRIBUTED_MAX_ENGINES", 3)
    policy = PolicyConfig(
        allowed_hosts=["staging.example.com", "worker1", "worker2", "worker3", "worker4"],
        denied_hosts=[],
        max_threads=500,
        max_duration_seconds=300,
        auto_approve_tools=["execute_distributed"],
    )
    evaluator = PolicyEvaluator(policy)

    # 3 workers * 200 threads = 600 > max_threads=500 -> require_approval
    d_budget = evaluator.evaluate(
        "execute_distributed",
        {"jmx_path": str(jmx_path), "remote_engines": "worker1:1099,worker2:1099,worker3:1099"},
    )
    assert d_budget.action == "require_approval"
    assert d_budget.matched_rule == "threads_exceed_budget"
    assert "600" in d_budget.reason

    # 2 workers * 200 threads = 400 <= 500 -> auto_approve
    d_ok = evaluator.evaluate(
        "execute_distributed",
        {"jmx_path": str(jmx_path), "remote_engines": "worker1:1099,worker2:1099"},
    )
    assert d_ok.action == "auto_approve"

    # 4 workers > JMETER_DISTRIBUTED_MAX_ENGINES (3) -> deny
    d_too_many = evaluator.evaluate(
        "execute_distributed",
        {"jmx_path": str(jmx_path), "remote_engines": "worker1:1099,worker2:1099,worker3:1099,worker4:1099"},
    )
    assert d_too_many.action == "deny"
    assert d_too_many.matched_rule == "distributed_engines_exceed_limit"


def test_policy_capacity_search_checks_start_threads():
    policy = PolicyConfig(
        allowed_hosts=["staging.example.com"],
        denied_hosts=[],
        max_threads=500,
        max_duration_seconds=300,
        auto_approve_tools=["start_capacity_search"],
    )
    evaluator = PolicyEvaluator(policy)
    decision = evaluator.evaluate(
        "start_capacity_search",
        {
            "target_url": "https://staging.example.com/api",
            "start_threads": 600,
            "step_threads": 50,
            "duration_seconds": 30,
        },
    )
    assert decision.action == "require_approval"
    assert decision.matched_rule == "threads_exceed_budget"


@pytest.mark.asyncio
async def test_native_workload_production_guard_and_runtime_allowed_hosts(tmp_path, monkeypatch):
    await init_db()
    prod_env = EnvironmentConfig(
        id="env-prod-native",
        name="Prod Native",
        kind="production",
        base_url="https://prod-gateway.example.com",
        max_threads=100,
    )
    proj = ProjectInfo(
        id="proj-native-prod",
        name="Prod Native Project",
        environments=ProjectEnvironments(active_id="env-prod-native", environments=[prod_env]),
    )
    await persist_project(proj, create=True)

    lc = ExecutionLifecycle()
    spec = {
        "workload_kind": "llm_sse",
        "protocol": "openai_sse",
        "target_url": "https://staging.example.com/v1/chat/completions",
        "model": "demo",
        "prompts": ["hi"],
        "concurrency": 2,
        "duration_seconds": 5,
    }

    # Without confirm_production=True -> raises ProductionRunNeedsConfirmation
    with pytest.raises(ProductionRunNeedsConfirmation):
        await lc.prepare_native_workload(spec, project_id="proj-native-prod", execution_id="exec-native-prod-deny")

    # With confirm_production=True -> succeeds prepare, then runtime policy blocks non-allowed runtime_target_url
    policy_file = tmp_path / "strict_policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - staging.example.com\ndenied_hosts:\n  - '*.prod.*'\nauto_approve_tools: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    exe = await lc.prepare_native_workload(
        spec,
        project_id="proj-native-prod",
        execution_id="exec-native-runtime-allow",
        runtime_target_url="https://unlisted.other.com/v1/chat/completions",
        confirm_production=True,
    )
    with pytest.raises(ValueError, match="allowed_hosts"):
        await lc.run(exe.id)


@pytest.mark.asyncio
async def test_headless_approval_vs_admin_token_isolation_and_warning(monkeypatch, caplog):
    await init_db()
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-tok-p1"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost", "127.0.0.1"])

    # Warning emitted when neither approval nor admin token is configured
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", [])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", [])
    with caplog.at_level("WARNING"):
        validate_deployment_security()
    assert any("without APPROVAL_API_TOKENS" in rec.message for rec in caplog.records)

    # Split tokens: APPROVAL_API_TOKENS can decide approvals, but CANNOT hit admin routes
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", ["appr-only-tok"])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-only-tok"])
    validate_deployment_security()

    ticket_id = await confirmations._create_ticket(
        tool_name="run_llm_benchmark",
        arguments={"project_id": "default", "concurrency": 10},
        details=None,
        reason="test split",
        ttl_seconds=3600,
    )
    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            appr_hdr = {"Authorization": "Bearer appr-only-tok"}
            admin_hdr = {"Authorization": "Bearer admin-only-tok"}

            # Approval token can approve ticket
            r_appr = await client.post(
                f"/api/v1/approvals/{ticket_id}/decide",
                headers=appr_hdr,
                json={"approved": True, "decided_by": "reviewer"},
            )
            assert r_appr.status_code == 200

            # Approval token is FORBIDDEN on admin route (POST /api/v1/projects)
            r_admin_denied = await client.post(
                "/api/v1/projects",
                headers=appr_hdr,
                json={"name": "Should Fail"},
            )
            assert r_admin_denied.status_code == 403

            # Admin token succeeds on admin route
            r_admin_ok = await client.post(
                "/api/v1/projects",
                headers=admin_hdr,
                json={"name": "Admin Created Project"},
            )
            assert r_admin_ok.status_code in (200, 201), r_admin_ok.text
    finally:
        try:
            await confirmations.decide_ticket(ticket_id, approved=False, decided_by="cleanup")
        except Exception:
            pass


@pytest.mark.asyncio
async def test_sqlite_pragmas_concurrent_writes_and_async_get_execution_full():
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        bt = (await session.execute(text("PRAGMA busy_timeout"))).scalar()
        sync_mode = (await session.execute(text("PRAGMA synchronous"))).scalar()
        assert bt == 30000
        assert sync_mode == 1  # NORMAL

    await persist_project(ProjectInfo(id="p1-conc-proj", name="P1 Conc Project"), create=True)
    await db_store.create_test_plan({
        "id": "plan-p1-conc", "project_id": "p1-conc-proj", "name": "Conc Plan",
        "description": "", "jmx_path": "p.jmx", "test_config": {"test_type": "baseline"},
    })

    # Concurrent async writes succeed without SQLITE_BUSY
    async def _write_exec(idx: int):
        eid = f"p1-conc-exec-{idx}"
        exe = TestExecutionInfo(
            id=eid,
            project_id="p1-conc-proj",
            test_plan_id="plan-p1-conc",
            status=TestExecutionStatus.COMPLETED,
            jmx_path="p.jmx",
            report_dir="r",
            log_path="l.log",
            summary=DetailedTestSummary(
                total_requests=10 + idx,
                avg_response_time=50.0,
                min_response_time=10.0,
                max_response_time=100.0,
                error_rate=0.0,
                throughput=20.0,
                received_bytes_per_sec=100.0,
                sent_bytes_per_sec=50.0,
                percentiles={"p50": 45.0, "p95": 90.0, "p99": 99.0},
            ),
        )
        await persist_execution(exe, create=True)
        return eid

    ids = await asyncio.gather(*(_write_exec(i) for i in range(8)))
    assert len(ids) == 8

    # Evict from a tiny ExecutionCache and verify get_execution_full reloads asynchronously without sync loader
    sync_calls = []

    def _forbid_sync_loader(eid: str):
        sync_calls.append(eid)
        raise AssertionError("get_execution_full must not invoke blocking sync loader")

    tiny_cache = ExecutionCache(_forbid_sync_loader, hot_limit=2)
    for eid in ids[:4]:
        row = await db_store.get_execution(eid)
        tiny_cache.put(eid, store._execution_value(row), persisted=True)

    orig_cache = store._executions
    store._executions = tiny_cache
    try:
        evicted_id = ids[0]
        assert tiny_cache.peek_hot(evicted_id) is None
        loaded = await store.get_execution_full(evicted_id)
        assert loaded is not None
        assert loaded.id == evicted_id
        assert loaded.detail_loaded is True
        assert sync_calls == []
    finally:
        store._executions = orig_cache


@pytest.mark.asyncio
async def test_watchdog_unconfigured_and_goal_noop_writes_zero_run_logs(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)

    # Seed execution for a project with NO baseline and NO performance requirements
    exec_id = "p1-unconfigured-exec"
    now = datetime(2026, 12, 7, 10, 0, 0)
    exe = TestExecutionInfo(
        id=exec_id,
        project_id="proj-unconfigured-p1",
        test_plan_id="plan-p1-unconf",
        status=TestExecutionStatus.COMPLETED,
        jmx_path="u.jmx",
        report_dir="r",
        log_path="l.log",
        start_time=now - timedelta(seconds=5),
        end_time=now,
        summary=DetailedTestSummary(
            total_requests=20,
            avg_response_time=40.0,
            min_response_time=10.0,
            max_response_time=80.0,
            error_rate=0.0,
            throughput=10.0,
            received_bytes_per_sec=100.0,
            sent_bytes_per_sec=50.0,
            percentiles={"p50": 35.0, "p95": 70.0, "p99": 78.0},
        ),
    )
    monkeypatch.setitem(store.executions, exec_id, exe)

    report = await WatchdogAgent().investigate(exec_id, deterministic_only=True, persist_hypotheses=False)
    assert report.gate_status == "unconfigured"

    rt = GoalRuntime()
    goal = await rt.create_goal(
        name="Unconfigured Noop Watch",
        project_id="proj-unconfigured-p1",
        interval_seconds=10,
    )
    try:
        # First run inspects exec_id -> unconfigured (NOT fail/error, no alert)
        r1 = await rt.run_goal_once(goal["id"], force=False)
        assert r1["run"]["gate_status"] == "unconfigured"
        assert r1["run"]["status"] == "ok"

        # Count goal_run_logs before idle noop polls
        factory = get_session_factory()
        async with factory() as session:
            before_count = (
                await session.execute(
                    select(func.count()).select_from(GoalRunLogModel).where(GoalRunLogModel.goal_id == goal["id"])
                )
            ).scalar()

        # 3 idle noop polls must NOT insert any new rows into goal_run_logs
        for _ in range(3):
            rn = await rt.run_goal_once(goal["id"], force=False)
            assert rn["run"]["status"] == "noop"

        async with factory() as session:
            after_count = (
                await session.execute(
                    select(func.count()).select_from(GoalRunLogModel).where(GoalRunLogModel.goal_id == goal["id"])
                )
            ).scalar()
        assert after_count == before_count == 1
    finally:
        await rt.update_status(goal["id"], "cancel")


def test_notifications_pinned_transport_fail_closed():
    class _BrokenTransport:
        _pool = object()  # missing _network_backend

    with patch.object(notifications.httpx, "AsyncHTTPTransport", return_value=_BrokenTransport()):
        with pytest.raises(RuntimeError, match="SSRF DNS pinning unavailable"):
            notifications._build_pinned_transport("hooks.example.com", ("93.184.216.34",))


@pytest.mark.asyncio
async def test_mcp_resource_projects_masks_legacy_environment_secrets():
    from app.models.schemas import ProjectEnvironment

    await init_db()
    legacy_secret = "sk-LEGACY-ENV-SECRET-VALUE-777"
    project = ProjectInfo(
        id="proj-legacy-secret-test",
        name="Legacy Secret Project",
        environment=ProjectEnvironment(
            base_url="https://staging.example.com",
            headers={"Authorization": f"Bearer {legacy_secret}", "X-Tenant": "acme"},
            variables={"api_token": legacy_secret, "apiToken": legacy_secret, "clientSecret": legacy_secret, "region": "us-west", "MAX_TOKENS": "256", "maxTokens": "128"},
        ),
    )
    await persist_project(project, create=True)

    server = MCPServer()
    res = await server._handle_resources_read({"uri": "resource://projects"})
    raw_text = res["contents"][0]["text"]
    assert legacy_secret not in raw_text
    parsed = json.loads(raw_text)
    proj_row = next(p for p in parsed["projects"] if p["id"] == "proj-legacy-secret-test")
    assert proj_row["environment"]["headers"]["Authorization"] == SECRET_MASK
    assert proj_row["environment"]["headers"]["X-Tenant"] == "acme"
    assert proj_row["environment"]["variables"]["api_token"] == SECRET_MASK
    assert proj_row["environment"]["variables"]["region"] == "us-west"
    assert proj_row["environment"]["variables"]["MAX_TOKENS"] == "256"
    assert proj_row["environment"]["variables"]["maxTokens"] == "128"
    assert proj_row["environment"]["variables"]["apiToken"] == SECRET_MASK
    assert proj_row["environment"]["variables"]["clientSecret"] == SECRET_MASK


@pytest.mark.asyncio
async def test_legacy_approval_token_disabled_on_split_and_approval_token_blocked_from_mcp(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-only-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "legacy-old-tok")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", ["appr-split-tok"])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-split-tok"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost", "127.0.0.1"])
    validate_deployment_security()

    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        # Legacy APPROVAL_API_TOKEN is rejected (401) once APPROVAL_API_TOKENS is set,
        # and the body names the variable to use instead of a generic bearer failure.
        r_legacy = await client.get(
            "/api/v1/approvals",
            headers={"Authorization": "Bearer legacy-old-tok"},
        )
        assert r_legacy.status_code == 401
        assert r_legacy.json()["code"] == "legacy_approval_token_ignored"
        assert "APPROVAL_API_TOKENS" in r_legacy.json()["detail"]

        # Approval-only token is blocked (403) from executing MCP tools on /api/v1/mcp
        r_mcp = await client.post(
            "/api/v1/mcp",
            headers={"Authorization": "Bearer appr-split-tok"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_mcp.status_code == 403


@pytest.mark.asyncio
async def test_legacy_approval_token_decides_when_only_admin_list_is_set(monkeypatch, caplog):
    """ADMIN_API_TOKENS must not silently drop the single approval token .env.example recommends.

    The legacy value stays approval-only: it cannot call admin routes, and MCP tokens still cannot decide.
    """
    await init_db()
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-only-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "legacy-approval-tok")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", [])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-only-tok"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost", "127.0.0.1"])
    with caplog.at_level("WARNING"):
        validate_deployment_security()
    assert not any("APPROVAL_API_TOKEN is ignored" in rec.message for rec in caplog.records)

    ticket_id = await confirmations._create_ticket(
        tool_name="update_project_env",
        arguments={"project_id": "default"},
        details=None,
        reason="admin list must not drop legacy approval",
        ttl_seconds=3600,
    )
    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            decided = await client.post(
                f"/api/v1/approvals/{ticket_id}/decide",
                headers={"Authorization": "Bearer legacy-approval-tok"},
                json={"approved": False, "decided_by": "reviewer"},
            )
            assert decided.status_code == 200, decided.text

            mcp_decide = await client.post(
                "/api/v1/approvals/some-other-ticket/decide",
                headers={"Authorization": "Bearer mcp-only-tok"},
                json={"approved": True},
            )
            assert mcp_decide.status_code == 403
            assert mcp_decide.json()["code"] == "privileged_token_required"

            legacy_admin = await client.post(
                "/api/v1/projects",
                headers={"Authorization": "Bearer legacy-approval-tok"},
                json={"name": "Legacy Must Not Create"},
            )
            assert legacy_admin.status_code == 403

            model_denied = await client.post(
                "/api/v1/ai/model-configs",
                headers={"Authorization": "Bearer mcp-only-tok"},
                json={"id": "qwen", "name": "Qwen", "model": "qwen-plus"},
            )
            assert model_denied.status_code == 403
            body = model_denied.json()
            assert body["code"] == "privileged_token_required"
            assert "ADMIN_API_TOKENS" in body["detail"]
            assert "AI_MODEL_ID" in body["detail"]

            analysis_denied = await client.post(
                "/api/v1/executions/exec-1/analysis",
                headers={"Authorization": "Bearer mcp-only-tok"},
            )
            assert analysis_denied.status_code == 403
            assert "ADMIN_API_TOKENS" in analysis_denied.json()["detail"]
    finally:
        try:
            await confirmations.decide_ticket(ticket_id, approved=False, decided_by="cleanup")
        except Exception:
            pass


def test_legacy_approval_overlapping_mcp_is_rejected_when_admin_list_is_set(monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["shared-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "shared-tok")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", [])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-only-tok"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost"])
    with pytest.raises(RuntimeError, match="must not overlap"):
        validate_deployment_security()


def test_same_legacy_value_in_approval_list_is_not_reported_as_ignored(monkeypatch, caplog):
    """scripts/init_env.py writes one approval secret to both variables."""
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-only-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "same-approval-tok")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", ["same-approval-tok"])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-split-tok"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost"])
    with caplog.at_level("WARNING"):
        validate_deployment_security()
    assert not any("APPROVAL_API_TOKEN is ignored" in rec.message for rec in caplog.records)


def test_ignored_legacy_approval_token_warns_at_startup(monkeypatch, caplog):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-only-tok"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "legacy-old-tok")
    monkeypatch.setattr(settings, "APPROVAL_API_TOKENS", ["appr-split-tok"])
    monkeypatch.setattr(settings, "ADMIN_API_TOKENS", ["admin-split-tok"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost"])
    with caplog.at_level("WARNING"):
        validate_deployment_security()
    assert any("APPROVAL_API_TOKEN is ignored because APPROVAL_API_TOKENS is set" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_send_goal_event_contains_pinned_transport_runtime_error(monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_URL", "https://global.example.com/hook")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["cb.example.com"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", False)

    class _BrokenTransport:
        _pool = object()

    delivered_global = []

    async def fake_post(client, url, body, headers, *, max_bytes=200):
        delivered_global.append(url)
        return 200, "ok"

    monkeypatch.setattr(notifications, "_post", fake_post)
    monkeypatch.setattr(
        notifications,
        "resolve_and_validate_callback_url",
        lambda url, require_whitelist=True: (url, ("93.184.216.34",)),
    )
    with patch.object(notifications.httpx, "AsyncHTTPTransport", return_value=_BrokenTransport()):
        res = await notifications.send_goal_event(
            "goal.alert",
            {"goal_id": "goal-contain"},
            callback_url="https://cb.example.com/hook",
        )
    assert res["delivered"] is False
    assert res["succeeded_destinations"] == ["global"]
    assert res["failed_destinations"] == ["callback"]
    assert delivered_global == ["https://global.example.com/hook"]
