"""Tests for Zero-LLM-Key headless mode and new MCP tools (trial_run_plan, verify_report_claims)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import settings
from app.models.schemas import (
    APIEndpoint,
    DetailedTestSummary,
    ProjectInfo,
    TestConfig as LoadConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
)
from app.services.ai.agent.tools.evidence import verify_report_claims
from app.services.ai.agent.tools.jmeter import plan_run_preview, trial_run_plan
from app.services.ai.memory import fact_ledger
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.mcp_server import MCPServer
from app.services.policy import PolicyConfig, PolicyEvaluator
from app.services.post_run import _has_usable_llm_config, finish_run
from app.services.storage import store


def _make_summary() -> DetailedTestSummary:
    return DetailedTestSummary(
        total_requests=1000,
        avg_response_time=45.0,
        min_response_time=10.0,
        max_response_time=300.0,
        error_rate=0.5,
        throughput=82.5,
        received_bytes_per_sec=10240.0,
        sent_bytes_per_sec=2048.0,
        percentiles={"p50": 40.0, "p90": 85.0, "p95": 120.0, "p99": 210.0},
    )


def _create_plan(
    tmp_path: Path,
    monkeypatch,
    *,
    host: str = "staging.example.com",
    threads: int = 800,
    with_script: bool = False,
) -> TestPlanInfo:
    plans_dir = tmp_path / "test_plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    xml_text = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name="GET /health", method="GET", path="/health")],
        LoadConfig(test_type="baseline", concurrent_users=threads, duration_seconds=30),
        f"http://{host}",
    )
    if with_script:
        snippet = (
            '<JSR223PreProcessor guiclass="TestBeanGUI" testclass="JSR223PreProcessor" '
            'testname="Sign" enabled="true">'
            '<stringProp name="script">println("hi")</stringProp>'
            '</JSR223PreProcessor><hashTree/>'
        )
        idx = xml_text.rfind("</hashTree>")
        assert idx > 0
        xml_text = xml_text[:idx] + snippet + xml_text[idx:]

    plan_id = f"plan_{host.replace('.', '_')}_{threads}"
    jmx_path = plans_dir / f"{plan_id}.jmx"
    jmx_path.write_text(xml_text, encoding="utf-8")

    now = datetime.now(timezone.utc)
    proj = ProjectInfo(id="proj_s1", name="Stage1", created_at=now, updated_at=now)
    store.projects[proj.id] = proj
    plan = TestPlanInfo(
        id=plan_id,
        project_id=proj.id,
        name="Checkout Plan",
        jmx_path=str(jmx_path),
        test_config=LoadConfig(test_type="baseline", concurrent_users=threads, duration_seconds=30),
        endpoints_count=1,
        created_at=now,
    )
    store.test_plans[plan.id] = plan
    return plan


# ── 1. Zero-LLM-Key headless graceful skip ──────────────────────────────


@pytest.mark.asyncio
async def test_finish_run_skips_llm_cleanly_in_headless_zero_key_mode(monkeypatch, caplog):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "AUTO_ANALYSIS_ENABLED", True)
    monkeypatch.setattr("app.core.config.get_all_model_configs", lambda: [])

    assert _has_usable_llm_config() is False

    execution = TestExecutionInfo(
        id="exec_zero_llm_1",
        test_plan_id="plan_1",
        jmx_path="plan_1.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=_make_summary(),
    )

    write_mock = AsyncMock()
    record_mock = AsyncMock()
    monkeypatch.setattr("app.services.post_run._write_analysis", write_mock)
    monkeypatch.setattr("app.services.post_run.record_facts", record_mock)

    with caplog.at_level(logging.INFO, logger="app.services.post_run"):
        await finish_run(execution)

    write_mock.assert_not_awaited()
    record_mock.assert_awaited_once_with(execution)
    assert execution.report_status != "failed"
    assert execution.report_error is None
    assert "Zero-LLM-Key mode skipped backend post-run LLM analysis" in caplog.text


@pytest.mark.asyncio
async def test_finish_run_runs_llm_in_headless_when_key_configured(monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "AUTO_ANALYSIS_ENABLED", True)
    monkeypatch.setattr(
        "app.core.config.get_all_model_configs",
        lambda: [{"id": "gpt-4o", "model": "gpt-4o", "adapter_type": "openai", "api_key": "sk-test", "enabled": True}],
    )
    monkeypatch.setattr("app.core.config.resolve_api_key", lambda key: key or "")

    assert _has_usable_llm_config("gpt-4o") is True

    execution = TestExecutionInfo(
        id="exec_with_llm_1",
        test_plan_id="plan_1",
        jmx_path="plan_1.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=_make_summary(),
    )

    write_mock = AsyncMock()
    record_mock = AsyncMock()
    monkeypatch.setattr("app.services.post_run._write_analysis", write_mock)
    monkeypatch.setattr("app.services.post_run.record_facts", record_mock)

    await finish_run(execution, ai_model="gpt-4o")

    write_mock.assert_awaited_once_with(execution, "gpt-4o")
    record_mock.assert_awaited_once_with(execution)


def test_dockerfile_sets_auto_analysis_disabled():
    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
    content = dockerfile.read_text(encoding="utf-8")
    assert 'AUTO_ANALYSIS_ENABLED="false"' in content


# ── 2. verify_report_claims MCP tool ────────────────────────────────────


@pytest.mark.asyncio
async def test_verify_report_claims_catches_hallucination_and_passes_truth(tmp_path):
    exec_id = "exec_verify_01"
    report_dir = tmp_path / "reports" / exec_id
    report_dir.mkdir(parents=True)
    jtl_path = report_dir / "result.jtl"
    jtl_path.write_text("timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n", encoding="utf-8")

    summary = _make_summary()
    execution = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan_verify",
        jmx_path="plan_verify.jmx",
        status=TestExecutionStatus.COMPLETED,
        report_dir=str(report_dir),
        summary=summary,
    )
    store.executions[exec_id] = execution
    try:
        fact = fact_ledger.compute_from_summary(
            summary=summary, execution_id=exec_id, jtl_path=str(jtl_path), module="plan_verify", version="v1"
        )
        with patch.object(fact_ledger, "load", AsyncMock(return_value=fact)):
            good_report = "整体 P95 为 120ms，P99 210ms，吞吐量 82.5 req/s，错误率 0.5%。"
            good_res = await verify_report_claims(exec_id, good_report)
            assert good_res["valid"] is True
            assert good_res["checked_claims"] >= 4
            assert good_res["mismatches"] == []

            bad_report = "整体 P95 为 50ms，吞吐量 500 req/s，错误率 0.5%。"
            bad_res = await verify_report_claims(exec_id, bad_report)
            assert bad_res["valid"] is False
            mismatch_metrics = {m["metric_name"] for m in bad_res["mismatches"]}
            assert "p95" in mismatch_metrics
            assert "throughput" in mismatch_metrics
    finally:
        store.executions.pop(exec_id, None)


# ── 3. trial_run_plan MCP tool + policy.py integration ──────────────────


def test_policy_trial_run_plan_allows_high_thread_staging_and_blocks_prod_or_scripts(tmp_path, monkeypatch):
    staging_plan = _create_plan(tmp_path, monkeypatch, host="staging.example.com", threads=1200)
    prod_plan = _create_plan(tmp_path, monkeypatch, host="prod.example.com", threads=10)
    script_plan = _create_plan(tmp_path, monkeypatch, host="staging.example.com", threads=10, with_script=True)

    evaluator = PolicyEvaluator(
        PolicyConfig(
            allowed_hosts=["staging.*"],
            denied_hosts=["prod.*"],
            max_threads=500,
            require_script_approval=True,
            auto_approve_tools=["trial_run_plan"],
        )
    )
    try:
        # 1200-thread staging plan is auto-approved for trial_run_plan (clamped to 1 thread / 1 iter)
        d_staging = evaluator.evaluate("trial_run_plan", {"plan_id": staging_plan.id})
        assert d_staging.action == "auto_approve", d_staging.reason

        # prod host is still hard-denied
        d_prod = evaluator.evaluate("trial_run_plan", {"plan_id": prod_plan.id})
        assert d_prod.action == "deny"
        assert d_prod.matched_rule == "denied_host"

        # unapproved JSR223 script still requires explicit approval
        d_script = evaluator.evaluate("trial_run_plan", {"plan_id": script_plan.id})
        assert d_script.action == "require_approval"
        assert d_script.matched_rule == "unapproved_script"
    finally:
        for pid in (staging_plan.id, prod_plan.id, script_plan.id):
            store.test_plans.pop(pid, None)
        store.projects.pop("proj_s1", None)


@pytest.mark.asyncio
async def test_trial_run_plan_mcp_registration_and_execution(tmp_path, monkeypatch):
    plan = _create_plan(tmp_path, monkeypatch, host="staging.example.com", threads=100)
    server = MCPServer()
    server.register_all_agent_tools()

    assert "trial_run_plan" in server._tools
    assert server._tools["trial_run_plan"].risk == "execute"
    assert "verify_report_claims" in server._tools
    assert server._tools["verify_report_claims"].risk == "read"

    # Verify initialize instructions reference both new tools
    init_resp = await server.handle_request(
        json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        })
    )
    instructions = init_resp["result"]["instructions"]
    assert "trial_run_plan" in instructions
    assert "verify_report_claims" in instructions

    fake_trial = {
        "status": "passed",
        "error": None,
        "duration_seconds": 0.4,
        "environment": "staging",
        "passed": 1,
        "failed": 0,
        "samples": [{"label": "GET /health", "code": "200", "success": True, "elapsed_ms": 22}],
    }
    try:
        with patch("app.services.trial_run.run", AsyncMock(return_value=fake_trial)):
            res = await trial_run_plan(plan.id)
        assert res["plan_id"] == plan.id
        assert res["status"] == "passed"
        assert res["passed"] == 1
        assert len(res["samples"]) == 1

        # Preview returns None when no scripts are present
        assert await plan_run_preview({"plan_id": plan.id}) is None
    finally:
        store.test_plans.pop(plan.id, None)
        store.projects.pop("proj_s1", None)


@pytest.mark.asyncio
async def test_has_usable_llm_config_handles_non_list_and_malformed_api_base(monkeypatch):
    monkeypatch.setattr("app.core.config.get_all_model_configs", lambda: None)
    assert _has_usable_llm_config() is False

    monkeypatch.setattr(
        "app.core.config.get_all_model_configs",
        lambda: [{"id": "bad", "model": "bad", "adapter_type": "openai_compatible", "api_base": "http://[::1", "enabled": True}],
    )
    monkeypatch.setattr("app.core.config.resolve_api_key", lambda key: "")
    assert _has_usable_llm_config("bad") is False


def test_trial_copy_bounds_nested_loop_controllers():
    from app.services.trial_run import trial_copy
    import xml.etree.ElementTree as ET

    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2">
  <hashTree>
    <TestPlan testname="P" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">50</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController">
          <boolProp name="LoopController.continue_forever">false</boolProp>
          <stringProp name="LoopController.loops">10</stringProp>
        </elementProp>
      </ThreadGroup>
      <hashTree>
        <LoopController testname="NestedForever" enabled="true">
          <boolProp name="LoopController.continue_forever">true</boolProp>
          <stringProp name="LoopController.loops">-1</stringProp>
        </LoopController>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>"""
    out = trial_copy(xml)
    root = ET.fromstring(out)
    nested = root.find(".//LoopController[@testname='NestedForever']")
    assert nested is not None
    props = {child.get("name"): child.text for child in nested}
    assert props["LoopController.loops"] == "1"
    assert props["LoopController.continue_forever"] == "false"


