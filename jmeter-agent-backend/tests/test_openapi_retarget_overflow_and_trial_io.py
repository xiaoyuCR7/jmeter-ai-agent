import asyncio
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.schemas import APIEndpoint, TestConfig, TestType
from app.services import execution_lifecycle, requirements, storage, trial_run
from app.services.jmeter import environment as environment_for_run
from app.services.jmeter import executor, load_variants
from app.services.jmeter.jmx_generator import JMXGenerator, MAX_LOAD_STEPS, load_shape
from app.services.openapi_importer import OpenAPIImporter


@pytest.mark.asyncio
async def test_openapi_importer_rejects_non_slash_or_protocol_relative_paths():
    importer = OpenAPIImporter()
    for bad_path in ("http://169.254.169.254/latest/meta-data/", "//evil.example/v1", "relative/path"):
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Bad Paths", "version": "1.0.0"},
            "servers": [{"url": "https://api.example.com"}],
            "paths": {
                bad_path: {
                    "get": {"summary": "probe", "responses": {"200": {"description": "ok"}}}
                }
            },
        }
        result = await importer.import_from_dict(spec)
        assert result.success is False
        assert "OpenAPI path must start with a single '/'" in (result.error or "")


def test_openapi_importer_ignores_vendor_extension_keys_in_paths():
    importer = OpenAPIImporter()
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Vendor Ext", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {
            "x-internal": True,
            "/health": {
                "get": {"summary": "health", "responses": {"200": {"description": "ok"}}}
            },
        },
    }
    parsed = importer._parse_spec(spec, source_url=None)
    assert len(parsed.endpoints) == 1
    assert parsed.endpoints[0].path == "/health"


def test_environment_retargets_absolute_url_in_sampler_path():
    jmx = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="Plan" enabled="true">
      <elementProp name="TestPlan.user_defined_variables" elementType="Arguments"/>
    </TestPlan>
    <hashTree>
      <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="AbsReq" enabled="true">
        <stringProp name="HTTPSampler.domain"></stringProp>
        <stringProp name="HTTPSampler.port"></stringProp>
        <stringProp name="HTTPSampler.protocol"></stringProp>
        <stringProp name="HTTPSampler.path">https://prod.example.com/v1/orders?page=2#top</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""
    rewritten, note = environment_for_run.apply(
        jmx,
        {"name": "staging", "base_url": "http://staging.example.com:8080/v2", "headers": {}, "variables": {}},
        ["https://prod.example.com/v1"],
    )
    assert note is None or "保持不变" not in note
    root = ET.fromstring(rewritten)
    sampler = root.find(".//HTTPSamplerProxy")
    assert sampler is not None
    path_prop = sampler.find("./stringProp[@name='HTTPSampler.path']")
    assert path_prop is not None
    assert path_prop.text == "http://staging.example.com:8080/v2/orders?page=2#top"


def test_planned_seconds_and_run_timeout_reject_huge_or_non_ascii_durations(tmp_path):
    huge_jmx = (
        b"<jmeterTestPlan><hashTree><ThreadGroup>"
        b"<boolProp name='ThreadGroup.scheduler'>true</boolProp>"
        b"<stringProp name='ThreadGroup.duration'>" + b"9" * 400 + b"</stringProp>"
        b"<stringProp name='ThreadGroup.delay'>0</stringProp>"
        b"</ThreadGroup></hashTree></jmeterTestPlan>"
    )
    assert load_variants.planned_seconds(huge_jmx) is None

    non_decimal_jmx = (
        "<jmeterTestPlan><hashTree><ThreadGroup>"
        "<boolProp name='ThreadGroup.scheduler'>true</boolProp>"
        "<stringProp name='ThreadGroup.duration'>²</stringProp>"
        "<stringProp name='ThreadGroup.delay'>0</stringProp>"
        "</ThreadGroup></hashTree></jmeterTestPlan>"
    ).encode("utf-8")
    assert load_variants.planned_seconds(non_decimal_jmx) is None

    long_jmx = (
        b"<jmeterTestPlan><hashTree><ThreadGroup>"
        b"<boolProp name='ThreadGroup.scheduler'>true</boolProp>"
        b"<stringProp name='ThreadGroup.duration'>999999999</stringProp>"
        b"<stringProp name='ThreadGroup.delay'>0</stringProp>"
        b"</ThreadGroup></hashTree></jmeterTestPlan>"
    )
    jmx_file = tmp_path / "long.jmx"
    jmx_file.write_bytes(long_jmx)
    timeout = executor.run_timeout(str(jmx_file))
    assert timeout == 7 * 24 * 3600


