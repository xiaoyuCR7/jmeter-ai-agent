#!/usr/bin/env python3
"""90-second self-contained product demo runner for jmeter-ai-agent.

Runs four deterministic acts entirely against local loopback (127.0.0.1:0) mock
targets with zero external network calls, zero Java/JMeter dependency, and zero
API keys:

  Act 1: LLM SSE streaming load test (c=1 vs c=4) triggering a >2x TTFT P95 knee.
  Act 2: FactValidator catching a fabricated low-TTFT claim vs passing a verified report.
  Act 3: PolicyEvaluator denying a production host and requiring approval for over-budget load.
  Act 4: Deterministic PR Gate Markdown comment + Slack Block Kit & Feishu Card previews.

Usage:
  python3 docs/launch/demo_90s_runner.py
  python3 docs/launch/demo_90s_runner.py --fast --json-output /tmp/demo.json
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "jmeter-agent-backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _prepare_isolated_env() -> Path:
    """Point DB and artifact directories at a throwaway folder before importing app.*."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="jmeter-demo-90s-"))
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{(tmp_dir / 'demo.db').as_posix()}"
    os.environ["BASE_DIR"] = str(tmp_dir)
    os.environ["TEST_PLANS_DIR_DEFAULT"] = str(tmp_dir / "test_plans")
    os.environ["REPORTS_DIR_DEFAULT"] = str(tmp_dir / "reports")
    os.environ["AI_MODELS_CONFIG_FILE"] = str(tmp_dir / "ai_models_config.json")
    os.environ["LOG_FILE"] = "off"
    return tmp_dir


def _sanitize_recursive(value: Any, sanitizer: Any) -> Any:
    if isinstance(value, str):
        return sanitizer(value)
    if isinstance(value, list):
        return [_sanitize_recursive(item, sanitizer) for item in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_recursive(v, sanitizer) for k, v in value.items()}
    return value


def _fmt_ms(val: Any) -> str:
    if isinstance(val, (int, float)):
        return f"{val:.2f}ms"
    return "N/A"


