"""Regression tests for project environment validation, non-finite guards, host parsing, and route I/O hardening."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import baseline_routes, plan_routes
from app.middleware.local_guard import TrustedHostMiddleware
from app.models.schemas import (
    CreateProjectRequest,
    EnvironmentConfig,
    GenerateTestPlanRequest,
    ProjectEnvironment,
    ProjectEnvironments,
    TestConfig,
    TestPlanInfo,
    TestType,
    UpdateProjectRequest,
    check_base_url,
)
from app.services.storage import store


def test_project_requests_reject_groovy_injection_crlf_and_bad_urls():
    with pytest.raises(ValidationError):
        CreateProjectRequest(
            name="demo",
            environment=ProjectEnvironment(variables={"token": "${__groovy(1+1)}"}),
        )
    with pytest.raises(ValidationError):
        CreateProjectRequest(
            name="demo",
            environment=ProjectEnvironment(headers={"X-Test": "ok\r\nInjected: 1"}),
        )
    with pytest.raises(ValidationError):
        CreateProjectRequest(
            name="demo",
            environment=ProjectEnvironment(base_url="file:///etc/passwd"),
        )
    with pytest.raises(ValidationError):
        UpdateProjectRequest(
            environments=ProjectEnvironments(
                environments=[
                    EnvironmentConfig(
                        id="env1",
                        name="staging",
                        base_url="https://api.example.com",
                        prometheus_url="file:///etc/hosts",
                    )
                ]
            )
        )
    with pytest.raises(ValidationError):
        UpdateProjectRequest(
            environments=ProjectEnvironments(
                environments=[
                    EnvironmentConfig(
                        id="env1",
                        name="staging",
                        variables={"x": "${__groovy(Runtime.getRuntime())}"},
                    )
                ]
            )
        )


def test_empty_userinfo_at_sign_rejected_in_check_base_url_and_trusted_host():
    with pytest.raises(ValueError):
        check_base_url("http://@example.com")
    with pytest.raises(ValueError):
        check_base_url("http://:@example.com")

    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = TrustedHostMiddleware(dummy_app, allowed_hosts=["localhost"])
    for bad_host in (b"@localhost", b":@localhost"):
        sent = []

        async def send(msg, bucket=sent):
            bucket.append(msg)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/projects",
            "client": ("127.0.0.1", 12345),
            "headers": [(b"host", bad_host)],
        }
        asyncio.run(middleware(scope, AsyncMock(), send))
        assert sent[0]["status"] == 400


def test_test_config_and_baseline_reject_non_finite_floats():
    with pytest.raises(ValidationError):
        TestConfig(test_type=TestType.STABILITY, stability_hours=float("inf"))
    with pytest.raises(ValidationError):
        TestConfig(test_type=TestType.BASELINE, stability_hours=float("nan"))

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            baseline_routes.create_baseline(
                project_id="default",
                name="b1",
                thresholds={"p99_max": float("nan")},
            )
        )
    assert exc_info.value.status_code == 422

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            baseline_routes.create_baseline(
                project_id="default",
                name="b2",
                metrics_snapshot={"nested": [1.0, float("inf")]},
            )
        )
    assert exc_info.value.status_code == 422


def test_generate_test_plan_rejects_missing_project_before_generation(monkeypatch):
    called = False

    class _ExplodingGenerator:
        def __init__(self, *args, **kwargs):
            nonlocal called
            called = True

    monkeypatch.setattr(plan_routes, "JMXGenerator", _ExplodingGenerator)
    req = GenerateTestPlanRequest(
        api_doc="GET /health",
        test_config=TestConfig(test_type=TestType.BASELINE),
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(plan_routes.generate_test_plan(req, project_id="does-not-exist-xyz"))
    assert exc_info.value.status_code == 404
    assert called is False


def test_get_jmx_content_handles_non_utf8_as_400(tmp_path):
    bad_file = tmp_path / "bad.jmx"
    bad_file.write_bytes(b"\xff\xfe\xfd")
    plan_id = "plan-bad-utf8"
    store.test_plans[plan_id] = TestPlanInfo(
        id=plan_id,
        project_id="default",
        name="bad",
        jmx_path=str(bad_file),
        created_at=datetime.now(),
        test_config=TestConfig(test_type=TestType.BASELINE),
        endpoints_count=0,
    )
    try:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(plan_routes.get_jmx_content(plan_id))
        assert exc_info.value.status_code == 400
    finally:
        store.test_plans.pop(plan_id, None)


def test_delete_test_plan_tolerates_oserror_after_db_delete(tmp_path, monkeypatch):
    jmx_file = tmp_path / "plan.jmx"
    jmx_file.write_text("<jmeterTestPlan/>", encoding="utf-8")
    plan_id = "plan-rm-err"
    store.test_plans[plan_id] = TestPlanInfo(
        id=plan_id,
        project_id="default",
        name="p",
        jmx_path=str(jmx_file),
        created_at=datetime.now(),
        test_config=TestConfig(test_type=TestType.BASELINE),
        endpoints_count=0,
    )
    monkeypatch.setattr(plan_routes, "_delete_test_plan_from_db", AsyncMock())
    monkeypatch.setattr(plan_routes.os, "remove", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))
    try:
        res = asyncio.run(plan_routes.delete_test_plan(plan_id))
        assert res == {"success": True}
    finally:
        store.test_plans.pop(plan_id, None)
