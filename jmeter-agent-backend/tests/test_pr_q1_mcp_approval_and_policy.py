"""PR-Q1 regression tests: MCP approval ticket interop, policy fixes, security & toolchain."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.schemas import (
    ProjectEnvironment,
    ProjectEnvironments,
    ProjectInfo,
    EnvironmentConfig,
    TestConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
    DetailedTestSummary,
)
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.confirmations import (
    ConfirmationManager,
    compute_request_hash,
    normalize_arguments_for_hash,
)
from app.services.mcp_server import MCPServer, SUPPORTED_PROTOCOL_VERSIONS
from app.services.policy import PolicyConfig, PolicyEvaluator, _matches_patterns
from app.services.storage import store


@pytest.mark.asyncio
async def test_mcp_tools_list_injects_approval_ticket_id_only_for_write_execute():
    server = MCPServer()
    server.register_all_agent_tools()
    resp = await server._handle_tools_list({})
    by_name = {t["name"]: t for t in resp["tools"]}

    for write_tool in ("execute_test", "run_llm_benchmark", "propose_hypothesis", "update_watch_goal_status"):
        props = by_name[write_tool]["inputSchema"]["properties"]
        assert "approval_ticket_id" in props
        assert props["approval_ticket_id"]["type"] == "string"
        assert "approval_ticket_id" not in (by_name[write_tool]["inputSchema"].get("required") or [])

    for read_tool in ("list_projects", "get_execution_status", "inspect_mcp_server"):
        props = by_name[read_tool]["inputSchema"].get("properties", {})
        assert "approval_ticket_id" not in props


def test_request_hash_normalizes_defaults_and_strips_approval_ticket_id():
    args_minimal = {
        "target_url": "https://api.example.com/v1/chat/completions",
        "model": "gpt-4o-mini",
        "duration_seconds": 10,
    }
    args_explicit = {
        **args_minimal,
        "protocol": "openai_sse",
        "concurrency": 2,
        "ramp_up_seconds": 0,
        "max_tokens": 128,
        "first_token_timeout_seconds": 15.0,
        "request_timeout_seconds": 60.0,
        "project_id": "default",
        "approval_ticket_id": "ticket-abc",
    }
    norm1 = normalize_arguments_for_hash("run_llm_benchmark", args_minimal)
    norm2 = normalize_arguments_for_hash("run_llm_benchmark", args_explicit)
    assert "approval_ticket_id" not in norm2
    assert norm1 == norm2

    h1 = compute_request_hash("run_llm_benchmark", args_minimal, env_fingerprint={"id": None, "kind": "none", "base_url": ""})
    h2 = compute_request_hash("run_llm_benchmark", args_explicit, env_fingerprint={"id": None, "kind": "none", "base_url": ""})
    assert h1 == h2


@pytest.mark.asyncio
async def test_mcp_approval_via_arguments_and_meta_with_expires_at(tmp_path, monkeypatch):
    from app.models.db import init_db
    await init_db()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - allowed.local\nauto_approve_tools: []\nticket_ttl_seconds: 600\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    called_with = []

    async def dummy_write(target_url: str, concurrency: int = 2) -> dict:
        called_with.append((target_url, concurrency))
        return {"ok": True, "target_url": target_url, "concurrency": concurrency}

    server = MCPServer()
    server.register_tool(
        name="dummy_write_tool",
        description="Dummy write tool",
        schema={
            "type": "object",
            "properties": {
                "target_url": {"type": "string"},
                "concurrency": {"type": "integer", "default": 2},
            },
            "required": ["target_url"],
        },
        handler=dummy_write,
        risk="write",
    )

    # 1. Invalid non-string approval_ticket_id rejected cleanly
    bad = await server._handle_tools_call({
        "name": "dummy_write_tool",
        "arguments": {"target_url": "https://external.example.com", "approval_ticket_id": 123},
    })
    assert bad["isError"] is True
    assert json.loads(bad["content"][0]["text"])["error_code"] == "invalid_arguments"

    # 2. First call triggers approval_required with expires_at
    first = await server._handle_tools_call({
        "name": "dummy_write_tool",
        "arguments": {"target_url": "https://external.example.com"},
    })
    assert first["isError"] is True
    payload = json.loads(first["content"][0]["text"])
    assert payload["error_code"] == "approval_required"
    ticket_id = payload["data"]["ticket_id"]
    assert payload["data"]["expires_at"]

    # 3. Approve ticket and retry via arguments.approval_ticket_id (not _meta)
    mgr = ConfirmationManager()
    await mgr.decide_ticket(ticket_id, approved=True)

    second = await server._handle_tools_call({
        "name": "dummy_write_tool",
        "arguments": {
            "target_url": "https://external.example.com",
            "approval_ticket_id": ticket_id,
        },
    })
    assert second["isError"] is False
    assert json.loads(second["content"][0]["text"])["ok"] is True
    assert called_with == [("https://external.example.com", 2)]


def test_policy_local_control_write_tools_auto_approve_without_hosts():
    cfg = PolicyConfig(
        allowed_hosts=["staging.local"],
        denied_hosts=["prod.api.com:443"],
        auto_approve_tools=[
            "propose_hypothesis",
            "save_experience",
            "cancel_execution",
            "create_watch_goal",
            "update_watch_goal_status",
            "execute_test",
        ],
    )
    evaluator = PolicyEvaluator(cfg)

    for tool_name in (
        "propose_hypothesis",
        "save_experience",
        "cancel_execution",
        "create_watch_goal",
        "update_watch_goal_status",
    ):
        decision = evaluator.evaluate(tool_name, {"execution_id": "exec-1"})
        assert decision.action == "auto_approve", f"{tool_name} was unexpectedly blocked: {decision}"

    # Traffic-bearing tool without hosts still fails closed
    exec_decision = evaluator.evaluate("execute_test", {})
    assert exec_decision.action == "require_approval"
    assert exec_decision.matched_rule == "host_not_whitelisted"

    # Port-stripping in _matches_patterns works for both allow and deny
    assert _matches_patterns("localhost", ["localhost:11434"])
    assert _matches_patterns("prod.api.com", ["prod.api.com:443"])
    assert _matches_patterns("127.0.0.1:8080", ["127.0.0.1:9090"])
    assert _matches_patterns("::1", ["[::1]:8080"])


def test_policy_inspects_native_workload_json_without_xml_false_positive(tmp_path):
    snap = tmp_path / "snapshot.workload.json"
    snap.write_text(
        json.dumps({
            "workload_kind": "llm_sse",
            "target_url": "https://staging.llm.local:8443/v1/chat/completions",
            "concurrency": 4,
            "duration_seconds": 30,
            "api_key_env": "BENCH_LLM_API_KEY",
        }),
        encoding="utf-8",
    )
    plan = TestPlanInfo(
        id="native-plan-q1",
        project_id="default",
        name="Native LLM Plan",
        jmx_path=str(snap),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="custom", concurrent_users=4, duration_seconds=30),
        endpoints_count=1,
    )
    store.set_test_plan(plan.id, plan)
    try:
        cfg = PolicyConfig(
            allowed_hosts=["staging.llm.local:8443"],
            denied_hosts=["prod.llm.local:443"],
            allowed_api_key_envs=["BENCH_LLM_API_KEY"],
            auto_approve_tools=["start_capacity_search"],
            max_threads=50,
            max_duration_seconds=3600,
            require_script_approval=True,
        )
        ev = PolicyEvaluator(cfg)
        decision = ev.evaluate(
            "start_capacity_search",
            {"plan_id": plan.id, "start_threads": 2, "max_threads": 8, "factor": 2.0},
        )
        assert decision.action == "auto_approve", f"Expected auto_approve, got {decision}"

        # Denied host in native workload JSON must produce hard deny (not unapproved_script)
        snap.write_text(
            json.dumps({
                "workload_kind": "llm_sse",
                "target_url": "https://prod.llm.local:443/v1/chat/completions",
                "concurrency": 2,
                "duration_seconds": 10,
            }),
            encoding="utf-8",
        )
        denied = ev.evaluate("start_capacity_search", {"plan_id": plan.id, "start_threads": 2, "max_threads": 4})
        assert denied.action == "deny"
        assert denied.matched_rule == "denied_host"
    finally:
        store.test_plans.pop(plan.id, None)


def test_experiments_native_host_check_runs_without_api_key_env_and_respects_ticket(tmp_path, monkeypatch):
    from app.services.experiments import _prepare_native_spec_and_headers

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - allowed.local\ndenied_hosts:\n  - blocked.prod.local:443\nallowed_api_key_envs: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    snap = tmp_path / "snapshot.workload.json"
    plan = TestPlanInfo(
        id="native-exp-q1",
        project_id="default",
        name="Native Plan",
        jmx_path=str(snap),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="custom", concurrent_users=2, duration_seconds=10),
        endpoints_count=1,
    )

    # 1. No api_key_env, host not in allowed_hosts -> rejected unless approved_by_ticket=True
    snap.write_text(
        json.dumps({"target_url": "https://external.llm.example/v1/chat/completions", "concurrency": 2, "duration_seconds": 10}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allowed_hosts"):
        _prepare_native_spec_and_headers(plan, 2, approved_by_ticket=False)

    # Approved by ticket -> bypasses allowed_hosts
    spec, _ = _prepare_native_spec_and_headers(plan, 2, approved_by_ticket=True)
    assert spec["concurrency"] == 2

    # 2. Denied host -> ALWAYS rejected even when approved_by_ticket=True
    snap.write_text(
        json.dumps({"target_url": "https://blocked.prod.local/v1/chat/completions", "concurrency": 2, "duration_seconds": 10}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="denied_hosts"):
        _prepare_native_spec_and_headers(plan, 2, approved_by_ticket=True)


def test_mcp_target_url_skip_host_allowlist_still_blocks_denied_and_metadata(tmp_path, monkeypatch):
    from app.services.mcp_benchmark import resolve_and_validate_mcp_target_url

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - allowed.local\ndenied_hosts:\n  - prod.mcp.local:443\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    with patch(
        "app.services.mcp_benchmark.resolve_and_validate_stream_target_url",
        return_value=("https://external.mcp.example/mcp", ("93.184.216.34",)),
    ):
        with pytest.raises(ValueError, match="allowed_hosts"):
            resolve_and_validate_mcp_target_url("https://external.mcp.example/mcp", skip_host_allowlist=False)
        cleaned, _ = resolve_and_validate_mcp_target_url("https://external.mcp.example/mcp", skip_host_allowlist=True)
        assert cleaned == "https://external.mcp.example/mcp"

    with patch(
        "app.services.mcp_benchmark.resolve_and_validate_stream_target_url",
        return_value=("https://prod.mcp.local/mcp", ("93.184.216.34",)),
    ):
        with pytest.raises(ValueError, match="denied by policy"):
            resolve_and_validate_mcp_target_url("https://prod.mcp.local/mcp", skip_host_allowlist=True)


@pytest.mark.asyncio
async def test_mcp_protocol_version_stateless_concurrency_and_timeout(monkeypatch):
    assert "2025-11-25" in SUPPORTED_PROTOCOL_VERSIONS

    server = MCPServer()

    async def slow_read(delay: float = 0.05) -> dict:
        await asyncio.sleep(delay)
        return {"done": True}

    server.register_tool(
        name="slow_read_tool",
        description="Sleeps briefly",
        schema={"type": "object", "properties": {"delay": {"type": "number"}}},
        handler=slow_read,
        risk="read",
    )

    # Stateless concurrent calls with identical JSON-RPC id=1 must NOT collide
    req_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "slow_read_tool", "arguments": {"delay": 0.05}},
    })
    r1, r2 = await asyncio.gather(
        server.handle_request(req_body, http_session=""),
        server.handle_request(req_body, http_session=""),
    )
    assert "result" in r1 and r1["result"]["isError"] is False
    assert "result" in r2 and r2["result"]["isError"] is False

    # Enforce timeout_seconds on Streamable-HTTP tool execution
    monkeypatch.setattr(settings, "AGENT_TOOL_TIMEOUT_SECONDS", 0.05)
    timeout_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "slow_read_tool", "arguments": {"delay": 0.5}},
    })
    r_to = await server.handle_request(timeout_body, http_session="sess-timeout")
    assert r_to["result"]["isError"] is True
    assert "timed out" in r_to["result"]["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_project_info_redaction_and_update_project_env_merge():
    from app.services.ai.agent.tools.project import get_project_info, update_project_env

    proj_id = "proj-q1-redact"
    proj = ProjectInfo(
        id=proj_id,
        name="Secret Project",
        environment=ProjectEnvironment(
            base_url="https://api.example.com",
            headers={"Authorization": "Bearer super-secret", "X-App": "v1"},
            variables={"api_key": "sk-live-123", "region": "us"},
        ),
        environments=ProjectEnvironments(
            active_id="env-prod",
            environments=[
                EnvironmentConfig(
                    id="env-prod",
                    name="Prod",
                    kind="production",
                    base_url="https://api.example.com",
                    headers={"Authorization": "Bearer super-secret", "X-App": "v1"},
                    variables={"custom_secret": "shh", "region": "us"},
                    secret_keys=["custom_secret"],
                )
            ],
        ),
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    store.set_project(proj_id, proj)
    try:
        info = await get_project_info(proj_id)
        assert info["environment"]["headers"]["Authorization"] == "******"
        assert info["environment"]["headers"]["X-App"] == "v1"
        assert info["environment"]["variables"]["api_key"] == "******"
        assert info["environments"]["active_id"] == "env-prod"
        assert info["environments"]["environments"][0]["kind"] == "production"
        assert info["environments"]["environments"][0]["headers"]["Authorization"] == "******"

        with patch("app.services.db_store.db_store.update_project", new=AsyncMock(return_value={"storage_version": 2})):
            updated = await update_project_env(proj_id, headers={"X-New": "2"})
        assert updated["base_url"] == "https://api.example.com"
        saved = store.get_project(proj_id)
        assert saved.environment.headers["X-App"] == "v1"
        assert saved.environment.headers["X-New"] == "2"
    finally:
        store.projects.pop(proj_id, None)


def test_headless_401_includes_www_authenticate_bearer(monkeypatch):
    from app.middleware.local_guard import LocalAccessMiddleware

    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", "valid-mcp-token")
    from app.core import local_access
    monkeypatch.setattr(local_access, "is_authorized", lambda _scope: False)

    mini = FastAPI()
    mini.add_middleware(LocalAccessMiddleware)

    @mini.get("/api/v1/mcp/status")
    async def status():
        return {"ok": True}

    client = TestClient(mini)
    resp = client.get("/api/v1/mcp/status")
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"
    assert "Bearer" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_toolchain_schemas_payload_slimming_and_run_now(tmp_path):
    from app.services.ai.agent.tools import get_all_builtin_tools
    from app.services.ai.agent.tools.jmeter import get_execution_status
    from app.services.ai.agent.tools.jmx import get_jmx_content, parse_jmx_tree
    from app.services.ai.agent.tools.goal import update_watch_goal_status
    from app.services.ai.agent.tools.evidence import extract_performance_requirements

    tools = {t.name: t for t in get_all_builtin_tools()}

    # execute_test schema supports plan_id & skip_resource_check
    exec_props = tools["execute_test"].parameters["properties"]
    assert "plan_id" in exec_props
    assert "skip_resource_check" in exec_props

    # propose_hypothesis.prediction has structured schema & enums
    pred_schema = tools["propose_hypothesis"].parameters["properties"]["prediction"]
    assert "ttft_p95" in pred_schema["properties"]["metric"]["enum"]
    assert pred_schema["properties"]["change"]["enum"] == ["decrease", "increase", "below", "above"]

    # update_watch_goal_status supports run_now
    assert "run_now" in tools["update_watch_goal_status"].parameters["properties"]["action"]["enum"]
    with (
        patch("app.services.goal_runtime.goal_runtime.run_goal_once", new=AsyncMock(return_value={"status": "ok"})) as m_run,
        patch("app.services.goal_runtime.goal_runtime.get_goal", new=AsyncMock(return_value={"id": "g1"})),
    ):
        res = await update_watch_goal_status("g1", "run_now")
        m_run.assert_awaited_once_with("g1", force=True)
        assert res["run"] == {"status": "ok"}

    # get_execution_status slims time_series by default
    ex = TestExecutionInfo(
        id="exec-slim-q1",
        project_id="default",
        test_plan_id="plan-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path="p.jmx",
        summary=DetailedTestSummary(
            total_requests=100,
            avg_response_time=20.0,
            min_response_time=5.0,
            max_response_time=80.0,
            error_rate=0.0,
            throughput=50.0,
            received_bytes_per_sec=100.0,
            sent_bytes_per_sec=50.0,
            percentiles={"p50": 18.0, "p95": 45.0, "p99": 70.0},
            timeline_segments=[{"time_range": f"{i}-{i+1}s", "avg_response_time": 20.0, "max_response_time": 40.0, "throughput": 10.0, "error_rate": 0.0, "request_count": 10} for i in range(50)],
        ),
    )
    store.set_execution(ex.id, ex)
    try:
        slim = await get_execution_status(ex.id)
        assert slim["summary"].get("timeline_segments_omitted") is True
        assert "timeline_segments" not in slim["summary"]
        full = await get_execution_status(ex.id, include_details=True)
        assert len(full["summary"]["timeline_segments"]) == 50
    finally:
        store.executions.pop(ex.id, None)

    # get_jmx_content pagination
    jmx_file = Path(settings.TEST_PLANS_DIR) / "_test_pr_q1_paginated.jmx"
    jmx_file.parent.mkdir(parents=True, exist_ok=True)
    jmx_file.write_text("<jmeterTestPlan>" + ("A" * 500) + "</jmeterTestPlan>", encoding="utf-8")
    try:
        page = await get_jmx_content(str(jmx_file), offset=10, limit=50)
        assert page["offset"] == 10
        assert len(page["content"]) == 50
        assert page["truncated"] is True
    finally:
        jmx_file.unlink(missing_ok=True)

    # extract_performance_requirements Zero-LLM-Key hint
    store.set_project("p-zero-key", ProjectInfo(id="p-zero-key", name="ZeroKey"))
    try:
        with patch("app.services.ai.adapters.factory.AIAdapterFactory.create", side_effect=ValueError("No API key")):
            out = await extract_performance_requirements("p-zero-key", "P95 < 500ms")
            assert out.get("zero_llm_key_hint") is True
            assert "save_performance_requirements" in out["error"]
    finally:
        store.projects.pop("p-zero-key", None)


def test_policy_ipv6_and_fnmatch_char_class_preserved():
    from app.services.policy import _matches_patterns, _normalize_host

    assert _normalize_host("https://[2001:4860:4860::8888]/v1") == "2001:4860:4860::8888"
    assert _normalize_host("2001:4860:4860::8888") == "2001:4860:4860::8888"
    assert _matches_patterns("2001:4860:4860::8888", ["2001:4860:4860::8888"])
    assert _matches_patterns("https://[2001:4860:4860::8888]/", ["[2001:4860:4860::8888]:443"])
    assert _matches_patterns("prod.example.com", ["[p]rod.*"])
    assert not _matches_patterns("p", ["[p]rod.*"])


def test_confirmations_canonicalize_int_vs_float_defaults():
    from app.services.confirmations import compute_request_hash

    h_omitted = compute_request_hash(
        "run_llm_benchmark",
        {"target_url": "https://api.example.com/v1/chat/completions", "model": "gpt-4o-mini", "duration_seconds": 10},
    )
    h_explicit_int = compute_request_hash(
        "run_llm_benchmark",
        {
            "target_url": "https://api.example.com/v1/chat/completions",
            "model": "gpt-4o-mini",
            "duration_seconds": 10,
            "first_token_timeout_seconds": 15,
            "request_timeout_seconds": 60,
        },
    )
    assert h_omitted == h_explicit_int


def test_get_project_info_masks_auth_config_names():
    from app.models.schemas import EnvironmentConfig, ProjectEnvironments, ProjectInfo, SECRET_MASK
    from app.services.ai.agent.tools.project import redact_project_dict

    proj = ProjectInfo(
        id="proj-authcfg",
        name="AuthCfg",
        environments=ProjectEnvironments(
            active_id="prod",
            environments=[
                EnvironmentConfig(
                    id="prod",
                    name="Prod",
                    kind="production",
                    base_url="https://prod.example.com",
                    variables={"DOCKER_AUTH_CONFIG": "super-secret-json", "NORMAL_VAR": "ok"},
                    secret_keys=[],
                )
            ],
        ),
    )
    dumped = redact_project_dict(proj)
    env_vars = dumped["environments"]["environments"][0]["variables"]
    assert env_vars["DOCKER_AUTH_CONFIG"] == SECRET_MASK
    assert env_vars["NORMAL_VAR"] == "ok"


@pytest.mark.asyncio
async def test_update_watch_goal_status_run_now_surfaces_failed_error(monkeypatch):
    from app.services.ai.agent.tools.goal import update_watch_goal_status
    from app.services.goal_runtime import goal_runtime

    async def fake_run_once(goal_id, force=False):
        return {"goal": {"id": goal_id}, "run": {"status": "failed", "error": "boom"}}

    async def fake_get_goal(goal_id):
        return {"id": goal_id, "status": "active"}

    monkeypatch.setattr(goal_runtime, "run_goal_once", fake_run_once)
    monkeypatch.setattr(goal_runtime, "get_goal", fake_get_goal)
    res = await update_watch_goal_status("goal-1", "run_now")
    assert res["error"] == "boom"
    assert res["run"]["run"]["status"] == "failed"


def test_prepare_native_spec_rejects_tampered_sha256(tmp_path):
    from types import SimpleNamespace
    from app.services.experiments import _prepare_native_spec_and_headers

    spec_file = tmp_path / "snapshot.workload.json"
    spec_file.write_text('{"workload_kind":"llm_sse","target_url":"http://127.0.0.1:8080/v1/chat/completions","concurrency":1,"duration_seconds":5}', encoding="utf-8")
    plan = SimpleNamespace(jmx_path=str(spec_file))
    with pytest.raises(ValueError, match="changed after approval"):
        _prepare_native_spec_and_headers(plan, approved_by_ticket=True, expected_sha256="0" * 64)


def test_matches_patterns_preserves_char_class_with_port_and_ipv6_wildcards():
    from app.services.policy import _matches_patterns

    # Character class + port must still match normalized target host
    assert _matches_patterns("https://prod.example.com:443", ["[p]rod.example.com:443"]) is True
    assert _matches_patterns("https://staging.example.com:443", ["[p]rod.example.com:443"]) is False

    # IPv6 wildcard patterns (uncompressed and exploded) must match compressed/expanded targets
    assert _matches_patterns(
        "https://[2001:4860:4860:0:0:0:0:8888]/v1",
        ["2001:4860:4860:0:*"],
    ) is True
    assert _matches_patterns(
        "2001:4860:4860::8888",
        ["2001:4860:4860:0:*"],
    ) is True
    assert _matches_patterns(
        "https://[2001:4860:4860::8888]:443/",
        ["[2001:4860:4860:0000:*]:443"],
    ) is True
    assert _matches_patterns(
        "https://[2001:4860:4860::8888]/",
        ["2001:4860:4860::8888"],
    ) is True


@pytest.mark.asyncio
async def test_update_project_env_preserves_secret_mask_values(monkeypatch):
    from app.models.schemas import SECRET_MASK
    from app.services.ai.agent.tools.project import update_project_env
    from app.services import db_store as db_mod

    proj = ProjectInfo(
        id="proj-mask-keep",
        name="MaskKeep",
        environment=ProjectEnvironment(
            base_url="https://api.example.com",
            headers={"Authorization": "Bearer real-token"},
            variables={"DOCKER_AUTH_CONFIG": "super-secret-json", "NORMAL": "old"},
        ),
        environments=ProjectEnvironments(
            active_id="env-prod",
            environments=[
                EnvironmentConfig(
                    id="env-prod",
                    name="Prod",
                    kind="production",
                    base_url="https://api.example.com",
                    headers={"Authorization": "Bearer real-token"},
                    variables={"DOCKER_AUTH_CONFIG": "super-secret-json", "NORMAL": "old"},
                )
            ],
        ),
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    store.set_project(proj.id, proj)

    async def fake_update_project(pid, data):
        return {"storage_version": 2}

    monkeypatch.setattr(db_mod.db_store, "update_project", fake_update_project)
    try:
        res = await update_project_env(
            project_id=proj.id,
            headers={"Authorization": SECRET_MASK, "X-Trace": "1"},
            variables={"DOCKER_AUTH_CONFIG": SECRET_MASK, "NORMAL": "new"},
        )
        assert res["project_id"] == proj.id
        updated = store.projects[proj.id]
        assert updated.environment.variables["DOCKER_AUTH_CONFIG"] == "super-secret-json"
        assert updated.environment.variables["NORMAL"] == "new"
        assert updated.environment.headers["Authorization"] == "Bearer real-token"
        assert updated.environment.headers["X-Trace"] == "1"
        active = updated.environments.environments[0]
        assert active.variables["DOCKER_AUTH_CONFIG"] == "super-secret-json"
        assert active.variables["NORMAL"] == "new"
        assert active.headers["Authorization"] == "Bearer real-token"
    finally:
        store.projects.pop(proj.id, None)


def test_request_hash_preserves_opaque_map_numeric_representations():
    from app.services.confirmations import compute_request_hash

    h_float = compute_request_hash(
        "update_project_env",
        {"project_id": "p1", "variables": {"API_VERSION": 1.0}},
    )
    h_int = compute_request_hash(
        "update_project_env",
        {"project_id": "p1", "variables": {"API_VERSION": 1}},
    )
    assert h_float != h_int