@pytest.mark.asyncio
async def test_verify_report_claims_catches_markdown_tables_and_baseline_confusion(tmp_path):
    from app.services.ai.memory.validators import FactValidator

    exec_id = "exec_verify_02"
    report_dir = tmp_path / "reports" / exec_id
    report_dir.mkdir(parents=True)
    jtl_path = report_dir / "result.jtl"
    jtl_path.write_text("timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n", encoding="utf-8")

    summary = _make_summary()
    fact = fact_ledger.compute_from_summary(
        summary=summary, execution_id=exec_id, jtl_path=str(jtl_path), module="plan_verify", version="v1"
    )

    # 1. Markdown key-value table with wrong P95 must be caught
    md_kv = "| Metric | Value |\n| --- | --- |\n| P95 | 999 ms |\n| Throughput | 82.5 req/s |"
    res_kv = FactValidator().validate(md_kv, fact)
    assert res_kv.is_valid is False
    assert len(res_kv.claims) == 2
    assert any(m["metric"] == "p95" and m["claimed"] == 999.0 for m in res_kv.mismatches)

    # 2. Markdown columnar table with wrong P95 must be caught
    md_col = "| Endpoint | P95 | Throughput |\n| --- | --- | --- |\n| GET /api | 999 ms | 82.5 req/s |"
    res_col = FactValidator().validate(md_col, fact)
    assert res_col.is_valid is False
    assert any(m["metric"] == "p95" and m["claimed"] == 999.0 for m in res_col.mismatches)

    # 3. Current-run overall claim in a comparison sentence must NOT be validated by baseline 500ms
    wrong_current = "Compared with the baseline, overall P95 is 500 ms."
    res_wrong = FactValidator().validate(wrong_current, fact, extra_values={"p95": [500.0]})
    assert res_wrong.is_valid is False
    assert any(m["metric"] == "p95" and m["claimed"] == 500.0 for m in res_wrong.mismatches)

    # 4. Explicitly attributed baseline claim IS accepted when metric matches
    good_baseline = "Baseline P95 is 500 ms, overall P95 is 120 ms."
    res_good = FactValidator().validate(good_baseline, fact, extra_values={"p95": [500.0]})
    assert res_good.is_valid is True

    # 5. Cross-metric baseline value (throughput=500) must NOT validate baseline P95=500ms
    cross_metric = "Baseline P95 is 500 ms, overall P95 is 120 ms."
    res_cross = FactValidator().validate(cross_metric, fact, extra_values={"throughput": [500.0]})
    assert res_cross.is_valid is False


