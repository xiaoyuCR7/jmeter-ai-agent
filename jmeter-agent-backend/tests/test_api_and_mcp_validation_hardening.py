"""Regression tests for API route and MCP server input validation edge cases."""

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import data_routes, execution_routes, system_routes, workflow_routes
from app.models.schemas import TestExecutionInfo, TestExecutionStatus
from app.services.mcp_server import MCPError, MCPServer
from app.services.storage import store


@pytest.fixture
def api_client():
    local_app = FastAPI()
    local_app.include_router(data_routes.router, prefix="/api/v1")
    local_app.include_router(execution_routes.router, prefix="/api/v1")
    local_app.include_router(system_routes.router, prefix="/api/v1")
    local_app.include_router(workflow_routes.router, prefix="/api/v1")
    return TestClient(local_app)


def test_data_routes_reject_directories_without_500(api_client, tmp_path, monkeypatch):
    data_dir = tmp_path / "test_data"
    proj_dir = data_dir / "default"
    fake_csv_dir = proj_dir / "folder.csv"
    fake_csv_dir.mkdir(parents=True)
    real_csv = proj_dir / "users.csv"
    real_csv.write_text("user,pass\nalice,secret\n", encoding="utf-8")

    monkeypatch.setattr(data_routes, "TEST_DATA_DIR", str(data_dir))

    # preview_csv on a directory inside TEST_DATA_DIR must return 404, not 500 IsADirectoryError
    resp = api_client.get("/api/v1/data/preview", params={"filepath": str(proj_dir)})
    assert resp.status_code == 404

    # delete_data_file on a directory ending with .csv must return 404, not 500 IsADirectoryError
    resp = api_client.delete("/api/v1/data/files", params={"filepath": str(fake_csv_dir)})
    assert resp.status_code == 404
    assert fake_csv_dir.is_dir()

    # list_data_files must skip directories ending in .csv and list only regular files
    resp = api_client.get("/api/v1/data/files", params={"project_id": "default"})
    assert resp.status_code == 200
    names = [item["filename"] for item in resp.json()["files"]]
    assert names == ["users.csv"]


def test_execution_log_validates_lines_bounds(api_client, tmp_path):
    log_file = tmp_path / "run.log"
    log_file.write_text("\n".join(f"line {i}" for i in range(20)), encoding="utf-8")

    exec_id = "exec-log-bounds-test"
    store.executions[exec_id] = TestExecutionInfo(
        id=exec_id,
        project_id="default",
        test_plan_id="plan-1",
        jmx_path=str(tmp_path / "plan.jmx"),
        status=TestExecutionStatus.COMPLETED,
        start_time=datetime.now(),
        log_path=str(log_file),
    )
    try:
        assert api_client.get(f"/api/v1/executions/{exec_id}/log", params={"lines": 0}).status_code == 422
        assert api_client.get(f"/api/v1/executions/{exec_id}/log", params={"lines": -5}).status_code == 422
        assert api_client.get(f"/api/v1/executions/{exec_id}/log", params={"lines": 10001}).status_code == 422

        ok = api_client.get(f"/api/v1/executions/{exec_id}/log", params={"lines": 5})
        assert ok.status_code == 200
        assert "line 19" in ok.json()["log"]
    finally:
        store.executions.pop(exec_id, None)


def test_update_paths_rejects_non_string_values_with_400(api_client):
    resp = api_client.put(
        "/api/v1/system/paths",
        json={"test_plans_dir": 12345, "reports_dir": "/tmp/reports"},
    )
    assert resp.status_code == 400

    resp2 = api_client.put(
        "/api/v1/system/paths",
        json={"test_plans_dir": "/tmp/plans", "reports_dir": ["not", "a", "string"]},
    )
    assert resp2.status_code == 400

    resp3 = api_client.put(
        "/api/v1/system/paths",
        json={"test_plans_dir": "   ", "reports_dir": "/tmp/reports"},
    )
    assert resp3.status_code == 400


def test_openapi_import_rejects_invalid_field_types_with_422(api_client):
    assert api_client.post("/api/v1/openapi/import", json={"url": 123}).status_code == 422
    assert api_client.post("/api/v1/openapi/import", json={"spec": "not-a-dict"}).status_code == 422
    assert api_client.post(
        "/api/v1/openapi/import",
        json={"url": "https://example.com/spec.json", "project_name": 42},
    ).status_code == 422


def test_mcp_paginate_rejects_non_ascii_unicode_digits():
    server = MCPServer()
    # "²" has str.isdigit() == True in Python, but int("²") raises ValueError
    with pytest.raises(MCPError) as exc_info:
        server._paginate(["a", "b"], {"cursor": "²"})
    assert exc_info.value.code == -32602

    page, next_cursor = server._paginate(["a", "b"], {"cursor": "0"})
    assert page == ["a", "b"]
    assert next_cursor is None


@pytest.mark.asyncio
async def test_execution_log_accepts_full_advertised_10000_line_limit(tmp_path):
    import httpx
    from app.main import app
    from app.models.schemas import TestExecutionInfo, TestExecutionStatus
    from app.services.storage import store

    log_file = tmp_path / "jmeter.log"
    log_file.write_text("line1\nline2\nline3\n", encoding="utf-8")
    exec_id = "exec-log-limit-test"
    store.executions[exec_id] = TestExecutionInfo(
        id=exec_id,
        test_plan_id="plan-1",
        jmx_path=str(tmp_path / "plan.jmx"),
        status=TestExecutionStatus.COMPLETED,
        log_path=str(log_file),
    )
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            for lines in (5001, 10000):
                resp = await client.get(f"/api/v1/executions/{exec_id}/log", params={"lines": lines})
                assert resp.status_code == 200
                assert "line3" in resp.json()["log"]
    finally:
        store.executions.pop(exec_id, None)
