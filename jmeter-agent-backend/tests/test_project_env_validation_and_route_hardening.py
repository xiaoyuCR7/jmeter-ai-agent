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


def test_get_jmx_content_decodes_non_utf8_safely(tmp_path):
    bad_file = tmp_path / "bad.jmx"
    bad_file.write_bytes(b"\x80\x81\x82")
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
        res = asyncio.run(plan_routes.get_jmx_content(plan_id))
        assert "\ufffd" in res["content"]
    finally:
        store.test_plans.pop(plan_id, None)


def test_delete_test_plan_tolerates_oserror_after_db_delete(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.api import shared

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
    monkeypatch.setattr(shared, "settings", SimpleNamespace(TEST_PLANS_DIR=str(tmp_path)))
    monkeypatch.setattr(shared.os, "remove", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))
    try:
        res = asyncio.run(plan_routes.delete_test_plan(plan_id))
        assert res["success"] is True
        assert res["retained_paths"] == [str(jmx_file)]
    finally:
        store.test_plans.pop(plan_id, None)


@pytest.mark.asyncio
async def test_parse_test_plan_returns_404_when_file_removed_before_worker_read(tmp_path, monkeypatch):
    from datetime import datetime
    from fastapi import HTTPException
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo, TestType

    jmx = tmp_path / 'disappearing.jmx'
    jmx.write_text('<jmeterTestPlan><hashTree/></jmeterTestPlan>', encoding='utf-8')
    plan = TestPlanInfo(
        id='plan-vanish',
        project_id='proj-1',
        name='Vanishing Plan',
        jmx_path=str(jmx),
        created_at=datetime.now(),
        test_config=TestConfig(test_type=TestType.BASELINE),
        endpoints_count=1,
    )
    monkeypatch.setattr(plan_routes.store, '_test_plans', {'plan-vanish': plan})

    orig_to_thread = plan_routes.asyncio.to_thread

    async def remove_then_run(fn, *args, **kwargs):
        jmx.unlink()
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(plan_routes.asyncio, 'to_thread', remove_then_run)

    with pytest.raises(HTTPException) as exc:
        await plan_routes.parse_test_plan('plan-vanish')
    assert exc.value.status_code == 404


def test_storage_plan_value_normalizes_legacy_nonfinite_stability_hours():
    from datetime import datetime
    from app.services.storage import SharedStore

    plan = SharedStore._plan_value({
        'id': 'plan-legacy-inf',
        'project_id': 'proj-1',
        'name': 'Legacy Baseline',
        'jmx_path': '/tmp/legacy.jmx',
        'created_at': datetime.now(),
        'test_config': {'test_type': 'baseline', 'stability_hours': float('inf')},
        'endpoints_count': 1,
    })
    assert plan.test_config.stability_hours is None

    plan_str = SharedStore._plan_value({
        'id': 'plan-legacy-nan',
        'project_id': 'proj-1',
        'name': 'Legacy NaN',
        'jmx_path': '/tmp/legacy2.jmx',
        'created_at': datetime.now(),
        'test_config': {'test_type': 'baseline', 'stability_hours': 'Infinity'},
        'endpoints_count': 1,
    })
    assert plan_str.test_config.stability_hours is None


def test_parse_jmx_disallows_file_path_when_parsing_xml_content(tmp_path):
    import xml.etree.ElementTree as ET
    from app.services.jmeter.jmx_parser import parse_jmx

    other_jmx = tmp_path / "other.jmx"
    other_jmx.write_text("<jmeterTestPlan><hashTree/></jmeterTestPlan>", encoding="utf-8")
    with pytest.raises(ET.ParseError):
        parse_jmx(str(other_jmx), allow_file_path=False)