@pytest.mark.asyncio
async def test_verify_report_claims_uses_real_evidence_schema_and_table_units(tmp_path):
    from app.services.ai.memory.validators import FactValidator
    from app.services.evidence import ExecutionEvidence
    from app.services.requirements import RequirementVerdict, RequirementEvaluation

    exec_id = "exec_verify_03"
    report_dir = tmp_path / "reports" / exec_id
    report_dir.mkdir(parents=True)
    jtl_path = report_dir / "result.jtl"
    jtl_path.write_text("timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n", encoding="utf-8")

    summary = _make_summary()
    execution = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan_verify",
        jmx_path="plan_verify.jmx",
        status=TestExecutionStatus.COMPLETED,
        report_dir=str(report_dir),
        summary=summary,
    )
    store.executions[exec_id] = execution
    fact = fact_ledger.compute_from_summary(
        summary=summary, execution_id=exec_id, jtl_path=str(jtl_path), module="plan_verify", version="v1"
    )

    # 1. Declared unit in metric cell: | P95 (s) | 0.12 | matches 120 ms
    md_sec = "| Metric | Value |\n| --- | --- |\n| P95 (s) | 0.12 |"
    res_sec = FactValidator().validate(md_sec, fact)
    assert res_sec.is_valid is True
    assert len(res_sec.claims) == 1

    # 2. Baseline | Current table validates baseline cell against baseline and current cell against fact
    md_cmp = "| Metric | Baseline | Current |\n| --- | --- | --- |\n| P95 | 500 ms | 120 ms |"
    res_cmp_ok = FactValidator().validate(md_cmp, fact, extra_values={"p95": [500.0]})
    assert res_cmp_ok.is_valid is True
    assert len(res_cmp_ok.claims) == 2

    md_cmp_bad = "| Metric | Baseline | Current |\n| --- | --- | --- |\n| P95 | 500 ms | 999 ms |"
    res_cmp_bad = FactValidator().validate(md_cmp_bad, fact, extra_values={"p95": [500.0]})
    assert res_cmp_bad.is_valid is False
    assert any(m["metric"] == "p95" and m["claimed"] == 999.0 for m in res_cmp_bad.mismatches)

    # 3. End-to-end verify_report_claims reads ExecutionEvidence.baseline['baseline']['deltas'] & requirements.items.expected
    fake_evidence = ExecutionEvidence(
        execution_id=exec_id,
        project_id="default",
        requirements=RequirementEvaluation(
            verdict="pass",
            passed=1,
            failed=0,
            missing=0,
            items=[
                RequirementVerdict(
                    id="R1",
                    scope="global",
                    metric="p95",
                    operator="lte",
                    expected=200.0,
                    actual=120.0,
                    status="pass",
                    description="P95 <= 200ms",
                    source="P95 <= 200ms",
                )
            ],
        ),
        baseline={
            "baseline": {
                "verdict": "improved",
                "deltas": [{"metric": "p95_response_time", "baseline": 500.0, "target": 120.0}],
                "transactions": [],
            },
            "previous": None,
        },
    )
    try:
        with patch.object(fact_ledger, "load", AsyncMock(return_value=fact)), \
             patch("app.services.evidence.build_evidence", AsyncMock(return_value=fake_evidence)):
            res = await verify_report_claims(
                exec_id,
                "Baseline P95 is 500 ms, requirement P95 is 200 ms, overall P95 is 120 ms.",
            )
            assert res["valid"] is True
            assert res["checked_claims"] == 3
            assert res["mismatches"] == []
    finally:
        store.executions.pop(exec_id, None)


