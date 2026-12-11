import pytest

from app.services.ai.agent.tools import benchmark
from app.services.jmeter import load_variants, mcp_template
from app.services.jmeter.report_parser import ReportParser
from app.services.jmeter.sla_engine import SLAThreshold


def test_benchmark_validate_tool_calls_rejects_non_finite_weight():
    for bad in (float("inf"), float("nan"), True, False):
        with pytest.raises(ValueError, match="weight"):
            benchmark._validate_mcp_tool_calls([{"name": "ping", "weight": bad}])


@pytest.mark.asyncio
async def test_benchmark_entrypoints_reject_non_finite_numeric_args():
    with pytest.raises(ValueError, match="concurrency"):
        await benchmark.run_llm_benchmark(target_url="https://example.com", model="m", concurrency=float("inf"), duration_seconds=10)
    with pytest.raises(ValueError, match="duration_seconds"):
        await benchmark.run_llm_benchmark(target_url="https://example.com", model="m", concurrency=1, duration_seconds=float("nan"))
    with pytest.raises(ValueError, match="timeout_seconds"):
        await benchmark.inspect_mcp_server(target_url="https://example.com", timeout_seconds=float("inf"))
    with pytest.raises(ValueError, match="duration_seconds"):
        await benchmark.generate_mcp_test_plan(
            target_url="https://example.com",
            tool_calls=[{"name": "ping"}],
            concurrency=1,
            duration_seconds=float("inf"),
        )
    with pytest.raises(ValueError, match="concurrency"):
        await benchmark.run_mcp_benchmark(
            target_url="https://example.com",
            tool_calls=[{"name": "ping"}],
            concurrency=float("nan"),
            duration_seconds=10,
        )


def test_mcp_template_rejects_non_finite_weight():
    with pytest.raises(ValueError, match="weight"):
        mcp_template.generate_mcp_jmx(
            "https://127.0.0.1:8000/mcp",
            [{"name": "ping", "weight": float("inf")}],
        )


def test_report_parser_safe_int_rejects_bool():
    assert ReportParser._safe_int(True, default=0) == 0
    assert ReportParser._safe_int(False, default=7) == 7
    assert ReportParser._safe_int("42", default=0) == 42


def test_sla_threshold_rejects_bool_values():
    rule = SLAThreshold(metric="error_rate", operator="lt", value=1.0)
    assert rule.validation_error(True) != ""
    bad_rule = SLAThreshold(metric="error_rate", operator="lt", value=True)  # type: ignore[arg-type]
    assert bad_rule.validation_error(0.5) != ""


def test_load_variants_total_threads_handles_malformed_xml_and_superscript():
    assert load_variants.total_threads(b"<jmeterTestPlan><broken") == 0
    xml = b"""<jmeterTestPlan><hashTree><ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">\xc2\xb2</stringProp></ThreadGroup></hashTree></jmeterTestPlan>"""
    assert load_variants.total_threads(xml) == 0