async def run_demo(tmp_dir: Path, *, fast: bool) -> dict[str, Any]:
    from app.models.db import get_engine, init_db
    from app.models.schemas import (
        FactSheet,
        TestExecutionInfo,
        TestExecutionStatus,
    )
    from app.services.ai.memory.fact_ledger import fact_ledger
    from app.services.ai.memory.hypothesis_ledger import hypothesis_ledger
    from app.services.ai.memory.validators import FactValidator
    from app.services.engines.async_stream_engine import AsyncStreamEngine
    from app.services.im_channels import FeishuWebhookAdapter, SlackWebhookAdapter
    from app.services.jmeter.report_parser import ReportParser
    from app.services.policy import PolicyConfig, PolicyEvaluator
    from app.services.pr_reporter import _sanitize_markdown_text, build_pr_comment
    from app.services.storage import store
    from benchmarks.mock_targets import (
        LocalUvicornServer,
        MockLLMConfig,
        create_mock_llm_app,
    )
    from benchmarks.run_ai_benchmark import detect_ttft_knee, safe_endpoint_label

    await init_db()

    try:
        step_duration = 1.2 if fast else 2.5
        mock_cfg = MockLLMConfig(
            base_ttft_ms=25.0,
            knee_concurrency=3,
            knee_delay_step_ms=140.0,
            tpot_ms=6.0 if fast else 10.0,
            output_tokens=5 if fast else 8,
        )

        # ── Act 1: LLM SSE Stepped Concurrency (c=1 vs c=4) ──────────────────
        print("\n=== Act 1: LLM SSE Streaming Load Test (c=1 vs c=4 TTFT Knee) ===")
        step_records: list[dict[str, Any]] = []
        knee_exec_id = "demo-llm-c4"
        knee_summary = None
        knee_jtl_path = ""
        knee_workload_path = ""

        engine = AsyncStreamEngine()
        parser = ReportParser()

        async with LocalUvicornServer(create_mock_llm_app(mock_cfg)) as server:
            target_url = f"{server.base_url}/v1/chat/completions"
            endpoint_label = safe_endpoint_label(target_url)
            for conc in (1, 4):
                exec_id = f"demo-llm-c{conc}"
                run_dir = tmp_dir / "runs" / exec_id
                run_dir.mkdir(parents=True, exist_ok=True)
                workload_path = run_dir / "snapshot.workload.json"
                workload_spec = {
                    "workload_kind": "llm_sse",
                    "target_endpoint": endpoint_label,
                    "protocol": "openai_sse",
                    "model": "demo-local-llm",
                    "prompts": ["Explain why TTFT spikes under KV-cache queueing."],
                    "max_tokens": mock_cfg.output_tokens,
                    "concurrency": conc,
                    "duration_seconds": step_duration,
                    "ramp_up_seconds": 0.0,
                    "first_token_timeout_seconds": 10.0,
                    "request_timeout_seconds": 15.0,
                }
                workload_path.write_text(json.dumps(workload_spec, indent=2), encoding="utf-8")
                info = await engine.execute(
                    str(workload_path),
                    exec_id,
                    runtime_headers={},
                    runtime_target_url=target_url,
                )
                jtl_path = Path(info.report_dir) / "result.jtl"
                summary = parser.parse_jtl(str(jtl_path))
                sm = summary.streaming_metrics
                ttft_p95 = (
                    sm.ttft_percentiles.get("p95")
                    if sm and sm.ttft_percentiles
                    else None
                )
                rec = {
                    "concurrency": conc,
                    "total_requests": summary.total_requests,
                    "metrics": {
                        "p95": summary.p95_response_time or (summary.percentiles or {}).get("p95"),
                        "error_rate": summary.error_rate,
                        "throughput": summary.throughput,
                        "ttft_p95": ttft_p95,
                        "tpot_avg": sm.tpot_avg_ms if sm else None,
                        "tokens_per_sec": sm.tokens_per_sec if sm else None,
                        "stream_interruption_rate": sm.stream_interruption_rate if sm else 0.0,
                    },
                }
                step_records.append(rec)
                print(
                    f"  c={conc}: requests={summary.total_requests}, "
                    f"TTFT P95={_fmt_ms(ttft_p95)}, "
                    f"Tokens/s={rec['metrics']['tokens_per_sec']}, "
                    f"Error={summary.error_rate:.2f}%"
                )
                if conc == 4:
                    knee_summary = summary
                    knee_jtl_path = str(jtl_path)
                    knee_workload_path = str(workload_path)

        knee_info = detect_ttft_knee(step_records, mode="demo")
        print(
            f"  -> TTFT Knee detected={knee_info['detected']} at c={knee_info['knee_concurrency']}: "
            f"{knee_info['reason']}"
        )

        assert knee_summary is not None, "Act 1 failed to produce c=4 summary"

        # ── Act 2: Deterministic FactValidator Self-Check ────────────────────
        print("\n=== Act 2: FactValidator Catching Hallucinated Metrics ===")
        fact = FactSheet(
            execution_id=knee_exec_id,
            module="llm_sse",
            jtl_path=knee_jtl_path,
            total_requests=knee_summary.total_requests,
            error_count=int(round(knee_summary.total_requests * knee_summary.error_rate / 100.0)),
            error_rate=knee_summary.error_rate,
            avg_response_time=knee_summary.avg_response_time,
            min_response_time=knee_summary.min_response_time,
            max_response_time=knee_summary.max_response_time,
            throughput=knee_summary.throughput,
            percentiles=knee_summary.percentiles or {},
            streaming_metrics=knee_summary.streaming_metrics,
        )
        await fact_ledger.save(fact)

        actual_p95 = knee_summary.p95_response_time or (knee_summary.percentiles or {}).get("p95") or 0.0
        actual_ttft_p95 = (
            (knee_summary.streaming_metrics.ttft_percentiles or {}).get("p95", 0.0)
            if knee_summary.streaming_metrics
            else 0.0
        )
        actual_tps = knee_summary.throughput

        fabricated_text = (
            "Under c=4 concurrency, P95 latency stayed at 12.0ms with TTFT P95 10.0ms "
            "and throughput reached 9999.0 TPS."
        )
        verified_text = (
            f"Under c=4 concurrency, measured P95 latency was {actual_p95:.2f}ms, "
            f"TTFT P95 was {actual_ttft_p95:.2f}ms, and throughput was {actual_tps:.2f} TPS."
        )

        validator = FactValidator()
        fabricated_res = validator.validate(fabricated_text, fact)
        verified_res = validator.validate(verified_text, fact)
        print(
            f"  Fabricated report -> is_valid={fabricated_res.is_valid}, "
            f"mismatches={len(fabricated_res.mismatches)}"
        )
        print(
            f"  Verified report   -> is_valid={verified_res.is_valid}, "
            f"mismatches={len(verified_res.mismatches)}"
        )

        # ── Act 3: Policy-as-Code Guardrail ──────────────────────────────────
        print("\n=== Act 3: PolicyEvaluator (Prod Deny + Over-Budget Approval Gate) ===")
        policy = PolicyConfig(
            allowed_hosts=["staging.api.internal", "127.0.0.1"],
            denied_hosts=["*.prod.*", "prod.api.example.com"],
            max_threads=50,
            max_duration_seconds=300,
            auto_approve_tools=["run_llm_benchmark"],
            allowed_api_key_envs=["BENCH_LLM_API_KEY"],
        )
        evaluator = PolicyEvaluator(policy)

        prod_decision = evaluator.evaluate(
            "run_llm_benchmark",
            {
                "project_id": "demo-proj",
                "target_url": "https://prod.api.example.com/v1/chat/completions",
                "model": "gpt-4o-mini",
                "concurrency": 4,
                "duration_seconds": 30,
            },
        )
        over_budget_decision = evaluator.evaluate(
            "run_llm_benchmark",
            {
                "project_id": "demo-proj",
                "target_url": "https://staging.api.internal/v1/chat/completions",
                "model": "gpt-4o-mini",
                "concurrency": 200,
                "duration_seconds": 30,
            },
        )
        print(f"  Prod target   -> action={prod_decision.action} ({prod_decision.matched_rule}): {prod_decision.reason}")
        print(
            f"  Over-budget   -> action={over_budget_decision.action} "
            f"({over_budget_decision.matched_rule}): {over_budget_decision.reason}"
        )

        # ── Act 4: PR Gate Comment + Slack & Feishu Card Preview ─────────────
        print("\n=== Act 4: Deterministic PR Comment + Slack / Feishu Read-Only Cards ===")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        store.executions[knee_exec_id] = TestExecutionInfo(
            id=knee_exec_id,
            project_id="demo-proj",
            test_plan_id="demo-llm-sse",
            status=TestExecutionStatus.COMPLETED,
            jmx_path=knee_workload_path or "demo-llm-sse.jmx",
            report_dir="runs/demo-llm-c4",
            log_path="runs/demo-llm-c4/run.log",
            start_time=now - timedelta(seconds=step_duration),
            end_time=now,
            summary=knee_summary,
            context_snapshot={"engine": "async_stream", "git": {"branch": "main", "git_sha": "demo90s001"}},
        )
        pr_report = await build_pr_comment(knee_exec_id, test_plan_id="demo-llm-sse")
        pr_markdown = str(pr_report.get("markdown") or "")

        im_payload = {
            "event": "test.completed",
            "project_id": "demo-proj",
            "execution_id": knee_exec_id,
            "test_plan_name": "demo-llm-sse",
            "summary": {
                "p95_response_time": actual_p95,
                "error_rate": knee_summary.error_rate,
                "throughput": actual_tps,
                "streaming_metrics": {
                    "ttft_p95_ms": actual_ttft_p95,
                    "tpot_avg_ms": knee_summary.streaming_metrics.tpot_avg_ms if knee_summary.streaming_metrics else None,
                    "tokens_per_sec": knee_summary.streaming_metrics.tokens_per_sec if knee_summary.streaming_metrics else None,
                    "stream_interruption_rate": (
                        knee_summary.streaming_metrics.stream_interruption_rate
                        if knee_summary.streaming_metrics
                        else 0.0
                    ),
                },
            },
            "requirements": {
                "verdict": "fail" if knee_info["detected"] else "pass",
                "passed": 1,
                "failed": 1 if knee_info["detected"] else 0,
            },
        }
        slack_body = SlackWebhookAdapter().build_body("test.completed", im_payload)
        feishu_body = FeishuWebhookAdapter().build_body("test.completed", im_payload)
        print(
            f"  PR Comment length={len(pr_markdown)} chars, "
            f"marker_present={'<!-- jmeter-ai-agent:pr-report:' in pr_markdown}"
        )
        print(
            f"  Slack Block Kit blocks={len(slack_body.get('blocks', []))}, "
            f"Feishu msg_type={feishu_body.get('msg_type')}"
        )

        output = {
            "mode": "fast" if fast else "standard",
            "act1_llm_sse_knee": {
                "steps": step_records,
                "knee": knee_info,
            },
            "act2_fact_validator": {
                "fabricated_report_valid": fabricated_res.is_valid,
                "fabricated_mismatches": list(fabricated_res.mismatches),
                "verified_report_valid": verified_res.is_valid,
                "verified_mismatches": list(verified_res.mismatches),
            },
            "act3_policy_guardrail": {
                "prod_deny_decision": {
                    "action": prod_decision.action,
                    "matched_rule": prod_decision.matched_rule,
                    "reason": prod_decision.reason,
                },
                "over_budget_decision": {
                    "action": over_budget_decision.action,
                    "matched_rule": over_budget_decision.matched_rule,
                    "reason": over_budget_decision.reason,
                },
            },
            "act4_pr_and_im_preview": {
                "pr_comment_has_marker": "<!-- jmeter-ai-agent:pr-report:" in pr_markdown,
                "pr_comment_preview": pr_markdown[:600],
                "slack_has_blocks": isinstance(slack_body.get("blocks"), list) and len(slack_body["blocks"]) > 0,
                "feishu_has_card": feishu_body.get("msg_type") == "interactive" and isinstance(feishu_body.get("card"), dict),
                "slack_block_count": len(slack_body.get("blocks") or []),
                "feishu_msg_type": feishu_body.get("msg_type"),
            },
        }
        return _sanitize_recursive(output, _sanitize_markdown_text)
    finally:
        await fact_ledger.close()
        await hypothesis_ledger.close()
        await get_engine().dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the 90-second jmeter-ai-agent product demo.")
    parser.add_argument("--fast", action="store_true", help="Use shorter step durations for CI/quick smoke.")
    parser.add_argument("--json-output", type=str, default="", help="Optional path to write sanitized JSON summary.")
    args = parser.parse_args()

    tmp_dir = _prepare_isolated_env()
    try:
        result = asyncio.run(run_demo(tmp_dir, fast=args.fast))
        if args.json_output:
            out_path = Path(args.json_output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"\nDemo JSON summary written to {out_path.name}")
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