@pytest.mark.asyncio
async def test_verify_report_claims_subject_scope_and_header_edge_cases(tmp_path):
    from app.services.ai.memory.validators import FactValidator
    from app.services.evidence import ExecutionEvidence
    from app.services.requirements import RequirementEvaluation, RequirementVerdict

    exec_id = "exec_verify_04"
    report_dir = tmp_path / "reports" / exec_id
    report_dir.mkdir(parents=True)
    jtl_path = report_dir / "result.jtl"
    jtl_path.write_text("timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n", encoding="utf-8")

    summary = _make_summary()
    execution = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan_verify",
        jmx_path="plan_verify.jmx",
        status=TestExecutionStatus.COMPLETED,
        report_dir=str(report_dir),
        summary=summary,
    )
    store.executions[exec_id] = execution
    fact = fact_ledger.compute_from_summary(
        summary=summary, execution_id=exec_id, jtl_path=str(jtl_path), module="plan_verify", version="v1"
    )
    fact.per_label = {"GET /slow": {"p95_response_time": 500.0}}

    structured = {
        "baseline": {"overall": {"p95": [200.0]}, "labels": {"GET /slow": {"p95": [500.0]}}},
        "previous": {"overall": {"p95": [800.0]}, "labels": {}},
        "requirement": {"overall": {"p95": [300.0]}, "labels": {}},
    }

    # 1. Per-request baseline (500ms) must NOT validate run-wide Baseline cell (overall baseline is 200ms)
    md_pool = "| Metric | Baseline | Current |\n| --- | --- | --- |\n| P95 | 500 ms | 120 ms |"
    assert FactValidator().validate(md_pool, fact, extra_values=structured).is_valid is False

    # 2. Previous-run value (800ms) must NOT validate Baseline cell
    md_prev_as_base = "| Metric | Baseline | Current |\n| --- | --- | --- |\n| P95 | 800 ms | 120 ms |"
    assert FactValidator().validate(md_prev_as_base, fact, extra_values=structured).is_valid is False

    # 3. "Current (vs. baseline)" checks against current run (120ms), NOT baseline (200ms)
    md_cur_vs = "| Metric | Current (vs. baseline) |\n| --- | --- |\n| P95 | 200 ms |"
    assert FactValidator().validate(md_cur_vs, fact, extra_values=structured).is_valid is False
    md_cur_vs_ok = "| Metric | Current (vs. baseline) |\n| --- | --- |\n| P95 | 120 ms |"
    assert FactValidator().validate(md_cur_vs_ok, fact, extra_values=structured).is_valid is True

    # 4. Non-metric column (Threads) is skipped when table declares Baseline/Current columns
    md_threads = "| Metric | Baseline | Current | Threads |\n| --- | --- | --- | --- |\n| P95 | 200 ms | 120 ms | 10 |"
    res_threads = FactValidator().validate(md_threads, fact, extra_values=structured)
    assert res_threads.is_valid is True
    assert len(res_threads.claims) == 2

    # 5. Value-column declared unit: Baseline (s) | Current (s)
    md_col_unit = "| Metric | Baseline (s) | Current (s) |\n| --- | --- | --- |\n| P95 | 0.2 | 0.12 |"
    assert FactValidator().validate(md_col_unit, fact, extra_values=structured).is_valid is True

    # 6. Current (overall) preserves overall scope (must reject endpoint-only 500ms)
    md_overall_col = "| Metric | Current (overall) |\n| --- | --- |\n| P95 | 500 ms |"
    assert FactValidator().validate(md_overall_col, fact, extra_values=structured).is_valid is False

    # 7. Prose: "Baseline overall P95 is 200 ms." & "P95 was 200 ms in the baseline." pass,
    #    while "Compared with the baseline, overall P95 is 200 ms." fails
    assert FactValidator().validate("Baseline overall P95 is 200 ms.", fact, extra_values=structured).is_valid is True
    assert FactValidator().validate("P95 was 200 ms in the baseline.", fact, extra_values=structured).is_valid is True
    assert FactValidator().validate("Compared with the baseline, overall P95 is 200 ms.", fact, extra_values=structured).is_valid is False

    # 8. Missing baseline evidence reports actual=None instead of current-run 120ms
    empty_extra = {"baseline": {"overall": {}, "labels": {}}, "previous": {"overall": {}, "labels": {}}, "requirement": {"overall": {}, "labels": {}}}
    res_missing = FactValidator().validate("Baseline P95 is 500 ms.", fact, extra_values=empty_extra)
    assert res_missing.is_valid is False
    assert res_missing.mismatches[0]["actual"] is None

    store.executions.pop(exec_id, None)


