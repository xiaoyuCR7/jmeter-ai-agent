"""Stage 3 end-to-end integration tests: Mock LLM/MCP targets, MCPServer + approval ticket loop,
LLM streaming baseline vs regression, read-only GoalRuntime + signed goal.alert webhook,
FactValidator-checked PR comment, and reproducible benchmark kit CLI (`--mode demo` & `--mode mcp`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import settings
from app.main import app as fastapi_app
from app.models.db import (
    BaselineModel,
    ExecutionModel,
    GoalRunLogModel,
    PerformanceRequirementModel,
    ProjectModel,
    TestPlanModel as _TestPlanModel,
    WatchGoalModel,
    init_db,
)
from app.models.schemas import TestExecutionStatus
from app.services import baseline_compare, pr_reporter, requirements as requirements_service
from app.services.db_store import db_store
from app.services.execution_lifecycle import execution_lifecycle
from app.services.goal_runtime import GoalRuntime
from app.services.jmeter import jmx_lint, script_risk
from app.services.mcp_server import MCPServer
from app.services.storage import store
from benchmarks.mock_targets import (
    LocalUvicornServer,
    MockLLMConfig,
    MockMCPConfig,
    create_mock_llm_app,
    create_mock_mcp_app,
)
from benchmarks import run_ai_benchmark


async def _mcp_call(mcp: MCPServer, payload: dict) -> dict:
    resp = await mcp.handle_request(json.dumps(payload))
    assert resp is not None
    return resp


def _parse_mcp_tool_response(resp: dict) -> tuple[bool, dict]:
    """Decode MCPServer JSON-RPC tools/call response payload."""
    assert "result" in resp, f"Expected JSON-RPC result, got: {resp}"
    result = resp["result"]
    is_error = bool(result.get("isError", False))
    content = result.get("content") or []
    text = content[0].get("text", "{}") if content else "{}"
    parsed = json.loads(text)
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
        return is_error, parsed["data"]
    return is_error, parsed


async def _wait_for_execution_done(execution_id: str, timeout: float = 20.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        exe = store.get_execution(execution_id)
        if exe and exe.status in (
            TestExecutionStatus.COMPLETED,
            TestExecutionStatus.FAILED,
            TestExecutionStatus.CANCELLED,
        ):
            if exe.summary and exe.summary.total_requests > 0:
                return exe
        await asyncio.sleep(0.15)
    raise AssertionError(f"Execution {execution_id} did not complete with parsed summary within {timeout}s")


@pytest.mark.asyncio
async def test_stage3_full_chain_mcp_llm_goal_pr_comment_and_benchmark_cli(tmp_path, monkeypatch):
    """Chain every Stage 3 capability end-to-end with zero external network dependencies."""
    await init_db()

    # Configure isolated directories & headless policy + webhook settings
    plans_dir = tmp_path / "plans"
    reports_dir = tmp_path / "reports"
    plans_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(reports_dir))

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "\n".join(
            [
                "allowed_hosts:",
                '  - "127.0.0.1"',
                '  - "localhost"',
                "denied_hosts:",
                '  - "prod.*"',
                "max_threads: 2",
                "max_duration_seconds: 30",
                "auto_approve_tools:",
                "  - execute_test",
                "  - run_llm_benchmark",
                "  - run_mcp_benchmark",
                "  - generate_mcp_test_plan",
                "  - create_watch_goal",
                "  - update_watch_goal_status",
                "require_script_approval: true",
                "ticket_ttl_seconds: 3600",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "stage3-e2e-approval-token")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", "stage3-e2e-mcp-token")
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "stage3-e2e-hmac-secret")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1", "localhost"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)

    # Start local Mock LLM SSE Gateway, Mock MCP Server, and Mock Alert Webhook Receiver
    llm_server = LocalUvicornServer(
        create_mock_llm_app(
            MockLLMConfig(
                base_ttft_ms=25.0,
                knee_concurrency=3,
                knee_delay_step_ms=130.0,
                tpot_ms=6.0,
                output_tokens=6,
                interruption_rate=0.0,
                knee_interruption_rate=0.25,
                model_name="mock-e2e-model",
            )
        )
    )
    mcp_server_target = LocalUvicornServer(
        create_mock_mcp_app(
            MockMCPConfig(
                base_latency_ms=10.0,
                slow_tool_base_ms=25.0,
                knee_concurrency=3,
                knee_delay_step_ms=80.0,
                pool_limit=2,
            )
        )
    )

    received_alerts: list[dict] = []
    webhook_app = FastAPI()

    @webhook_app.post("/alerts")
    async def receive_alert(request: Request):
        raw_body = await request.body()
        sig = request.headers.get("x-jmeter-agent-signature", "")
        received_alerts.append(
            {
                "raw": raw_body,
                "signature": sig,
                "timestamp": request.headers.get("x-jmeter-agent-timestamp", ""),
                "event": request.headers.get("x-jmeter-agent-event", ""),
                "body": json.loads(raw_body.decode("utf-8")),
            }
        )
        return JSONResponse({"ok": True})

    webhook_server = LocalUvicornServer(webhook_app)

    project_id = "stage3-e2e-proj"
    created_execution_ids: list[str] = []
    created_plan_ids: list[str] = []
    created_goal_ids: list[str] = []
    created_ticket_ids: list[str] = []

    await llm_server.start()
    await mcp_server_target.start()
    await webhook_server.start()

    try:
        # Ensure clean project exists in SQLite + store
        async with await db_store._session() as session:
            existing_proj = await session.get(ProjectModel, project_id)
            if existing_proj is None:
                session.add(ProjectModel(id=project_id, name="Stage 3 E2E Project", description="E2E"))
                await session.commit()

        mcp = MCPServer()
        mcp.register_all_agent_tools()
        mcp_target_url = f"{mcp_server_target.base_url}/mcp"
        llm_target_url = f"{llm_server.base_url}/v1/chat/completions"
        alert_webhook_url = f"{webhook_server.base_url}/alerts"

        # ── Step 1: inspect_mcp_server → generate_mcp_test_plan → run_mcp_benchmark with approval loop ──
        inspect_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "inspect_mcp_server", "arguments": {"target_url": mcp_target_url}},
            },
        )
        is_err, inspect_data = _parse_mcp_tool_response(inspect_resp)
        assert not is_err, inspect_data
        discovered_names = {t["name"] for t in inspect_data["tools"]}
        assert {"get_service_health", "query_metrics_window", "pool_limited_lookup"} <= discovered_names

        gen_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "generate_mcp_test_plan",
                    "arguments": {
                        "target_url": mcp_target_url,
                        "tool_calls": [{"name": "get_service_health", "arguments": {"service": "checkout"}}],
                        "project_id": project_id,
                        "name": "Stage3 MCP Plan",
                    },
                },
            },
        )
        is_err, gen_data = _parse_mcp_tool_response(gen_resp)
        assert not is_err, gen_data
        mcp_plan_id = gen_data["test_plan_id"]
        created_plan_ids.append(mcp_plan_id)
        jmx_xml = Path(gen_data["jmx_path"]).read_text(encoding="utf-8")
        assert jmx_lint.lint(jmx_xml) == []
        assert script_risk.scan(jmx_xml) == []

        # Trigger approval_required by exceeding max_threads=2
        mcp_bench_args = {
            "target_url": mcp_target_url,
            "tool_calls": [{"name": "get_service_health", "arguments": {"service": "checkout"}}],
            "concurrency": 4,
            "duration_seconds": 2,
            "project_id": project_id,
        }
        over_budget_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "run_mcp_benchmark", "arguments": mcp_bench_args},
            },
        )
        is_err, ticket_payload = _parse_mcp_tool_response(over_budget_resp)
        assert is_err is True
        assert ticket_payload["status"] == "approval_required"
        ticket_id = ticket_payload["ticket_id"]
        created_ticket_ids.append(ticket_id)

        # Approve ticket via REST endpoint using privileged APPROVAL_API_TOKEN
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as api_client:
            decide_res = await api_client.post(
                f"/api/v1/approvals/{ticket_id}/decide",
                headers={"Authorization": "Bearer stage3-e2e-approval-token"},
                json={"approved": True, "note": "approved for stage3 e2e"},
            )
            assert decide_res.status_code == 200, decide_res.text

        # Retry exact same MCP call with _meta.approval_ticket_id
        approved_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "run_mcp_benchmark",
                    "arguments": mcp_bench_args,
                    "_meta": {"approval_ticket_id": ticket_id},
                },
            },
        )
        is_err, mcp_run_data = _parse_mcp_tool_response(approved_resp)
        assert not is_err, mcp_run_data
        mcp_exec_id = mcp_run_data["execution_id"]
        created_execution_ids.append(mcp_exec_id)
        mcp_exe = await _wait_for_execution_done(mcp_exec_id)
        assert mcp_exe.status == TestExecutionStatus.COMPLETED
        assert mcp_exe.summary.streaming_metrics is not None
        assert mcp_exe.summary.streaming_metrics.kind == "mcp"

        # ── Step 2: run_llm_benchmark baseline (c=1) + degraded high-concurrency (c=4, hits knee + interruption) ──
        # Temporarily raise max_threads for the LLM baseline + regression pair
        policy_file.write_text(
            policy_file.read_text(encoding="utf-8").replace("max_threads: 2", "max_threads: 10"),
            encoding="utf-8",
        )
        llm_base_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "run_llm_benchmark",
                    "arguments": {
                        "target_url": llm_target_url,
                        "model": "mock-e2e-model",
                        "protocol": "openai_sse",
                        "concurrency": 1,
                        "duration_seconds": 2,
                        "project_id": project_id,
                    },
                },
            },
        )
        is_err, llm_base_data = _parse_mcp_tool_response(llm_base_resp)
        assert not is_err, llm_base_data
        llm_base_id = llm_base_data["execution_id"]
        created_execution_ids.append(llm_base_id)
        llm_base_exe = await _wait_for_execution_done(llm_base_id)
        assert llm_base_exe.summary.streaming_metrics is not None
        assert llm_base_exe.summary.streaming_metrics.kind == "llm_sse"

        # Mark baseline execution and share test_plan_id with the degraded run so baseline_compare links them
        await baseline_compare.promote_execution(llm_base_id)

        llm_reg_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "run_llm_benchmark",
                    "arguments": {
                        "target_url": llm_target_url,
                        "model": "mock-e2e-model",
                        "protocol": "openai_sse",
                        "concurrency": 4,
                        "duration_seconds": 3,
                        "project_id": project_id,
                    },
                },
            },
        )
        is_err, llm_reg_data = _parse_mcp_tool_response(llm_reg_resp)
        assert not is_err, llm_reg_data
        llm_reg_id = llm_reg_data["execution_id"]
        created_execution_ids.append(llm_reg_id)
        llm_reg_exe = await _wait_for_execution_done(llm_reg_id)
        assert llm_reg_exe.summary.streaming_metrics is not None
        assert llm_reg_exe.summary.streaming_metrics.ttft_percentiles["p95"] > llm_base_exe.summary.streaming_metrics.ttft_percentiles["p95"]
        assert llm_reg_exe.summary.streaming_metrics.stream_interruption_rate > 0.0

        # Verify get_execution_evidence & verify_report_claims via MCPServer
        ev_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "get_execution_evidence", "arguments": {"execution_id": llm_reg_id}},
            },
        )
        is_err, ev_data = _parse_mcp_tool_response(ev_resp)
        assert not is_err, ev_data

        real_ttft_p95 = llm_reg_exe.summary.streaming_metrics.ttft_percentiles["p95"]
        verify_ok_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "verify_report_claims",
                    "arguments": {
                        "execution_id": llm_reg_id,
                        "report_text": f"Measured TTFT P95 was {real_ttft_p95}ms.",
                    },
                },
            },
        )
        is_err, verify_ok_data = _parse_mcp_tool_response(verify_ok_resp)
        assert not is_err and verify_ok_data["valid"] is True

        verify_bad_resp = await _mcp_call(
            mcp,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "verify_report_claims",
                    "arguments": {
                        "execution_id": llm_reg_id,
                        "report_text": "Measured TTFT P95 was 99999ms.",
                    },
                },
            },
        )
        is_err, verify_bad_data = _parse_mcp_tool_response(verify_bad_resp)
        assert not is_err and verify_bad_data["valid"] is False and len(verify_bad_data.get("mismatches") or []) >= 1

        # ── Step 3: Read-only GoalRuntime watch_goal → WatchdogAgent + signed goal.alert ──
        # Attach deterministic streaming SLA requirements so WatchdogAgent fails the gate on TTFT / interruption
        await requirements_service.save_requirements(
            project_id,
            requirements_service.PerformanceRequirements(
                items=[
                    requirements_service.RequirementItem(
                        id="req-ttft-p95",
                        metric="ttft_p95",
                        operator="<=",
                        value=80.0,
                        unit="ms",
                        scope="global",
                    ),
                    requirements_service.RequirementItem(
                        id="req-interruption",
                        metric="stream_interruption_rate",
                        operator="<=",
                        value=1.0,
                        unit="%",
                        scope="global",
                    ),
                ]
            ),
        )
        # Ensure llm_reg_exe shares test_plan_id with baseline so WatchdogAgent flags regression
        llm_reg_exe.test_plan_id = llm_base_exe.test_plan_id
        store.executions[llm_reg_id] = llm_reg_exe
        async with await db_store._session() as session:
            row = await session.get(ExecutionModel, llm_reg_id)
            if row is not None:
                row.test_plan_id = llm_base_exe.test_plan_id
                await session.commit()

        runtime = GoalRuntime()
        goal = await runtime.create_goal(
            name="Stage3 Regression Watch",
            project_id=project_id,
            test_plan_id=llm_base_exe.test_plan_id,
            goal_type="watch_plan",
            interval_seconds=1,
            cooldown_seconds=60,
            deterministic_only=True,
            callback_url=alert_webhook_url,
        )
        created_goal_ids.append(goal["id"])
        assert "callback_url_internal" not in goal
        assert goal["has_callback"] is True

        # Hard read-only invariant: GoalRuntime must NEVER invoke ExecutionLifecycle.run
        run_spy = AsyncMock(side_effect=AssertionError("GoalRuntime must never trigger load tests"))
        monkeypatch.setattr(execution_lifecycle, "run", run_spy)

        run_result = await runtime.run_goal_once(goal["id"], force=True)
        assert run_spy.await_count == 0
        assert run_result["run"]["status"] == "alerted", run_result
        assert len(received_alerts) >= 1
        alert = received_alerts[-1]
        assert alert["event"] == "goal.alert"
        signed_msg = f"{alert['timestamp']}.".encode("utf-8") + alert["raw"]
        expected_sig = "sha256=" + hmac.new(
            b"stage3-e2e-hmac-secret", signed_msg, hashlib.sha256
        ).hexdigest()
        assert alert["signature"] == expected_sig

        # ── Step 4: pr_reporter.build_pr_comment renders Streaming / AI Metrics & passes FactValidator ──
        pr_report = await pr_reporter.build_pr_comment(llm_reg_id)
        assert "### Streaming / AI Metrics" in pr_report["markdown"]
        assert "TTFT P95" in pr_report["markdown"]
        assert "Tokens/s" in pr_report["markdown"]
        assert "Stream Interruption Rate" in pr_report["markdown"]
        assert pr_report["fact_check"]["valid"] is True, pr_report["fact_check"]
        assert pr_report["fact_check"]["mismatches"] == []

        # ── Step 5: Reproducible Benchmark Kit CLI (`--mode demo` & `--mode mcp`) ──
        demo_out = tmp_path / "bench_demo_out"
        demo_proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(REPO_ROOT / "benchmarks" / "run_ai_benchmark.py"),
                "--mode",
                "demo",
                "--concurrency-steps",
                "1,4",
                "--duration",
                "3",
                "--output-dir",
                str(demo_out),
            ],
            cwd=str(REPO_ROOT),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert demo_proc.returncode == 0, f"stdout={demo_proc.stdout}\nstderr={demo_proc.stderr}"
        summary_json = json.loads((demo_out / "benchmark_summary.json").read_text(encoding="utf-8"))
        report_md = (demo_out / "benchmark_report.md").read_text(encoding="utf-8")
        assert summary_json["knee_detection"]["detected"] is True
        assert summary_json["knee_detection"]["knee_concurrency"] == 4
        assert summary_json["fact_check"]["valid"] is True
        assert summary_json["fact_check"]["mismatch_count"] == 0
        # Zero host absolute paths or secrets leaked into report or JSON
        assert str(tmp_path) not in report_md
        assert str(tmp_path) not in json.dumps(summary_json)

        # Also verify --mode mcp against our live local Mock MCP Server (in-process async)
        mcp_out = tmp_path / "bench_mcp_out"
        mcp_args = run_ai_benchmark.build_arg_parser().parse_args(
            [
                "--mode",
                "mcp",
                "--target-url",
                mcp_target_url,
                "--tool-name",
                "query_metrics_window",
                "--tool-args-json",
                '{"service": "checkout", "window_minutes": 15}',
                "--concurrency-steps",
                "1,4",
                "--duration",
                "2",
                "--output-dir",
                str(mcp_out),
            ]
        )
        await run_ai_benchmark.run_benchmark(mcp_args)
        mcp_summary = json.loads((mcp_out / "benchmark_summary.json").read_text(encoding="utf-8"))
        assert mcp_summary["fact_check"]["valid"] is True
        assert mcp_summary["fact_check"]["mismatch_count"] == 0
        assert len(mcp_summary["steps"]) == 2

    finally:
        await llm_server.stop()
        await mcp_server_target.stop()
        await webhook_server.stop()
        # Clean up DB rows so shared SQLite DB stays spotless for subsequent tests
        async with await db_store._session() as session:
            if created_goal_ids:
                await session.execute(delete(GoalRunLogModel).where(GoalRunLogModel.goal_id.in_(created_goal_ids)))
                await session.execute(delete(WatchGoalModel).where(WatchGoalModel.id.in_(created_goal_ids)))
            await session.execute(delete(BaselineModel).where(BaselineModel.project_id == project_id))
            await session.execute(delete(PerformanceRequirementModel).where(PerformanceRequirementModel.project_id == project_id))
            await session.execute(delete(ExecutionModel).where(ExecutionModel.project_id == project_id))
            if created_execution_ids:
                await session.execute(delete(ExecutionModel).where(ExecutionModel.id.in_(created_execution_ids)))
            await session.execute(delete(_TestPlanModel).where(_TestPlanModel.project_id == project_id))
            if created_plan_ids:
                await session.execute(delete(_TestPlanModel).where(_TestPlanModel.id.in_(created_plan_ids)))
            await session.execute(delete(ProjectModel).where(ProjectModel.id == project_id))
            await session.commit()
        for eid in created_execution_ids:
            store.executions.pop(eid, None)
        for pid in created_plan_ids:
            store.test_plans.pop(pid, None)
        store.projects.pop(project_id, None)


@pytest.mark.asyncio
async def test_benchmark_runner_anthropic_demo_redaction_validation_and_prometheus_rendering(tmp_path):
    """Verify Anthropic demo route, CWE-200 URL path redaction, finite duration check, and analyzed Prometheus table."""
    # 1. Non-finite duration must be rejected before starting any step
    bad_args = run_ai_benchmark.build_arg_parser().parse_args(
        ["--mode", "demo", "--concurrency-steps", "1", "--duration", "inf", "--output-dir", str(tmp_path / "inf")]
    )
    with pytest.raises(ValueError, match="finite"):
        await run_ai_benchmark.run_benchmark(bad_args)

    # 2. Safe endpoint label & reproduction command never leak URL path tokens and preserve MCP tool args
    assert (
        run_ai_benchmark.safe_endpoint_label("https://gw.example.internal:8443/secret-token-path/v1/chat/completions?k=1")
        == "https://gw.example.internal:8443"
    )
    mcp_args = run_ai_benchmark.build_arg_parser().parse_args(
        [
            "--mode",
            "mcp",
            "--target-url",
            "https://mcp.example.internal/opaque-secret-segment/mcp",
            "--tool-name",
            "query_metrics_window",
            "--tool-args-json",
            '{"service": "checkout", "window_minutes": 15}',
            "--concurrency-steps",
            "1,4",
            "--duration",
            "5",
            "--ramp-up",
            "1",
            "--prometheus-url",
            "https://prom.example.internal/secret-prom-path",
            "--output-dir",
            str(tmp_path / "mcp_repro"),
        ]
    )
    repro_cmd = run_ai_benchmark._build_repro_command(mcp_args, "mcp_repro")
    assert "opaque-secret-segment" not in repro_cmd
    assert "secret-prom-path" not in repro_cmd
    assert "<TARGET_URL>" in repro_cmd
    assert "<PROMETHEUS_URL>" in repro_cmd
    assert "--tool-args-json" in repro_cmd
    assert "<TOOL_ARGS_JSON>" in repro_cmd
    assert "window_minutes" not in repro_cmd
    mcp_args.include_literal_inputs = True
    literal_repro = run_ai_benchmark._build_repro_command(mcp_args, "mcp_repro")
    assert "window_minutes" in literal_repro
    assert "--ramp-up" in repro_cmd

    # 3. Anthropic demo mode routes to /v1/messages and passes FactValidator with 0 mismatches
    anth_out = tmp_path / "bench_anthropic_demo"
    anth_args = run_ai_benchmark.build_arg_parser().parse_args(
        [
            "--mode",
            "demo",
            "--protocol",
            "anthropic_sse",
            "--concurrency-steps",
            "1,4",
            "--duration",
            "2",
            "--output-dir",
            str(anth_out),
        ]
    )
    summary = await run_ai_benchmark.run_benchmark(anth_args)
    assert summary["all_steps_completed"] is True
    assert summary["fact_check"]["valid"] is True
    assert summary["fact_check"]["mismatch_count"] == 0
    assert "/v1/messages" not in summary["target_endpoint"]

    # 4. Analyzed Prometheus rows render peak, avg, saturated, below-threshold, and no-data accurately
    prom_lines = run_ai_benchmark._format_prometheus_section(
        [
            {
                "concurrency": 4,
                "prometheus": {
                    "status": "ok",
                    "metrics": [
                        {
                            "name": "CPU",
                            "series": "instance=node1",
                            "unit": "%",
                            "max": 92.5,
                            "avg": 88.1,
                            "saturation": 85,
                            "above_saturation_pct": 75.0,
                        },
                        {
                            "name": "Memory",
                            "series": "instance=node1",
                            "unit": "%",
                            "max": 60.0,
                            "avg": 55.0,
                            "saturation": 90,
                            "above_saturation_pct": 0.0,
                        },
                        {
                            "name": "GPU",
                            "unit": "%",
                            "no_data": True,
                        },
                    ],
                },
            }
        ]
    )
    prom_md = "\n".join(prom_lines)
    assert "92.5" in prom_md and "88.1" in prom_md and "Yes (75% >= 85%)" in prom_md
    assert "No (< 90%)" in prom_md
    assert "no data" in prom_md
