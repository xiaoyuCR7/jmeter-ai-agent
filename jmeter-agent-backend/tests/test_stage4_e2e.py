"""Stage 4 end-to-end integration tests:
1. Headless Read-Only Console API + approval ticket authorization boundary.
2. Local Mock Slack & Feishu IM delivery for LLM SSE run + GoalRuntime read-only alert
   with independent HMAC-SHA256 signature verification.
3. 90-second launch demo runner (`docs/launch/demo_90s_runner.py --fast`) + launch kit integrity.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
import hashlib
import hmac
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi import FastAPI, Request
import httpx
import pytest
import yaml

from app.core.config import settings
from app.main import app as fastapi_app
from app.models.db import init_db
from app.models.schemas import (
    DetailedTestSummary,
    FactSheet,
    StreamingMetricsSummary,
    TestExecutionInfo,
    TestExecutionStatus,
)
from app.services import notifications
from app.services.ai.agents.watchdog_agent import WatchdogAgent, WatchdogReport
from app.services.ai.memory.fact_ledger import fact_ledger
from app.services.confirmations import confirmations
from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.execution_lifecycle import ExecutionLifecycle
from app.services.goal_runtime import GoalRuntime
from app.services.jmeter.report_parser import ReportParser
from app.services.storage import store
from benchmarks.mock_targets import (
    LocalUvicornServer,
    MockLLMConfig,
    create_mock_llm_app,
)
from benchmarks.run_ai_benchmark import safe_endpoint_label


@pytest.mark.asyncio
async def test_stage4_e2e_headless_console_and_approval_flow(tmp_path, monkeypatch):
    await init_db()

    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["stage4-mcp-readonly-token"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "stage4-approval-token")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost", "127.0.0.1"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1", "localhost"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)

    exec_id = "stage4-e2e-exec-001"
    start = datetime(2026, 12, 7, 8, 0, 0)
    summary = DetailedTestSummary(
        total_requests=80,
        avg_response_time=120.0,
        min_response_time=30.0,
        max_response_time=390.0,
        error_rate=0.0,
        throughput=32.5,
        received_bytes_per_sec=1024.0,
        sent_bytes_per_sec=256.0,
        percentiles={"p50": 110.0, "p95": 240.0, "p99": 350.0},
        streaming_metrics=StreamingMetricsSummary(
            kind="llm_sse",
            ttft_avg_ms=70.0,
            ttft_percentiles={"p50": 65.0, "p95": 145.0, "p99": 190.0},
            tpot_avg_ms=9.5,
            tokens_per_sec=82.0,
            total_output_tokens=960,
            stream_interruption_rate=0.0,
        ),
    )
    exe = TestExecutionInfo(
        id=exec_id,
        project_id="stage4-e2e-proj",
        test_plan_id="stage4-plan",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(tmp_path / "secret_host_plan.jmx"),
        report_dir=str(tmp_path / "reports" / exec_id),
        log_path=str(tmp_path / "jmeter.log"),
        start_time=start,
        end_time=start + timedelta(seconds=10),
        summary=summary,
    )
    monkeypatch.setitem(store.executions, exec_id, exe)

    fact = FactSheet(
        execution_id=exec_id,
        module="llm_sse",
        jtl_path=str(tmp_path / "result.jtl"),
        total_requests=80,
        error_count=0,
        error_rate=0.0,
        avg_response_time=120.0,
        min_response_time=30.0,
        max_response_time=390.0,
        throughput=32.5,
        percentiles={"p50": 110.0, "p95": 240.0, "p99": 350.0},
        streaming_metrics=summary.streaming_metrics,
    )
    await fact_ledger.save(fact)

    ticket_id = await confirmations._create_ticket(
        tool_name="run_llm_benchmark",
        arguments={
            "project_id": "stage4-e2e-proj",
            "target_url": "https://staging.api.internal/v1/chat/completions",
            "concurrency": 200,
        },
        details=None,
        reason="concurrency exceeds max_threads",
        ttl_seconds=3600,
    )

    runtime = GoalRuntime()
    goal = await runtime.create_goal(
        name="Stage4 E2E Watch",
        project_id="stage4-e2e-proj",
        interval_seconds=10,
        callback_url="http://127.0.0.1:19999/hook/HIDDEN_CALLBACK_SECRET",
    )

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            mcp_headers = {"Authorization": "Bearer stage4-mcp-readonly-token"}
            approval_headers = {"Authorization": "Bearer stage4-approval-token"}

            # Read-only overview & detail succeed with MCP_API_TOKENS
            r_over = await client.get("/api/v1/console/overview?project_id=stage4-e2e-proj", headers=mcp_headers)
            assert r_over.status_code == 200, r_over.text
            over_body = r_over.text
            assert "HIDDEN_CALLBACK_SECRET" not in over_body
            assert str(tmp_path) not in over_body

            r_det = await client.get(f"/api/v1/console/executions/{exec_id}", headers=mcp_headers)
            assert r_det.status_code == 200, r_det.text
            assert r_det.json()["summary"]["streaming_metrics"]["ttft_p95_ms"] == 145.0

            # Write approval endpoint rejects MCP_API_TOKENS with 403
            r_forbidden = await client.post(
                f"/api/v1/approvals/{ticket_id}/decide",
                headers=mcp_headers,
                json={"approved": True, "decided_by": "unauthorized-caller"},
            )
            assert r_forbidden.status_code == 403

            # Write approval endpoint succeeds with APPROVAL_API_TOKEN
            r_approve = await client.post(
                f"/api/v1/approvals/{ticket_id}/decide",
                headers=approval_headers,
                json={"approved": True, "decided_by": "e2e-operator"},
            )
            assert r_approve.status_code == 200, r_approve.text
            assert r_approve.json()["status"] == "approved"
    finally:
        await runtime.update_status(goal["id"], "cancel")
        try:
            await confirmations.decide_ticket(ticket_id, approved=False, decided_by="cleanup")
        except Exception:
            pass


@pytest.mark.asyncio
async def test_stage4_e2e_im_adapters_llm_sse_and_goal_alert(tmp_path, monkeypatch):
    await init_db()

    slack_received: list[dict[str, Any]] = []
    feishu_received: list[dict[str, Any]] = []

    slack_app = FastAPI()

    @slack_app.post("/services/T000/B000/E2E")
    async def _slack_hook(req: Request):
        slack_received.append(await req.json())
        return "ok"

    feishu_app = FastAPI()

    @feishu_app.post("/open-apis/bot/v2/hook/e2e")
    async def _feishu_hook(req: Request):
        feishu_received.append(await req.json())
        return {"code": 0, "msg": "success"}

    feishu_secret = "stage4-feishu-signing-secret"
    mock_llm_cfg = MockLLMConfig(
        base_ttft_ms=30.0,
        knee_concurrency=2,
        knee_delay_step_ms=110.0,
        tpot_ms=6.0,
        output_tokens=5,
    )

    run_calls: list[Any] = []

    async def _forbid_execution_run(*args, **kwargs):
        run_calls.append((args, kwargs))
        raise AssertionError("GoalRuntime must never invoke ExecutionLifecycle.run")

    monkeypatch.setattr(ExecutionLifecycle, "run", _forbid_execution_run)

    async with (
        LocalUvicornServer(slack_app) as slack_srv,
        LocalUvicornServer(feishu_app) as feishu_srv,
        LocalUvicornServer(create_mock_llm_app(mock_llm_cfg)) as llm_srv,
    ):
        monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
        monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1", "localhost"])
        monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", f"{slack_srv.base_url}/services/T000/B000/E2E")
        monkeypatch.setattr(settings, "FEISHU_WEBHOOK_URL", f"{feishu_srv.base_url}/open-apis/bot/v2/hook/e2e")
        monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", feishu_secret)
        monkeypatch.setattr(settings, "IM_NOTIFY_EVENTS", ["test.completed", "goal.alert"])
        monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)

        # 1. Run local LLM SSE workload via AsyncStreamEngine
        exec_id = "stage4-im-llm-exec"
        run_dir = tmp_path / "runs" / exec_id
        run_dir.mkdir(parents=True, exist_ok=True)
        target_url = f"{llm_srv.base_url}/v1/chat/completions"
        workload_path = run_dir / "snapshot.workload.json"
        workload_path.write_text(
            json.dumps(
                {
                    "workload_kind": "llm_sse",
                    "target_endpoint": safe_endpoint_label(target_url),
                    "protocol": "openai_sse",
                    "model": "mock-stage4-llm",
                    "prompts": ["Hello streaming benchmark."],
                    "max_tokens": 5,
                    "concurrency": 3,
                    "duration_seconds": 1.0,
                    "ramp_up_seconds": 0.0,
                    "first_token_timeout_seconds": 10.0,
                    "request_timeout_seconds": 15.0,
                }
            ),
            encoding="utf-8",
        )
        engine = AsyncStreamEngine()
        info = await engine.execute(
            str(workload_path),
            exec_id,
            runtime_headers={},
            runtime_target_url=target_url,
        )
        summary = ReportParser().parse_jtl(str(Path(info.report_dir) / "result.jtl"))
        assert summary.total_requests > 0
        assert summary.streaming_metrics is not None

        now = datetime(2026, 12, 7, 9, 0, 0)
        exe = TestExecutionInfo(
            id=exec_id,
            project_id="stage4-im-proj",
            test_plan_id="stage4-im-plan",
            status=TestExecutionStatus.COMPLETED,
            jmx_path="llm-sse.jmx",
            report_dir=info.report_dir,
            log_path=str(Path(info.report_dir) / "async_stream.log"),
            start_time=now - timedelta(seconds=1),
            end_time=now,
            summary=summary,
        )
        monkeypatch.setitem(store.executions, exec_id, exe)

        # Fire test.completed to both Slack & Feishu
        await notifications._on_finished(exe)
        await notifications.drain(timeout=10.0)

        assert len(slack_received) == 1
        slack_text = json.dumps(slack_received[0], ensure_ascii=False)
        assert "TTFT P95" in slack_text
        assert exec_id in slack_text

        assert len(feishu_received) == 1
        feishu_msg = feishu_received[0]
        assert feishu_msg.get("msg_type") == "interactive"
        ts = str(feishu_msg["timestamp"])
        expected_sig = base64.b64encode(
            hmac.new(f"{ts}\n{feishu_secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        assert hmac.compare_digest(feishu_msg["sign"], expected_sig)

        # 2. Trigger GoalRuntime read-only watch alert using real measured metrics
        ttft_p95 = (summary.streaming_metrics.ttft_percentiles or {}).get("p95", 0.0)

        async def _fake_investigate(
            self,
            execution_id: str,
            *,
            deterministic_only: bool = False,
            persist_hypotheses: bool = True,
            **kwargs,
        ):
            assert deterministic_only is True
            return WatchdogReport(
                execution_id=execution_id,
                project_id="stage4-im-proj",
                test_plan_id="stage4-im-plan",
                mode="deterministic",
                gate_status="fail",
                gate_reasons=["TTFT P95 regression exceeded threshold"],
                summary_metrics={
                    "total_requests": summary.total_requests,
                    "p95_response_time": summary.p95_response_time or 0.0,
                    "error_rate": summary.error_rate,
                    "throughput": summary.throughput,
                    "ttft_p95_ms": ttft_p95,
                    "tokens_per_sec": summary.streaming_metrics.tokens_per_sec,
                },
                regression_findings=[{"metric": "ttft_p95", "delta_pct": 120.0}],
                narrative=f"Execution `{execution_id}` TTFT regression detected.",
            )

        monkeypatch.setattr(WatchdogAgent, "investigate", _fake_investigate)

        runtime = GoalRuntime()
        goal = await runtime.create_goal(
            name="Stage4 LLM TTFT Watch",
            project_id="stage4-im-proj",
            interval_seconds=10,
        )
        try:
            await runtime.run_goal_once(goal["id"])
            assert run_calls == []
            assert len(slack_received) == 2
            assert "goal.alert" in json.dumps(slack_received[1], ensure_ascii=False)
            assert len(feishu_received) == 2
            feishu_alert = feishu_received[1]
            ts2 = str(feishu_alert["timestamp"])
            expected_sig2 = base64.b64encode(
                hmac.new(f"{ts2}\n{feishu_secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
            ).decode("utf-8")
            assert hmac.compare_digest(feishu_alert["sign"], expected_sig2)
        finally:
            await runtime.update_status(goal["id"], "cancel")


def test_stage4_e2e_demo_90s_runner_and_launch_kit(tmp_path):
    runner_path = REPO_ROOT / "docs" / "launch" / "demo_90s_runner.py"
    assert runner_path.is_file()

    out_json = tmp_path / "demo_90s_summary.json"
    proc = subprocess.run(
        [sys.executable, str(runner_path), "--fast", "--json-output", str(out_json)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"demo_90s_runner failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert out_json.is_file()

    raw_json = out_json.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_json
    assert str(REPO_ROOT) not in raw_json

    data = json.loads(raw_json)
    assert data["act1_llm_sse_knee"]["knee"]["detected"] is True
    assert data["act2_fact_validator"]["fabricated_report_valid"] is False
    assert len(data["act2_fact_validator"]["fabricated_mismatches"]) > 0
    assert data["act2_fact_validator"]["verified_report_valid"] is True
    assert data["act2_fact_validator"]["verified_mismatches"] == []
    assert data["act3_policy_guardrail"]["prod_deny_decision"]["action"] == "deny"
    assert data["act3_policy_guardrail"]["over_budget_decision"]["action"] == "require_approval"
    assert data["act4_pr_and_im_preview"]["pr_comment_has_marker"] is True
    assert data["act4_pr_and_im_preview"]["slack_has_blocks"] is True
    assert data["act4_pr_and_im_preview"]["feishu_has_card"] is True

    # Validate launch docs & GitHub Issue Form template
    for rel in (
        "docs/launch/demo-90s-script.md",
        "docs/launch/launch-posts-zh.md",
        "docs/launch/launch-posts-en.md",
    ):
        p = REPO_ROOT / rel
        assert p.is_file() and len(p.read_text(encoding="utf-8").strip()) > 200

    issue_tpl = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "seed_team_feedback.yml"
    assert issue_tpl.is_file()
    parsed = yaml.safe_load(issue_tpl.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    assert parsed.get("name") and parsed.get("description") and isinstance(parsed.get("body"), list)

    # Guard against accidental binary video or large GIF files in docs/launch
    launch_dir = REPO_ROOT / "docs" / "launch"
    for f in launch_dir.rglob("*"):
        if f.is_file():
            assert f.suffix.lower() not in {".mp4", ".mov", ".webm", ".avi", ".mkv"}
            if f.suffix.lower() == ".gif":
                assert f.stat().st_size < 512 * 1024