def test_validator_subject_reset_suffix_boundary_and_label_exclusion():
    """Cover CodeRabbit round-4 edge cases: current reset, suffix stop at next claim, vs-baseline intro, label exclusion."""
    from app.services.ai.memory.fact_ledger import FactSheet
    from app.services.ai.memory.validators import FactValidator

    fact = FactSheet(
        execution_id="exec-r4",
        module="m",
        version="v1",
        test_type="load",
        jtl_path="x.jtl",
        jtl_sha256="abc",
        total_requests=100,
        error_rate=0.0,
        avg_response_time=60.0,
        min_response_time=10.0,
        max_response_time=250.0,
        throughput=50.0,
        percentiles={"p50": 50.0, "p90": 90.0, "p95": 120.0, "p99": 180.0},
        per_label={
            "Previous Orders": {"p95_response_time": 140.0, "avg_response_time": 70.0, "error_rate": 0.0, "count": 50},
        },
    )
    comp = {
        "baseline": {"overall": {"p95": [500.0]}, "labels": {}},
        "previous": {"overall": {"p95": [800.0]}, "labels": {"Previous Orders": {"p95": [600.0]}}},
        "requirement": {"overall": {"p95": [200.0]}, "labels": {}},
    }
    validator = FactValidator()

    # 1. Explicit current subject resets attribution from earlier baseline mention.
    res_reset = validator.validate("Baseline P95 is 500 ms and current P95 is 777 ms.", fact, extra_values=comp)
    assert res_reset.is_valid is False
    assert len(res_reset.claims) == 2
    assert len(res_reset.mismatches) == 1
    assert res_reset.mismatches[0]["claimed"] == 777.0 and res_reset.mismatches[0]["actual"] == 120.0

    # 2. Suffix attribution stops before the next metric claim.
    res_stop = validator.validate("P95 is 777 ms and baseline P95 is 500 ms.", fact, extra_values=comp)
    assert res_stop.is_valid is False
    assert len(res_stop.claims) == 2
    assert len(res_stop.mismatches) == 1
    assert res_stop.mismatches[0]["claimed"] == 777.0 and res_stop.mismatches[0]["actual"] == 120.0

    # 2b. "Baseline measured P95 is 500 ms" keeps baseline subject; comma-free "Compared with the baseline P95 is 500 ms" fails.
    assert validator.validate("Baseline measured P95 is 500 ms.", fact, extra_values=comp).is_valid is True
    assert validator.validate("Compared with the baseline P95 is 500 ms.", fact, extra_values=comp).is_valid is False
    assert validator.validate("Current P95 is 500 ms vs baseline.", fact, extra_values=comp).is_valid is False

    # 3. "vs baseline P95 500 ms" preserves baseline subject for the second claim.
    res_vs = validator.validate("Current P95 is 120 ms vs baseline P95 500 ms.", fact, extra_values=comp)
    assert res_vs.is_valid is True

    # 4. Sampler label containing "Previous" does not trigger previous-run subject.
    res_lbl = validator.validate("Previous Orders P95 is 140 ms.", fact, extra_values=comp)
    assert res_lbl.is_valid is True
    res_lbl_prev = validator.validate("Previous Previous Orders P95 is 600 ms.", fact, extra_values=comp)
    assert res_lbl_prev.is_valid is True


