"""Regression tests for PR #79: environment secret preservation, OriginGuard root_path, and console routes."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api import console_routes
from app.main import app
from app.middleware.local_guard import OriginGuardMiddleware
from app.models.schemas import (
    DetailedTestSummary,
    EnvironmentConfig,
    ProjectEnvironments,
    ProjectInfo,
    SECRET_MASK,
    TestExecutionInfo as RunInfo,
    TestExecutionStatus as RunStatus,
)
from app.services.storage import store


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.core.local_access.is_authorized", lambda _scope: True)
    return TestClient(app, base_url="http://localhost")


def _make_project_with_secret(pid: str = "proj_sec_79") -> ProjectInfo:
    env = EnvironmentConfig(
        id="env_src",
        name="Staging",
        base_url="https://api.example.com",
        headers={"Authorization": "Bearer super-secret-token"},
        variables={"API_KEY": "sk-secret-123"},
        secret_keys=["Authorization", "API_KEY"],
    )
    proj = ProjectInfo(
        id=pid,
        name="Secret Proj",
        environments=ProjectEnvironments(active_id="env_src", environments=[env]),
    )
    store.projects[pid] = proj
    return proj


def test_create_environment_copy_from_preserves_secret_keys_and_masks(client, monkeypatch):
    pid = "proj_copy_sec"
    _make_project_with_secret(pid)
    monkeypatch.setattr("app.api.project_routes._persist_project", AsyncMock())
    try:
        res = client.post(
            f"/api/v1/projects/{pid}/environments",
            json={
                "name": "Copy",
                "base_url": "https://api.example.com",
                "headers": {"Authorization": SECRET_MASK},
                "variables": {"API_KEY": SECRET_MASK},
                "copy_from": "env_src",
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["headers"]["Authorization"] == SECRET_MASK
        assert data["variables"]["API_KEY"] == SECRET_MASK
        assert "Authorization" in data["secret_keys"]
        assert "API_KEY" in data["secret_keys"]
    finally:
        store.projects.pop(pid, None)


def test_update_environment_cannot_unmask_retained_secrets(client, monkeypatch):
    pid = "proj_upd_sec"
    _make_project_with_secret(pid)
    monkeypatch.setattr("app.api.project_routes._persist_project", AsyncMock())
    try:
        # Case 1: echoing SECRET_MASK while clearing secret_keys must keep secrets masked
        res = client.put(
            f"/api/v1/projects/{pid}/environments/env_src",
            json={
                "headers": {"Authorization": SECRET_MASK},
                "variables": {"API_KEY": SECRET_MASK},
                "secret_keys": [],
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["headers"]["Authorization"] == SECRET_MASK
        assert data["variables"]["API_KEY"] == SECRET_MASK
        assert set(data["secret_keys"]) >= {"Authorization", "API_KEY"}

        # Case 2: omitting headers/variables while clearing secret_keys must keep secrets masked
        res2 = client.put(
            f"/api/v1/projects/{pid}/environments/env_src",
            json={"secret_keys": []},
        )
        assert res2.status_code == 200
        data2 = res2.json()
        assert data2["headers"]["Authorization"] == SECRET_MASK
        assert data2["variables"]["API_KEY"] == SECRET_MASK
        assert set(data2["secret_keys"]) >= {"Authorization", "API_KEY"}
    finally:
        store.projects.pop(pid, None)


@pytest.mark.asyncio
async def test_origin_guard_allows_same_origin_with_root_path():
    called = False

    async def inner(scope, receive, send):
        nonlocal called
        called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = OriginGuardMiddleware(inner)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("localhost", 8000),
        "root_path": "/jmeter",
        "path": "/jmeter/api/v1/projects",
        "query_string": b"",
        "headers": [
            (b"host", b"localhost:8000"),
            (b"origin", b"http://localhost:8000"),
        ],
    }
    await mw(scope, receive, send)
    assert called is True
    assert sent[0]["status"] == 200


def test_console_overview_rejects_invalid_project_id_with_400(client, monkeypatch):
    monkeypatch.setattr(console_routes.confirmations, "list_tickets", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes.db_store, "list_executions", AsyncMock(return_value=[]))
    res = client.get("/api/v1/console/overview", params={"project_id": "../bad/id"})
    assert res.status_code == 400


@pytest.mark.asyncio
async def test_console_execution_detail_syncs_gate_status_on_fallback_reeval(monkeypatch):
    eid = "exec_gate_sync_79"
    summary = DetailedTestSummary(
        total_requests=100,
        error_count=10,
        error_rate=10.0,
        avg_response_time=500.0,
        min_response_time=10.0,
        max_response_time=1200.0,
        throughput=50.0,
        received_bytes_per_sec=1000.0,
        sent_bytes_per_sec=500.0,
        percentiles={"90": 800.0, "95": 950.0, "99": 1100.0},
    )
    exe = RunInfo(
        id=eid,
        test_plan_id="plan_1",
        project_id="default",
        jmx_path="plan.jmx",
        status=RunStatus.COMPLETED,
        start_time=datetime.now(),
        summary=summary,
        ai_analysis=None,
    )
    store.set_execution(eid, exe)
    monkeypatch.setattr(
        console_routes.requirements_service,
        "get_requirements",
        AsyncMock(return_value={"rules": []}),
    )
    monkeypatch.setattr(
        console_routes.requirements_service,
        "evaluate_run",
        lambda *_a, **_kw: {"verdict": "fail", "passed": 0, "failed": 1, "untested": 0, "results": []},
    )
    monkeypatch.setattr(console_routes.fact_ledger, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(console_routes, "_load_execution_hypotheses", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes.pr_reporter, "build_pr_comment", AsyncMock(return_value={}))
    try:
        detail = await console_routes.get_console_execution_detail(eid)
        assert detail["requirements_verdict"]["verdict"] == "fail"
        assert detail["execution"]["gate_status"] == "fail"
    finally:
        store.executions.pop(eid, None)


@pytest.mark.asyncio
async def test_console_overview_preserves_db_ai_analysis_data_verdict(monkeypatch):
    eid = "exec_db_verdict_79"
    db_row = {
        "id": eid,
        "project_id": "default",
        "test_plan_id": "plan_1",
        "status": "completed",
        "start_time": datetime.now().isoformat(),
        "ai_analysis_data": {"requirements_verdict": {"verdict": "pass"}},
        "summary_data": {"total_requests": 10},
    }
    monkeypatch.setattr(console_routes.db_store, "list_executions", AsyncMock(return_value=[db_row]))
    monkeypatch.setattr(console_routes.confirmations, "list_tickets", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes.goal_runtime, "list_goals", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes, "_load_recent_hypotheses", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes, "_load_console_experiences", AsyncMock(return_value=[]))

    overview = await console_routes.get_console_overview(project_id="default", limit=20)
    matched = [r for r in overview["executions"] if r["id"] == eid]
    assert len(matched) == 1
    assert matched[0]["gate_status"] == "pass"


@pytest.mark.asyncio
async def test_console_overview_isolates_cold_hydration_failure(monkeypatch):
    eid = "exec_cold_err_79"
    cold_exe = RunInfo(
        id=eid,
        test_plan_id="plan_1",
        project_id="default",
        jmx_path="plan.jmx",
        status=RunStatus.COMPLETED,
        start_time=datetime.now(),
        detail_loaded=False,
    )
    store.executions[eid] = cold_exe
    monkeypatch.setattr(console_routes.db_store, "list_executions", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        console_routes.db_store,
        "get_execution",
        AsyncMock(side_effect=RuntimeError("db busy")),
    )
    monkeypatch.setattr(console_routes.confirmations, "list_tickets", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes.goal_runtime, "list_goals", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes, "_load_recent_hypotheses", AsyncMock(return_value=[]))
    monkeypatch.setattr(console_routes, "_load_console_experiences", AsyncMock(return_value=[]))
    try:
        overview = await console_routes.get_console_overview(project_id="default", limit=20)
        matched = [r for r in overview["executions"] if r["id"] == eid]
        assert len(matched) == 1
        assert matched[0]["gate_status"] == "unevaluated"
    finally:
        store.executions.pop(eid, None)