def test_load_shape_and_target_rps_validate_bounds():
    too_many_steps = TestConfig.model_construct(
        test_type=TestType.RAMP_UP,
        concurrent_users=(MAX_LOAD_STEPS + 1) * 10,
        step_users=10,
        step_duration=60,
        ramp_up_seconds=0,
        duration_seconds=60,
    )
    with pytest.raises(ValueError, match="exceeding maximum"):
        load_shape(too_many_steps)

    inf_stability = TestConfig.model_construct(
        test_type=TestType.STABILITY,
        concurrent_users=10,
        ramp_up_seconds=5,
        duration_seconds=60,
        stability_hours=float("inf"),
    )
    with pytest.raises(ValueError, match="stability_hours"):
        load_shape(inf_stability)

    overflow_rps = TestConfig.model_construct(
        test_type=TestType.BASELINE,
        concurrent_users=1,
        ramp_up_seconds=0,
        duration_seconds=10,
        target_rps=1e308,
    )
    gen = JMXGenerator()
    endpoint = APIEndpoint(name="health", method="GET", path="/health")
    with pytest.raises(ValueError, match="target_rps"):
        gen.generate_basic_jmx([endpoint], overflow_rps, base_url="http://example.com")


def test_requirements_reject_bool_value_and_guard_infinite_gap():
    with pytest.raises(ValueError):
        requirements.RequirementItem(id="req-bool", metric="p95", operator="lte", value=True)  # type: ignore[arg-type]

    req_set = requirements.PerformanceRequirements(
        items=[requirements.RequirementItem(id="req-1", metric="p95", operator="lte", value=1e-308)]
    )
    summary = SimpleNamespace(
        success=None,
        p95_response_time=1e308,
        total_requests=10,
        error_rate=0.0,
        throughput=10.0,
        average_response_time=10.0,
        p99_response_time=1e308,
        transactions=[],
        time_series=[],
        diagnostics=None,
    )
    evaluation = requirements.evaluate(req_set, summary)
    assert evaluation.items[0].status == "fail"
    assert evaluation.items[0].gap_pct is None


@pytest.mark.asyncio
async def test_trial_run_offloads_env_apply_and_snapshot_write_to_thread(monkeypatch, tmp_path):
    jmx_path = tmp_path / "plan.jmx"
    jmx_path.write_bytes(
        b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan><hashTree>
  <TestPlan testclass="TestPlan" testname="P" enabled="true"/>
  <hashTree>
    <ThreadGroup testclass="ThreadGroup" testname="TG" enabled="true">
      <elementProp name="ThreadGroup.main_controller" elementType="LoopController">
        <stringProp name="LoopController.loops">1</stringProp>
      </elementProp>
      <stringProp name="ThreadGroup.num_threads">5</stringProp>
      <stringProp name="ThreadGroup.ramp_time">1</stringProp>
    </ThreadGroup>
    <hashTree/>
  </hashTree>
</hashTree></jmeterTestPlan>"""
    )

    plan = SimpleNamespace(id="plan-1", project_id="proj-1", jmx_path=str(jmx_path), name="Plan")
    active = SimpleNamespace(
        id="env-1",
        name="staging",
        kind="testing",
        base_url="http://staging.example.com",
        secret_keys=[],
        revealed=lambda: {"name": "staging", "base_url": "http://staging.example.com", "headers": {}, "variables": {}},
    )
    project = SimpleNamespace(
        id="proj-1",
        environments=SimpleNamespace(environments=[active]),
        environment=SimpleNamespace(base_url="http://staging.example.com"),
    )

    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    fake_executor = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(error_message="")),
        cleanup_failed=MagicMock(return_value=False),
    )

    monkeypatch.setattr(trial_run.settings, "REPORTS_DIR_DEFAULT", str(tmp_path / "reports"))
    monkeypatch.setattr(trial_run.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(storage.store, "get_project", lambda _pid: project)
    monkeypatch.setattr(execution_lifecycle, "active_environment", lambda _proj: ("env-1", active))
    monkeypatch.setattr(execution_lifecycle, "check_environment_limits", lambda *a, **k: None)
    monkeypatch.setattr(trial_run.environment_for_run, "apply", lambda content, *a, **k: (content, None))
    monkeypatch.setattr(executor, "get_executor", lambda: fake_executor)

    result = await trial_run.run(plan, confirm_production=False)
    assert isinstance(result, dict)
    assert any(name in ("apply", "<lambda>") for name in to_thread_calls)
    assert "_write_snapshot" in to_thread_calls