@pytest.mark.asyncio
async def test_verify_report_claims_uses_matched_labels_and_full_baseline_summary(monkeypatch):
    """Verify matched_labels keying for requirements and full baseline summary per-label metrics."""
    from types import SimpleNamespace
    from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
    from app.services.ai.agent.tools.evidence import verify_report_claims
    from app.services.ai.memory.fact_ledger import FactSheet, fact_ledger
    from app.services.storage import store

    fact = FactSheet(
        execution_id="exec-r4-ev",
        module="m",
        version="v1",
        test_type="load",
        jtl_path="x.jtl",
        jtl_sha256="abc",
        total_requests=100,
        error_rate=0.0,
        avg_response_time=60.0,
        min_response_time=10.0,
        max_response_time=250.0,
        throughput=50.0,
        percentiles={"p50": 50.0, "p90": 90.0, "p95": 120.0, "p99": 180.0},
        per_label={
            "GET /checkout": {"p95_response_time": 110.0, "avg_response_time": 55.0, "error_rate": 0.0, "count": 100},
        },
    )
    cur_summary = DetailedTestSummary(
        total_requests=100,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=60.0,
        min_response_time=10.0,
        max_response_time=200.0,
        percentiles={"p50": 50.0, "p90": 90.0, "p95": 120.0, "p99": 180.0},
        throughput=50.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        per_label={
            "GET /checkout": {"p95_response_time": 110.0, "avg_response_time": 55.0, "error_rate": 0.0, "count": 100},
        },
    )
    bl_summary = DetailedTestSummary(
        total_requests=100,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=80.0,
        min_response_time=10.0,
        max_response_time=350.0,
        percentiles={"p50": 70.0, "p90": 150.0, "p95": 240.0, "p99": 320.0},
        throughput=40.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
        per_label={
            "GET /checkout": {"p95_response_time": 210.0, "avg_response_time": 95.0, "error_rate": 0.0, "count": 100},
        },
    )
    cur_exec = TestExecutionInfo(
        id="exec-r4-ev",
        project_id="proj-r4",
        test_plan_id="plan-r4",
        jmx_path="plan-r4.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=cur_summary,
    )
    bl_exec = TestExecutionInfo(
        id="exec-r4-bl",
        project_id="proj-r4",
        test_plan_id="plan-r4",
        jmx_path="plan-r4.jmx",
        status=TestExecutionStatus.COMPLETED,
        summary=bl_summary,
    )
    store.executions["exec-r4-ev"] = cur_exec
    store.executions["exec-r4-bl"] = bl_exec
    monkeypatch.setattr(fact_ledger, "load", AsyncMock(return_value=fact))

    fake_evidence = SimpleNamespace(
        requirements=SimpleNamespace(
            items=[
                SimpleNamespace(
                    metric="p95_response_time",
                    expected=250.0,
                    transaction="checkout",
                    matched_labels=["GET /checkout"],
                )
            ]
        ),
        throughput_cap=None,
        baseline={
            "baseline": {"execution_id": "exec-r4-bl", "deltas": [], "transactions": []},
            "previous": None,
        },
    )
    async def _fake_build(_exec, _summary):
        return fake_evidence

    import app.services.evidence as ev_mod
    monkeypatch.setattr(ev_mod, "build_evidence", _fake_build)
    try:
        report = (
            "GET /checkout target P95 is 250 ms. "
            "GET /checkout baseline P95 is 210 ms. "
            "GET /checkout P95 is 110 ms."
        )
        res = await verify_report_claims("exec-r4-ev", report)
        assert res["valid"] is True, res
        assert res["checked_claims"] == 3
    finally:
        store.executions.pop("exec-r4-ev", None)
        store.executions.pop("exec-r4-bl", None)


