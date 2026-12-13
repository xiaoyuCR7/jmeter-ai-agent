"""Regression tests for execution_routes async/path hardening and trial_run XML/TOCTOU guards."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import execution_routes
from app.core.config import settings
from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services import trial_run


@pytest.mark.asyncio
async def test_download_analysis_report_validates_id_and_blocks_symlinks(tmp_path, monkeypatch):
    with pytest.raises(HTTPException) as exc_bad:
        await execution_routes.download_analysis_report("../bad")
    assert exc_bad.value.status_code == 400

    reports_dir = tmp_path / "reports"
    run_dir = reports_dir / "exec-1"
    run_dir.mkdir(parents=True)
    outside = tmp_path / "secret.md"
    outside.write_text("secret", encoding="utf-8")
    link = run_dir / "ai_analysis.md"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(reports_dir))
    exec_info = TestExecutionInfo(
        id="exec-1",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        report_dir=str(run_dir),
        status=TestExecutionStatus.COMPLETED,
    )
    monkeypatch.setattr(execution_routes, "_get_execution_async", AsyncMock(return_value=exec_info))

    with pytest.raises(HTTPException) as exc_link:
        await execution_routes.download_analysis_report("exec-1")
    assert exc_link.value.status_code == 404


@pytest.mark.asyncio
async def test_live_view_uses_async_execution_lookup(monkeypatch):
    exec_info = TestExecutionInfo(
        id="exec-live-1",
        project_id="proj-1",
        test_plan_id="plan-1",
        jmx_path="/tmp/plan.jmx",
        status=TestExecutionStatus.RUNNING,
    )
    async_getter = AsyncMock(return_value=exec_info)
    monkeypatch.setattr(execution_routes, "_get_execution_async", async_getter)
    monkeypatch.setattr(execution_routes.store, "get_test_plan", lambda _pid: None)

    view = await execution_routes.get_execution_live("exec-live-1")
    assert view["execution_id"] == "exec-live-1"
    async_getter.assert_awaited_once()


def test_trial_run_converts_malformed_xml_to_value_error():
    bad_xml = b"<jmeterTestPlan><unclosed>"
    with pytest.raises(ValueError, match="Invalid JMX XML"):
        trial_run.trial_copy(bad_xml)
    with pytest.raises(ValueError, match="Invalid JMX XML"):
        trial_run.outline(bad_xml)
    with pytest.raises(ValueError, match="Invalid JMX XML"):
        trial_run.with_json_extractor(bad_xml, "Login", "token", "$.token")


def test_trial_run_apply_fix_detects_toctou_modification(tmp_path, monkeypatch):
    jmx = tmp_path / "plan.jmx"
    original = b"<jmeterTestPlan/>"
    jmx.write_bytes(original)
    plan = SimpleNamespace(id="plan-toctou", jmx_path=str(jmx))

    def fake_current(_plan):
        # Mutate the file right after _current verifies sha256 to simulate a TOCTOU race.
        jmx.write_bytes(b"<jmeterTestPlan><!-- modified --></jmeterTestPlan>")
        return {
            "sha256": hashlib.sha256(original).hexdigest(),
            "fixes": [
                {
                    "applicable": True,
                    "sampler": "Login",
                    "variable": "token",
                    "expression": "$.token",
                    "action": "add",
                }
            ],
        }

    monkeypatch.setattr(trial_run, "_current", fake_current)
    with pytest.raises(trial_run.TrialOutdated):
        trial_run.apply_fix(plan, 0)
