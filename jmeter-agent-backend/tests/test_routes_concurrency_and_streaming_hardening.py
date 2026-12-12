"""Regression tests for PR #80: template i18n, trial fix lock, SSE error frame, and MCP cancel shield."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api import execution_routes, mcp_routes, plan_routes
from app.main import app
from app.models.schemas import (
    ReportAnalysis,
    TestConfig,
    TestExecutionInfo as RunInfo,
    TestExecutionStatus as RunStatus,
    TestPlanInfo,
)
from app.services.storage import store


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.core.local_access.is_authorized", lambda _scope: True)
    return TestClient(app, base_url="http://localhost")


def test_get_templates_localizes_per_request(client):
    res_en = client.get("/api/v1/templates", headers={"Accept-Language": "en"})
    assert res_en.status_code == 200
    names_en = {item["id"]: item["name"] for item in res_en.json()}
    assert names_en["baseline"] == "Baseline test"

    res_zh = client.get("/api/v1/templates", headers={"Accept-Language": "zh-CN"})
    assert res_zh.status_code == 200
    names_zh = {item["id"]: item["name"] for item in res_zh.json()}
    assert names_zh["baseline"] == "基准测试"


@pytest.mark.asyncio
async def test_apply_trial_fix_uses_plan_save_lock(monkeypatch):
    pid = "plan_lock_80"
    store.test_plans[pid] = TestPlanInfo(
        id=pid,
        project_id="default",
        name="Lock Plan",
        jmx_path="lock.jmx",
        created_at=datetime.now(),
        test_config=TestConfig(test_type="baseline"),
        endpoints_count=1,
    )
    lock = await plan_routes._plan_save_lock(pid)
    entered = False

    def fake_apply(_plan, _fix_id):
        nonlocal entered
        entered = True
        assert lock.locked()
        return {"applied": True}

    monkeypatch.setattr(plan_routes.trial_run, "apply_fix", fake_apply)
    try:
        res = await plan_routes.apply_trial_fix(pid, 1)
        assert res == {"applied": True}
        assert entered is True
    finally:
        store.test_plans.pop(pid, None)


@pytest.mark.asyncio
async def test_ask_about_execution_stream_emits_error_frame_on_stream_crash(monkeypatch):
    class BoomAgent:
        async def stream(self, _fn):
            raise RuntimeError("adapter exploded")
            yield  # pragma: no cover

    monkeypatch.setattr(
        execution_routes,
        "_question_setup",
        AsyncMock(return_value=({}, "ctx", BoomAgent())),
    )
    resp = await execution_routes.ask_about_execution_stream(
        "exec_stream_80",
        execution_routes.RunQuestion(question="why slow?"),
        lang="en",
    )
    chunks = []
    async for chunk in resp.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
    joined = "".join(chunks)
    assert "data: " in joined
    payload = json.loads(joined.split("data: ", 1)[1].strip())
    assert payload["step"] == "error"
    assert "adapter exploded" in payload["message"]


@pytest.mark.asyncio
async def test_save_answer_tolerates_markdown_oserror(monkeypatch):
    eid = "exec_md_err_80"
    exe = RunInfo(
        id=eid,
        test_plan_id="plan_1",
        project_id="default",
        jmx_path="plan.jmx",
        status=RunStatus.COMPLETED,
        start_time=datetime.now(),
        ai_analysis=ReportAnalysis(
            overall_assessment="good",
            summary="ok",
            bottlenecks=[],
            recommendations=[],
            conclusion="ok",
            raw_analysis="ok",
        ),
    )
    store.set_execution(eid, exe)
    monkeypatch.setattr(execution_routes, "persist_execution", AsyncMock())

    def boom_markdown(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(execution_routes, "save_analysis_markdown", boom_markdown)
    try:
        result = SimpleNamespace(output="42 ms", analysis={})
        saved = await execution_routes._save_answer(eid, "p99?", result, {"total_tokens": 10})
        assert saved["answer"] == "42 ms"
    finally:
        store.executions.pop(eid, None)


@pytest.mark.asyncio
async def test_mcp_streamable_http_cancels_and_awaits_work_on_outer_cancel(monkeypatch):
    work_started = asyncio.Event()
    work_cleaned_up = asyncio.Event()

    async def slow_handle(_body, _session_id):
        work_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            work_cleaned_up.set()

    monkeypatch.setattr(mcp_routes.mcp_server, "is_http_session_closed", lambda _sid: False)
    monkeypatch.setattr(mcp_routes.mcp_server, "handle_request", slow_handle)

    class FakeRequest:
        headers = {}

        async def stream(self):
            yield b'{"jsonrpc":"2.0","id":1,"method":"ping"}'

        async def is_disconnected(self):
            return False

    task = asyncio.create_task(mcp_routes.mcp_streamable_http(FakeRequest()))
    await asyncio.wait_for(work_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert work_cleaned_up.is_set()


@pytest.mark.asyncio
async def test_apply_trial_fix_404_does_not_allocate_plan_save_lock():
    missing_id = "plan_nonexistent_80"
    plan_routes._plan_save_locks.pop(missing_id, None)
    with pytest.raises(plan_routes.HTTPException) as exc_info:
        await plan_routes.apply_trial_fix(missing_id, 1)
    assert exc_info.value.status_code == 404
    assert missing_id not in plan_routes._plan_save_locks