def test_fact_validator_measured_and_actual_table_headers():
    """Measured and Actual column headers still map to current-run values while Baseline Measured stays baseline."""
    from app.services.ai.memory.validators import FactValidator
    from app.services.ai.memory.fact_ledger import FactSheet

    fact = FactSheet(
        execution_id="exec-table-hdr",
        test_plan_id="plan-1",
        total_requests=1000,
        error_rate=0.0,
        avg_response_time=45.0,
        throughput=120.0,
        percentiles={"p95": 110.0, "p99": 200.0},
        per_label={},
    )
    comp = {"baseline": {"overall": {"p95": [300.0]}, "labels": {}}}
    validator = FactValidator()

    ok_table = (
        "| Metric | Measured (ms) | Actual (ms) | Baseline Measured (ms) |\n"
        "| --- | --- | --- | --- |\n"
        "| P95 | 110 | 110 | 300 |\n"
    )
    res_ok = validator.validate(ok_table, fact, extra_values=comp)
    assert res_ok.is_valid is True
    assert len(res_ok.claims) == 3

    bad_table = (
        "| Metric | Measured (ms) | Actual (ms) | Baseline Measured (ms) |\n"
        "| --- | --- | --- | --- |\n"
        "| P95 | 300 | 300 | 300 |\n"
    )
    res_bad = validator.validate(bad_table, fact, extra_values=comp)
    assert res_bad.is_valid is False
    assert len(res_bad.claims) == 3
    assert len(res_bad.mismatches) == 2


