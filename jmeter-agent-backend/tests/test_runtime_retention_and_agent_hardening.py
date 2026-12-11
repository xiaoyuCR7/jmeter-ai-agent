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
