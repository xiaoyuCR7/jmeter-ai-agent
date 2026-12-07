"""Tests for Slack/Feishu read-only IM channel adapters and Stage 3 hardening fixes."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import logging
from pathlib import Path
import sys
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.config import settings
from app.models.schemas import FactSheet
from app.services import im_channels, notifications
from app.services.ai.memory.validators import FactValidator
from benchmarks import run_ai_benchmark
from benchmarks.mock_targets import LocalUvicornServer


def _verify_feishu_sig(timestamp: str, secret: str, signature: str) -> bool:
    string_to_sign = f"{timestamp}\n{secret}"
    expected = base64.b64encode(
        hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    ).decode("utf-8")
    return hmac.compare_digest(expected, signature)


def test_slack_and_feishu_card_rendering(monkeypatch):
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", "feishu-signing-secret-xyz")
    slack = im_channels.SlackWebhookAdapter()
    feishu = im_channels.FeishuWebhookAdapter()

    # 1. Traditional JMeter + LLM SSE streaming metrics payload
    exec_payload = {
        "event": "test.completed",
        "delivery_id": "deliv-123",
        "execution_id": "exec-001",
        "project_id": "proj-ai",
        "test_plan_name": "LLM Gateway Load",
        "summary": {
            "p95_response_time": 420.5,
            "error_rate": 0.4,
            "throughput": 32.1,
            "streaming_metrics": {
                "kind": "llm_sse",
                "ttft_p95_ms": 185.0,
                "tpot_avg_ms": 12.4,
                "tokens_per_sec": 64.2,
                "stream_interruption_rate": 0.5,
            },
        },
        "requirements": {"verdict": "pass", "passed": 3, "failed": 0, "missing": 0},
        "suspect_commits": [{"sha": "abcdef1234567890", "title": "Tune KV cache batch size"}],
    }

    slack_body = slack.build_body("test.completed", exec_payload)
    assert "blocks" in slack_body and slack_body["text"]
    slack_json = json.dumps(slack_body, ensure_ascii=False)
    assert "✅ PASS" in slack_json
    assert "420.5ms" in slack_json
    assert "185ms" in slack_json
    assert "64.2 tok/s" in slack_json
    assert "0.5%" in slack_json
    assert "abcdef12" in slack_json

    feishu_body = feishu.build_body("test.completed", exec_payload)
    assert feishu_body["msg_type"] == "interactive"
    assert feishu_body["card"]["header"]["template"] == "green"
    assert "timestamp" in feishu_body and "sign" in feishu_body
    assert _verify_feishu_sig(feishu_body["timestamp"], "feishu-signing-secret-xyz", feishu_body["sign"])
    feishu_json = json.dumps(feishu_body, ensure_ascii=False)
    assert "185ms" in feishu_json
    assert "64.2 tok/s" in feishu_json
    assert "feishu-signing-secret-xyz" not in feishu_json

    # 2. goal.alert read-only Watchdog payload
    alert_payload = {
        "event": "goal.alert",
        "delivery_id": "deliv-alert-1",
        "goal_id": "goal-01",
        "goal_name": "Nightly Checkout Watch",
        "project_id": "proj-checkout",
        "execution_id": "exec-99",
        "gate_status": "fail",
        "summary_metrics": {"p95_response_time": 910.0, "error_rate": 4.2, "ttft_p95_ms": 510.0},
        "regression_findings": ["P95 regressed +85% vs baseline"],
        "suspect_commits": [{"sha": "deadbeef0011", "title": "Add sync lock on /checkout"}],
        "narrative": "Detected latency spike in /var/private/secret/app.py after commit deadbeef.",
    }
    slack_alert = json.dumps(slack.build_body("goal.alert", alert_payload), ensure_ascii=False)
    assert "⚠️ ALERT" in slack_alert
    assert "never auto-triggers load tests" in slack_alert
    assert "/var/private/secret" not in slack_alert
    assert "deadbeef" in slack_alert

    feishu_alert = feishu.build_body("goal.alert", alert_payload)
    assert feishu_alert["card"]["header"]["template"] == "orange"
    feishu_alert_txt = json.dumps(feishu_alert, ensure_ascii=False)
    assert "GoalRuntime 绝不自动发起压测" in feishu_alert_txt
    assert "/var/private/secret" not in feishu_alert_txt


def test_feishu_and_slack_response_validation():
    feishu = im_channels.FeishuWebhookAdapter()
    slack = im_channels.SlackWebhookAdapter()

    assert feishu.check_response(200, '{"code": 0, "msg": "success"}')[0] is True
    ok, msg = feishu.check_response(200, '{"code": 19021, "msg": "sign match fail"}')
    assert ok is False and "19021" in msg

    ok2, msg2 = feishu.check_response(200, '{"StatusCode": 19024, "StatusMessage": "Key Words Not Found"}')
    assert ok2 is False and "19024" in msg2

    assert slack.check_response(200, "ok")[0] is True
    assert slack.check_response(200, '{"ok": true}')[0] is True
    assert slack.check_response(200, '{"ok": false, "error": "invalid_payload"}')[0] is False


@pytest.mark.asyncio
async def test_im_delivery_ssrf_redirects_logging_and_partial_retry(monkeypatch, caplog):
    slack_hits: list[dict] = []
    feishu_hits: list[dict] = []
    feishu_fail_once = {"fail": True}
    redirect_target_hits: list[str] = []

    app = FastAPI()

    @app.post("/services/T00/B00/SLACK_SECRET_TOKEN_999")
    async def slack_endpoint(request: Request):
        slack_hits.append(await request.json())
        return JSONResponse({"ok": True})

    @app.post("/open-apis/bot/v2/hook/FEISHU_PATH_SECRET_888")
    async def feishu_endpoint(request: Request):
        body = await request.json()
        feishu_hits.append(body)
        if feishu_fail_once["fail"]:
            # Feishu semantic error on HTTP 200 -> must fail without retry storm
            return JSONResponse({"code": 19021, "msg": "sign match fail"})
        return JSONResponse({"code": 0, "msg": "success"})

    @app.post("/redirect-hook")
    async def redirect_hook():
        return RedirectResponse(url="/redirect-target", status_code=302)

    @app.post("/redirect-target")
    async def redirect_target():
        redirect_target_hits.append("hit")
        return JSONResponse({"ok": True})

    server = LocalUvicornServer(app)
    base_url = await server.start()

    monkeypatch.setattr(notifications, "RETRY_DELAYS", ())
    monkeypatch.setattr(settings, "WEBHOOK_URL", None)
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", f"{base_url}/services/T00/B00/SLACK_SECRET_TOKEN_999")
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_URL", f"{base_url}/open-apis/bot/v2/hook/FEISHU_PATH_SECRET_888")
    monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", "MY_SUPER_FEISHU_SECRET_777")
    monkeypatch.setattr(settings, "IM_NOTIFY_EVENTS", ["test.completed", "goal.alert"])

    try:
        # 1. Private IP blocked when WEBHOOK_ALLOW_PRIVATE_IPS=False
        monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", False)
        blocked_res = await notifications.send_goal_event(
            "goal.alert",
            {"goal_id": "g-ssrf", "goal_name": "SSRF Test", "gate_status": "fail"},
        )
        assert blocked_res["delivered"] is False
        assert set(blocked_res["failed_destinations"]) == {"im:slack", "im:feishu"}
        assert slack_hits == [] and feishu_hits == []

        # 2. Cloud metadata IP blocked even when WEBHOOK_ALLOW_PRIVATE_IPS=True
        monkeypatch.setattr(settings, "WEBHOOK_ALLOW_PRIVATE_IPS", True)
        monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "https://169.254.169.254/latest/meta-data/")
        meta_ok = await notifications._deliver_im_adapter(
            im_channels.SlackWebhookAdapter(),
            "goal.alert",
            {"goal_id": "g-meta"},
            subject_id="g-meta",
        )
        assert meta_ok is False

        # 3. 3xx redirect refused (never follows redirect)
        monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", f"{base_url}/redirect-hook")
        redir_ok = await notifications._deliver_im_adapter(
            im_channels.SlackWebhookAdapter(),
            "goal.alert",
            {"goal_id": "g-redir"},
            subject_id="g-redir",
        )
        assert redir_ok is False
        assert redirect_target_hits == []

        # 4. Partial failure + only_destinations targeted retry (zero duplicate to Slack)
        monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", f"{base_url}/services/T00/B00/SLACK_SECRET_TOKEN_999")
        with caplog.at_level(logging.INFO, logger=notifications.logger.name):
            first_res = await notifications.send_goal_event(
                "goal.alert",
                {
                    "goal_id": "g-partial",
                    "goal_name": "Checkout Watch",
                    "gate_status": "fail",
                    "summary_metrics": {"p95_response_time": 600.0},
                },
                subject_id="g-partial",
            )

        assert first_res["delivered"] is False
        assert first_res["attempted"] == 2
        assert first_res["succeeded"] == 1
        assert first_res["succeeded_destinations"] == ["im:slack"]
        assert first_res["failed_destinations"] == ["im:feishu"]
        assert len(slack_hits) == 1
        assert len(feishu_hits) == 1
        assert _verify_feishu_sig(
            feishu_hits[0]["timestamp"],
            "MY_SUPER_FEISHU_SECRET_777",
            feishu_hits[0]["sign"],
        )

        # Retry ONLY failed destination ("im:feishu")
        feishu_fail_once["fail"] = False
        retry_res = await notifications.send_goal_event(
            "goal.alert",
            {
                "goal_id": "g-partial",
                "goal_name": "Checkout Watch",
                "gate_status": "fail",
                "summary_metrics": {"p95_response_time": 600.0},
            },
            subject_id="g-partial",
            delivery_id=first_res["delivery_id"],
            only_destinations=first_res["failed_destinations"],
        )
        assert retry_res["delivered"] is True
        assert retry_res["attempted"] == 1
        assert retry_res["succeeded_destinations"] == ["im:feishu"]
        assert len(slack_hits) == 1  # Slack was NOT re-notified
        assert len(feishu_hits) == 2

        # 5. Assert zero secret / path token leak in logs and config_warnings
        log_dump = "\n".join(caplog.messages)
        assert "SLACK_SECRET_TOKEN_999" not in log_dump
        assert "FEISHU_PATH_SECRET_888" not in log_dump
        assert "MY_SUPER_FEISHU_SECRET_777" not in log_dump

        monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "http://hooks.slack.example/services/A/B/SECRET_IN_WARN")
        monkeypatch.setattr(settings, "FEISHU_WEBHOOK_SECRET", None)
        warns = "\n".join(notifications.config_warnings())
        assert "hooks.slack.example" in warns
        assert "SECRET_IN_WARN" not in warns
        assert "FEISHU_WEBHOOK_SECRET" in warns
    finally:
        await server.stop()


def test_key_metrics_preserves_streaming_metrics():
    summary = {
        "total_requests": 100,
        "avg_response_time": 210.0,
        "p95_response_time": 410.0,
        "p99_response_time": 520.0,
        "error_rate": 0.0,
        "throughput": 25.0,
        "streaming_metrics": {
            "kind": "llm_sse",
            "ttft_percentiles": {"p50": 90.0, "p95": 180.0, "p99": 220.0},
            "tpot_avg_ms": 11.5,
            "tokens_per_sec": 72.3,
            "stream_interruption_rate": 0.0,
        },
    }
    km = notifications._key_metrics(summary)
    assert km["streaming_metrics"] == {
        "kind": "llm_sse",
        "ttft_p95_ms": 180.0,
        "tpot_avg_ms": 11.5,
        "tokens_per_sec": 72.3,
        "stream_interruption_rate": 0.0,
    }


def test_validator_baseline_ttft_when_current_run_has_no_streaming_metrics():
    """When current FactSheet has no TTFT, baseline TTFT claims must validate against baseline extra_values."""
    fact = FactSheet(
        execution_id="exec-no-stream",
        module="api",
        jtl_path="result.jtl",
        total_requests=100,
        error_count=0,
        error_rate=0.0,
        avg_response_time=120.0,
        min_response_time=40.0,
        max_response_time=300.0,
        throughput=50.0,
        percentiles={"p50": 110.0, "p95": 240.0, "p99": 290.0},
        streaming_metrics=None,
    )
    extra = {"baseline": {"overall": {"ttft_p95": [125.0]}}}
    validator = FactValidator()

    ok_res = validator.validate("Current P95 240ms; baseline TTFT P95 125ms.", fact, extra_values=extra)
    assert ok_res.is_valid is True, ok_res
    assert ok_res.missing_fields == []
    assert ok_res.mismatches == []

    bad_res = validator.validate("Current P95 240ms; baseline TTFT P95 40ms.", fact, extra_values=extra)
    assert bad_res.is_valid is False
    assert any(m["metric"] == "ttft_p95" and m["scope"] == "baseline" for m in bad_res.mismatches)


def test_benchmark_jtl_prometheus_and_repro_redaction(tmp_path: Path):
    # 1. JTL URL column path/query token redaction
    jtl_file = tmp_path / "result.jtl"
    with jtl_file.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timeStamp", "elapsed", "label", "responseCode", "success", "URL"])
        writer.writerow(["1700000000000", "120", "llm_sse", "200", "true", "https://gw.example.com:8443/v1/key-SECRET123/chat?token=abc"])
    run_ai_benchmark._sanitize_jtl_urls(jtl_file)
    jtl_text = jtl_file.read_text(encoding="utf-8")
    assert "https://gw.example.com:8443" in jtl_text
    assert "SECRET123" not in jtl_text
    assert "token=abc" not in jtl_text

    # 2. Prometheus error URL path/query redaction
    err_clean = run_ai_benchmark._sanitize_urls_in_text(
        "ConnectError while calling https://prom.internal:9090/secret-tenant/api/v1/query?auth=xyz"
    )
    assert "https://prom.internal:9090" in err_clean
    assert "secret-tenant" not in err_clean
    assert "auth=xyz" not in err_clean

    # 3. Reproduction command redacts custom --prompt / --tool-args-json by default
    args_llm = SimpleNamespace(
        mode="llm-sse",
        model="gpt-4o-mini",
        protocol="openai_sse",
        prompt="Confidential customer prompt payload",
        max_tokens=64,
        api_key_env="BENCH_KEY",
        tool_name="t",
        tool_args_json="{}",
        session_mode="reuse_session",
        concurrency_steps="1,4",
        duration=5.0,
        ramp_up=0.0,
        prometheus_url="",
        include_literal_inputs=False,
    )
    repro_redacted = run_ai_benchmark._build_repro_command(args_llm, "out")
    assert "Confidential customer prompt payload" not in repro_redacted
    assert "<PROMPT>" in repro_redacted

    args_llm.include_literal_inputs = True
    repro_literal = run_ai_benchmark._build_repro_command(args_llm, "out")
    assert "Confidential customer prompt payload" in repro_literal

    args_mcp = SimpleNamespace(
        mode="mcp",
        model="",
        protocol="openai_sse",
        prompt="",
        max_tokens=64,
        api_key_env="",
        tool_name="query_db",
        tool_args_json='{"tenant_secret": "s3cr3t"}',
        session_mode="reuse_session",
        concurrency_steps="1,4",
        duration=5.0,
        ramp_up=0.0,
        prometheus_url="",
        include_literal_inputs=False,
    )
    repro_mcp_redacted = run_ai_benchmark._build_repro_command(args_mcp, "out")
    assert "s3cr3t" not in repro_mcp_redacted
    assert "<TOOL_ARGS_JSON>" in repro_mcp_redacted


def test_watchdog_suspect_commit_fields_malformed_urls_and_feishu_retry_classification():
    slack = im_channels.SlackWebhookAdapter()
    feishu = im_channels.FeishuWebhookAdapter()

    # Production-shaped Watchdog suspect_commits using git_sha + commit_message, plus malformed URL
    alert_payload = {
        "event": "goal.alert",
        "goal_id": "goal-prod-shape",
        "goal_name": "Bad URL http://[invalid/secret Watch",
        "gate_status": "fail",
        "suspect_commits": [
            {"git_sha": "cafe12349999", "commit_message": "Fix pool leak on http://[broken/path"}
        ],
    }
    slack_txt = json.dumps(slack.build_body("goal.alert", alert_payload), ensure_ascii=False)
    feishu_txt = json.dumps(feishu.build_body("goal.alert", alert_payload), ensure_ascii=False)
    assert "cafe1234" in slack_txt and "Fix pool leak" in slack_txt
    assert "cafe1234" in feishu_txt and "Fix pool leak" in feishu_txt
    assert "[redacted-url]" in slack_txt

    # Malformed URL in Prometheus diagnostics must not crash
    assert "[redacted-url]" in run_ai_benchmark._sanitize_urls_in_text("Error at http://[invalid/path")

    # Malformed/truncated JSON rejected by Feishu check_response
    assert feishu.check_response(200, '{"code": 19021, "msg": "truncated')[0] is False

    # Structured retry classification covers both code and StatusCode
    assert feishu.is_retryable_response(200, '{"StatusCode": 11232, "StatusMessage": "rate limited"}') is True
    assert feishu.is_retryable_response(200, '{"code": 9499, "msg": "throttled"}') is True
    assert feishu.is_retryable_response(200, '{"code": 19021, "msg": "sign match fail"}') is False