def test_fact_validator_earlier_current_does_not_override_later_baseline_suffix():
    """An earlier 'Current' marker must not prevent a later claim from honoring its 'in the baseline' suffix."""
    from app.services.ai.memory.validators import FactValidator
    from app.services.ai.memory.fact_ledger import FactSheet

    fact = FactSheet(
        execution_id="exec-later-suffix",
        test_plan_id="plan-1",
        total_requests=1000,
        error_rate=0.0,
        avg_response_time=45.0,
        throughput=120.0,
        percentiles={"p95": 110.0, "p99": 200.0},
        per_label={},
    )
    comp = {"baseline": {"overall": {"p95": [300.0], "p99": [500.0]}, "labels": {}}}
    validator = FactValidator()

    res = validator.validate(
        "Current P95 is 110 ms and P99 was 500 ms in the baseline.",
        fact,
        extra_values=comp,
    )
    assert res.is_valid is True
    assert len(res.claims) == 2

    res_wrong = validator.validate(
        "Current P95 is 110 ms and P99 was 200 ms in the baseline.",
        fact,
        extra_values=comp,
    )
    assert res_wrong.is_valid is False
    assert len(res_wrong.claims) == 2
    assert len(res_wrong.mismatches) == 1
    assert res_wrong.mismatches[0]["metric"] == "p99"


def test_fact_validator_preceding_suffix_and_auxiliary_actual_threads_header():
    """Preceding claim's suffix must not leak as next claim's prefix, and 'Actual Threads' is skipped."""
    from app.services.ai.memory.validators import FactValidator
    from app.services.ai.memory.fact_ledger import FactSheet

    fact = FactSheet(
        execution_id="exec-r6",
        test_plan_id="plan-1",
        total_requests=1000,
        error_rate=0.0,
        avg_response_time=45.0,
        throughput=120.0,
        percentiles={"p95": 110.0, "p99": 200.0},
        per_label={},
    )
    comp = {
        "baseline": {"overall": {"p95": [500.0], "p99": [900.0]}, "labels": {}},
        "previous": {"overall": {"p99": [350.0]}, "labels": {}},
    }
    validator = FactValidator()

    # Preceding claim's "in the baseline" suffix does not leak into P99 (current 200 ms)
    res_cur = validator.validate(
        "P95 was 500 ms in the baseline and P99 is 200 ms.",
        fact,
        extra_values=comp,
    )
    assert res_cur.is_valid is True
    assert len(res_cur.claims) == 2

    # Explicit prefix "and previous P99" still works
    res_prev = validator.validate(
        "P95 was 500 ms in the baseline and previous P99 was 350 ms.",
        fact,
        extra_values=comp,
    )
    assert res_prev.is_valid is True
    assert len(res_prev.claims) == 2

    # Auxiliary column "Actual Threads" is ignored while "Actual (ms)" is checked
    table = (
        "| Metric | Actual (ms) | Actual Threads |\n"
        "| --- | --- | --- |\n"
        "| P95 | 110 | 50 |\n"
    )
    res_tbl = validator.validate(table, fact, extra_values=comp)
    assert res_tbl.is_valid is True
    assert len(res_tbl.claims) == 1


def test_fact_validator_actual_value_headers_and_label_with_conjunction():
    """Actual Value / Measured Value headers work, and conjunctions inside sampler labels do not trim prefix."""
    from app.services.ai.memory.validators import FactValidator
    from app.services.ai.memory.fact_ledger import FactSheet

    fact = FactSheet(
        execution_id="exec-r7",
        test_plan_id="plan-1",
        total_requests=1000,
        error_rate=0.0,
        avg_response_time=45.0,
        throughput=120.0,
        percentiles={"p95": 110.0, "p99": 200.0},
        per_label={"Search and Filter": {"p99_response_time": 180.0}},
    )
    comp = {
        "baseline": {"overall": {"p95": [500.0]}, "labels": {}},
        "previous": {"overall": {}, "labels": {"Search and Filter": {"p99": [420.0]}}},
    }
    validator = FactValidator()

    table = (
        "| Metric | Actual Value (ms) | Measured Value (ms) | Actual Threads |\n"
        "| --- | --- | --- | --- |\n"
        "| P95 | 110 | 110 | 50 |\n"
    )
    res_tbl = validator.validate(table, fact, extra_values=comp)
    assert res_tbl.is_valid is True
    assert len(res_tbl.claims) == 2

    res_lbl = validator.validate(
        "P95 was 500 ms in the baseline and previous Search and Filter P99 was 420 ms.",
        fact,
        extra_values=comp,
    )
    assert res_lbl.is_valid is True
    assert len(res_lbl.claims) == 2
