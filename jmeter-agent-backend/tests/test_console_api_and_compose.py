"""Tests for read-only Console API, headless guard whitelist, docker-compose.yml, and static console security."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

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
from app.services.ai.memory.fact_ledger import fact_ledger
from app.services.confirmations import confirmations
from app.services.goal_runtime import GoalRuntime
from app.services.storage import store

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_console_api_headless_auth_and_zero_secret_path_leak(tmp_path, monkeypatch):
    await init_db()

    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["console-readonly-token-123"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "console-approval-token-999")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["localhost", "127.0.0.1", "jmeter-agent"])
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "https://hooks.slack.example/services/T1/B1/SECRET_SLACK_PATH")
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_URL", None)
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", "SECRET_FEISHU_SIGN_KEY")
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", "SECRET_GLOBAL_WEBHOOK_KEY")
    monkeypatch.setattr(settings, "WEBHOOK_ALLOWED_HOSTS", ["127.0.0.1", "localhost"])
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
    monkeypatch.setattr(settings, "GOAL_MIN_INTERVAL_SECONDS", 1)

    secret_dir_path = tmp_path / "private_host_dir"
    secret_dir_path.mkdir(parents=True, exist_ok=True)
    (secret_dir_path / "result.jtl").write_text(
        "timeStamp,elapsed,label,responseCode,success\n1700000000000,120,req,200,true\n",
        encoding="utf-8",
    )
    secret_host_dir = str(secret_dir_path)
    exec_id = "console-exec-001"
    start = datetime(2026, 12, 6, 10, 0, 0)
    summary = DetailedTestSummary(
        total_requests=120,
        avg_response_time=150.0,
        min_response_time=40.0,
        max_response_time=480.0,
        error_rate=0.5,
        throughput=24.0,
        received_bytes_per_sec=100.0,
        sent_bytes_per_sec=50.0,
        percentiles={"p50": 130.0, "p95": 310.0, "p99": 440.0},
        streaming_metrics=StreamingMetricsSummary(
            kind="llm_sse",
            ttft_avg_ms=95.0,
            ttft_percentiles={"p50": 85.0, "p95": 160.0, "p99": 210.0},
            tpot_avg_ms=11.0,
            tokens_per_sec=68.5,
            total_output_tokens=1400,
            stream_interruption_rate=0.0,
        ),
    )
    exe = TestExecutionInfo(
        id=exec_id,
        project_id="console-proj",
        test_plan_id="plan-console-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path=f"{secret_host_dir}/secret_plan.jmx",
        report_dir=f"{secret_host_dir}/reports/{exec_id}",
        log_path=f"{secret_host_dir}/jmeter.log",
        start_time=start,
        end_time=start + timedelta(seconds=10),
        summary=summary,
        context_snapshot={
            "engine": "async_stream",
            "git": {"branch": "main", "git_sha": "abcdef1234567890"},
        },
    )
    monkeypatch.setitem(store.executions, exec_id, exe)

    fact = FactSheet(
        execution_id=exec_id,
        module="llm_sse",
        jtl_path=f"{secret_host_dir}/result.jtl",
        total_requests=120,
        error_count=1,
        error_rate=0.5,
        avg_response_time=150.0,
        min_response_time=40.0,
        max_response_time=480.0,
        throughput=24.0,
        percentiles={"p50": 130.0, "p95": 310.0, "p99": 440.0},
        streaming_metrics=summary.streaming_metrics,
    )
    await fact_ledger.save(fact)

    # Create a pending ticket containing a secret api_key to verify recursive redaction
    ticket_id = await confirmations._create_ticket(
        tool_name="run_llm_benchmark",
        arguments={
            "project_id": "console-proj",
            "target_url": "https://staging.example.com/v1/chat",
            "api_key": "sk-SUPER_SECRET_KEY_12345",
        },
        details=None,
        reason="over budget",
        ttl_seconds=3600,
    )

    # Create a watch goal with an internal tokenized callback URL
    runtime = GoalRuntime()
    goal = await runtime.create_goal(
        name="Console Watch Goal",
        project_id="console-proj",
        interval_seconds=5,
        callback_url="http://127.0.0.1:9999/hook/INTERNAL_GOAL_CALLBACK_SECRET",
    )

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            # 1. Unauthenticated -> 401
            r_unauth = await client.get("/api/v1/console/overview")
            assert r_unauth.status_code == 401

            # 2. Regular MCP_API_TOKENS -> 200 on GET overview
            mcp_headers = {"Authorization": "Bearer console-readonly-token-123"}
            r_over = await client.get("/api/v1/console/overview?project_id=console-proj", headers=mcp_headers)
            assert r_over.status_code == 200, r_over.text
            over_data = r_over.json()
            assert over_data["service"]["deploy_mode"] == "headless"
            assert over_data["service"]["configured_im_channels"] == ["slack"]
            matched_exec = next(e for e in over_data["executions"] if e["id"] == exec_id)
            assert matched_exec["gate_status"] == "unevaluated"
            assert any(t["ticket_id"] == ticket_id for t in over_data["pending_approvals"])
            assert any(g["id"] == goal["id"] for g in over_data["watch_goals"])

            # 3. Regular MCP_API_TOKENS -> 200 on GET execution detail
            r_det = await client.get(f"/api/v1/console/executions/{exec_id}", headers=mcp_headers)
            assert r_det.status_code == 200, r_det.text
            det_data = r_det.json()
            assert det_data["execution"]["id"] == exec_id
            assert det_data["summary"]["streaming_metrics"]["ttft_p95_ms"] == 160.0
            assert det_data["git_context"]["head_sha"] == "abcdef123456"
            assert det_data["fact_sheet"] is not None
            assert "jtl_path" not in det_data["fact_sheet"]

            # 4. Unknown execution -> 404
            r_404 = await client.get("/api/v1/console/executions/nonexistent-id-999", headers=mcp_headers)
            assert r_404.status_code == 404

            # 5. POST to console paths must be rejected (403 by headless guard or 405)
            r_post = await client.post("/api/v1/console/overview", headers=mcp_headers)
            assert r_post.status_code in (403, 405)

            # 6. Full redaction audit across overview + detail payloads
            combined = json.dumps({"overview": over_data, "detail": det_data}, ensure_ascii=False)
            for forbidden in (
                secret_host_dir,
                "secret_plan.jmx",
                "callback_url_internal",
                "INTERNAL_GOAL_CALLBACK_SECRET",
                "SECRET_SLACK_PATH",
                "SECRET_FEISHU_SIGN_KEY",
                "SECRET_GLOBAL_WEBHOOK_KEY",
                "sk-SUPER_SECRET_KEY_12345",
                "console-readonly-token-123",
                "console-approval-token-999",
            ):
                assert forbidden not in combined, f"Leaked sensitive value in console API response: {forbidden}"
    finally:
        await runtime.update_status(goal["id"], "cancel")
        await confirmations.decide_ticket(ticket_id, approved=False)


def test_docker_compose_and_env_example_security_invariants():
    compose_path = REPO_ROOT / "docker-compose.yml"
    assert compose_path.is_file()
    raw_compose = compose_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_compose)

    services = data["services"]
    agent = services["jmeter-agent"]
    console = services["evidence-console"]

    # 1. jmeter-agent: 5 persistent volumes + loopback port + fail-closed MCP_API_TOKENS + no-new-privileges + console CORS origin
    assert "no-new-privileges:true" in (agent.get("security_opt") or [])
    assert all(str(p).startswith("127.0.0.1:") for p in agent["ports"])
    mcp_env = str(agent["environment"]["MCP_API_TOKENS"])
    assert ":?" in mcp_env, "MCP_API_TOKENS must fail closed with ${MCP_API_TOKENS:?...}"
    assert "jmeter-agent" in str(agent["environment"]["ALLOWED_HOSTS"])
    assert "http://localhost:8080" in str(agent["environment"]["CORS_ORIGINS"])

    mounts = [str(v) for v in agent["volumes"]]
    for target_vol in ("/app/data", "/app/reports", "/app/test_plans", "/app/test_data", "/app/capacity_searches"):
        assert any(f":{target_vol}" in m for m in mounts), f"Missing persistent volume {target_vol}"
    assert any(":/app/policy.yaml:ro" in m for m in mounts)

    # 2. evidence-console: opt-in ui profile, non-root nginx, loopback port, public-only mount (never exposes nginx.conf)
    assert console.get("profiles") == ["ui"]
    assert "nginx-unprivileged" in console["image"]
    assert "no-new-privileges:true" in (console.get("security_opt") or [])
    assert all(str(p).startswith("127.0.0.1:") for p in console["ports"])
    console_mounts = [str(v) for v in console["volumes"]]
    assert any("./deploy/console/public:/usr/share/nginx/html:ro" == m for m in console_mounts)
    assert not any("./deploy/console:/usr/share/nginx/html" in m for m in console_mounts)

    # 3. .env.example has zero hardcoded weak default tokens
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^MCP_API_TOKENS=\s*$", env_example, re.MULTILINE)
    assert re.search(r"^APPROVAL_API_TOKEN=\s*$", env_example, re.MULTILINE)


def test_static_console_zero_dom_xss_zero_storage_and_nginx_allowlist():
    app_js = (REPO_ROOT / "deploy" / "console" / "public" / "app.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "localStorage", "sessionStorage", "document.cookie"):
        assert forbidden not in app_js, f"Forbidden unsafe pattern found in console app.js: {forbidden}"
    assert "sessionGen" in app_js
    assert 'makeEl("button"' in app_js

    index_html = (REPO_ROOT / "deploy" / "console" / "public" / "index.html").read_text(encoding="utf-8")
    assert 'aria-labelledby="approvalModalTitle"' in index_html

    nginx_conf = (REPO_ROOT / "deploy" / "console" / "nginx.conf").read_text(encoding="utf-8")
    assert "resolver 127.0.0.11" in nginx_conf
    assert "$agent_upstream$request_uri" in nginx_conf
    assert "Content-Security-Policy" in nginx_conf
    assert "script-src 'self'" in nginx_conf
    assert "frame-ancestors 'none'" in nginx_conf
    assert "X-Frame-Options" in nginx_conf
    assert "X-Content-Type-Options" in nginx_conf
    assert "Referrer-Policy" in nginx_conf
    assert "location /api/" in nginx_conf and "return 403;" in nginx_conf
    assert "proxy_set_header Host jmeter-agent;" in nginx_conf
