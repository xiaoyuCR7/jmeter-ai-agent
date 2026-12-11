import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.core.config import settings
from app.services import report_retention, trial_run
from app.services.ai.agent.tool_registry import ErrorCategory, Tool, ToolRegistry
from app.services.ai.agents.analysis_agent import AnalysisAgent


def test_report_retention_orphan_cutoff_uses_utc_timestamp(tmp_path, monkeypatch):
    run_dir = tmp_path / "orphan_run"
    run_dir.mkdir()
    html_dir = run_dir / "html"
    html_dir.mkdir()
    (html_dir / "index.html").write_text("<html>report</html>", encoding="utf-8")

    # Set directory mtime to 2 hours before naive UTC cutoff
    cutoff_naive_utc = datetime(2026, 6, 1, 12, 0, 0)
    stale_ts = (cutoff_naive_utc - timedelta(hours=2)).replace(tzinfo=timezone.utc).timestamp()
    os.utime(run_dir, (stale_ts, stale_ts))

    monkeypatch.setattr(report_retention, "_has_valid_provenance_marker", lambda _p: True)
    pruned, freed = report_retention._prune_orphan_dirs(
        known_ids=set(),
        cutoff=cutoff_naive_utc,
        include_jtl=False,
        reports_root=str(tmp_path),
    )
    assert pruned == 1
    assert freed > 0
    assert not html_dir.exists()


def test_tool_registry_timeout_marks_confirmation_tools_as_system_error(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TOOL_TIMEOUT_SECONDS", 0.02)
    registry = ToolRegistry()

    async def slow_read():
        await asyncio.sleep(0.2)
        return {"ok": True}

    async def slow_write():
        await asyncio.sleep(0.2)
        return {"ok": True}

    registry.register(
        Tool(
            name="slow_read",
            description="read",
            parameters={"type": "object", "properties": {}},
            handler=slow_read,
            risk="read",
        )
    )
    registry.register(
        Tool(
            name="slow_write",
            description="write",
            parameters={"type": "object", "properties": {}},
            handler=slow_write,
            risk="write",
        )
    )

    read_res = asyncio.run(registry.execute("slow_read", {}))
    assert read_res.success is False
    assert read_res.error_category == ErrorCategory.RETRYABLE

    from app.services.confirmations import confirmations

    async def always_approve(_name, _args, _details, approval_ticket_id=None):
        return SimpleNamespace(
            status="approved",
            via_ticket=False,
            allow_scripts_without_approval=False,
            env_fingerprint=None,
            plan_sha256=None,
        )

    monkeypatch.setattr(confirmations, "ask_with_policy", always_approve)
    write_res = asyncio.run(registry.execute("slow_write", {}))
    assert write_res.success is False
    assert write_res.error_category == ErrorCategory.SYSTEM_ERROR


def test_trial_run_read_samples_tolerates_non_integer_elapsed_time(tmp_path):
    jtl = tmp_path / "result.jtl"
    jtl.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testResults version="1.2">'
        '<httpSample t="bad" rc="200" rm="OK" lb="GET /ping" s="true">'
        "<responseData>ok</responseData>"
        "</httpSample>"
        "</testResults>",
        encoding="utf-8",
    )
    samples = trial_run.read_samples(str(jtl), secrets=[])
    assert len(samples) == 1
    assert samples[0]["elapsed_ms"] == 0
    assert samples[0]["success"] is True


def test_analysis_agent_sanitizes_fact_computation_error(monkeypatch):
    agent = AnalysisAgent(adapter=SimpleNamespace())

    async def broken_build(**_kwargs):
        raise RuntimeError("/secret/internal/path/failed")

    monkeypatch.setattr(agent, "_build_fact_sheet", broken_build)
    res = asyncio.run(agent.answer_from_evidence(module="mod1", user_task="why?"))
    assert res["success"] is False
    assert res["error"] == "Fact computation failed (RuntimeError)"
    assert "/secret/" not in res["error"]


def test_trial_run_read_samples_handles_double_minus_and_unicode_digits(tmp_path):
    jtl = tmp_path / "weird_elapsed.jtl"
    jtl.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testResults version="1.2">'
        '<httpSample t="--1" rc="200" rm="OK" lb="GET /a" s="true"><responseData>ok</responseData></httpSample>'
        '<httpSample t="\u00b2" rc="200" rm="OK" lb="GET /b" s="true"><responseData>ok</responseData></httpSample>'
        '<httpSample t="42" rc="200" rm="OK" lb="GET /c" s="true"><responseData>ok</responseData></httpSample>'
        "</testResults>",
        encoding="utf-8",
    )
    samples = trial_run.read_samples(str(jtl), secrets=[])
    assert [s["elapsed_ms"] for s in samples] == [0, 0, 42]


def test_report_retention_as_naive_utc_normalizes_local_naive_timestamps():
    local_now = datetime.now()
    utc_now = datetime.now(timezone.utc)
    delta = abs((report_retention._as_naive_utc(local_now) - report_retention._as_naive_utc(utc_now)).total_seconds())
    assert delta < 5.0


def test_run_mcp_benchmark_jmeter_blocks_off_allowlist_with_env_secrets(monkeypatch):
    import pytest
    from app.services.ai.agent.tools import benchmark
    from app.services.confirmations import approved_details
    from app.services.storage import store
    from app.services import mcp_benchmark

    def fake_resolve(url, skip_host_allowlist=False):
        if not skip_host_allowlist:
            raise ValueError("Host not in ALLOWED_TARGET_HOSTS")
        return url, ["93.184.216.34"]

    class FakeEnv:
        base_url = ""
        secret_keys = ["Authorization"]
        def revealed(self):
            return {"headers": {"Authorization": "Bearer top-secret"}}

    monkeypatch.setattr(mcp_benchmark, "resolve_and_validate_mcp_target_url", fake_resolve)
    monkeypatch.setattr("app.services.execution_lifecycle.active_environment", lambda _p: ("env-1", FakeEnv()))
    monkeypatch.setattr(store, "get_project", lambda _pid: SimpleNamespace(id="default"))

    token = approved_details.set({"via_ticket": True})
    try:
        with pytest.raises(ValueError, match="off-allowlist target"):
            asyncio.run(
                benchmark.run_mcp_benchmark(
                    target_url="https://off-allowlist.example.com/mcp",
                    tool_calls=[{"name": "ping", "arguments": {}}],
                    engine="jmeter",
                    project_id="default",
                )
            )
    finally:
        approved_details.reset(token)
