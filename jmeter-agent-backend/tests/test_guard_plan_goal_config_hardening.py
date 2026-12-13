"""Regression tests for local_guard Host header validation, goal_routes bool rejection,
plan_routes cancel cleanup & UTF-16 BOM parsing, and config.load_paths_config sanitization."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import goal_routes, plan_routes
from app.core import config as config_mod
from app.middleware.local_guard import TrustedHostMiddleware
from app.models.schemas import APIEndpoint, GenerateTestPlanRequest, TestConfig
from app.models.schemas import TestType as PlanTestType


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_host",
    [
        b"localhost\t",
        b"localhost\r\n",
        b"localhost:8000\n",
        b"localhost ",
        b"localhost\x7f",
    ],
)
async def test_trusted_host_rejects_control_and_whitespace_characters(bad_host: bytes):
    called = False

    async def inner_app(scope, receive, send):
        nonlocal called
        called = True

    mw = TrustedHostMiddleware(inner_app, allowed_hosts=["localhost", "127.0.0.1"])
    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/projects",
        "client": ("127.0.0.1", 50000),
        "headers": [(b"host", bad_host)],
    }
    await mw(scope, AsyncMock(), send)
    assert called is False
    assert sent[0]["status"] == 400


@pytest.mark.asyncio
async def test_trusted_host_allows_valid_hosts():
    called = False

    async def inner_app(scope, receive, send):
        nonlocal called
        called = True

    mw = TrustedHostMiddleware(inner_app, allowed_hosts=["localhost", "::1"])
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/projects",
        "client": ("127.0.0.1", 50000),
        "headers": [(b"host", b"localhost:8000")],
    }
    await mw(scope, AsyncMock(), AsyncMock())
    assert called is True


def test_create_watch_goal_request_rejects_bool_integers():
    with pytest.raises(ValidationError):
        goal_routes.CreateWatchGoalRequest(name="g", interval_seconds=True)
    with pytest.raises(ValidationError):
        goal_routes.CreateWatchGoalRequest(name="g", interval_seconds=300, max_runs=True)
    with pytest.raises(ValidationError):
        goal_routes.CreateWatchGoalRequest(name="g", interval_seconds=300, cooldown_seconds=False)

    valid = goal_routes.CreateWatchGoalRequest(
        name="g", interval_seconds=300, max_runs=5, cooldown_seconds=0
    )
    assert valid.interval_seconds == 300
    assert valid.max_runs == 5
    assert valid.cooldown_seconds == 0


@pytest.mark.asyncio
async def test_generate_test_plan_cleans_up_jmx_on_cancel(tmp_path, monkeypatch):
    created_paths = []

    class FakeGen:
        def generate_basic_jmx(self, *args, **kwargs):
            return "<jmeterTestPlan/>"

        def save_jmx(self, content, name, project_id, plan_id, exclusive=True):
            p = tmp_path / f"{name}.jmx"
            p.write_text(content, encoding="utf-8")
            created_paths.append(p)
            return str(p)

    monkeypatch.setattr(plan_routes, "JMXGenerator", lambda **_kw: FakeGen())
    monkeypatch.setattr(plan_routes, "active_environment", lambda _proj: (None, None))
    monkeypatch.setattr(plan_routes.jmx_lint, "lint", lambda _xml: [])
    monkeypatch.setattr(plan_routes.jmx_lint, "load_check", lambda _xml: {"checked": False, "ok": True})
    monkeypatch.setattr(plan_routes, "store", SimpleNamespace(projects={"default": SimpleNamespace(id="default", environment=SimpleNamespace(base_url=""))}, test_plans={}))

    started = asyncio.Event()
    release = asyncio.Event()

    async def _failing_persist(_info):
        started.set()
        await release.wait()
        raise RuntimeError("db write failed")

    monkeypatch.setattr(plan_routes, "_persist_test_plan", _failing_persist)

    req = GenerateTestPlanRequest(
        api_doc="",
        base_url="https://api.example.com",
        endpoints=[APIEndpoint(name="ping", method="GET", path="/ping")],
        test_config=TestConfig(test_type=PlanTestType.BASELINE, threads=1, ramp_up=1, duration=5),
    )

    task = asyncio.create_task(plan_routes.generate_test_plan(req))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(created_paths) == 1
    assert not created_paths[0].exists()


@pytest.mark.asyncio
async def test_parse_test_plan_supports_utf16_and_utf8_bom_and_rejects_bad_bytes(tmp_path, monkeypatch):
    minimal_jmx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">'
        '<hashTree>'
        '<TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="Demo" enabled="true"/>'
        '<hashTree/>'
        '</hashTree>'
        '</jmeterTestPlan>'
    )
    utf16_path = tmp_path / "utf16.jmx"
    utf16_path.write_bytes(minimal_jmx.encode("utf-16"))
    utf8_bom_path = tmp_path / "utf8bom.jmx"
    utf8_bom_path.write_bytes(b"\xef\xbb\xbf" + minimal_jmx.encode("utf-8"))
    bad_path = tmp_path / "bad.jmx"
    bad_path.write_bytes(b"\x80\x81\x82not-utf8")

    monkeypatch.setattr(
        plan_routes,
        "store",
        SimpleNamespace(
            test_plans={
                "p16": SimpleNamespace(id="p16", jmx_path=str(utf16_path)),
                "p8b": SimpleNamespace(id="p8b", jmx_path=str(utf8_bom_path)),
                "pbad": SimpleNamespace(id="pbad", jmx_path=str(bad_path)),
            }
        ),
    )

    parsed16 = await plan_routes.parse_test_plan("p16")
    assert parsed16["testname"] == "Demo"

    parsed8b = await plan_routes.parse_test_plan("p8b")
    assert parsed8b["testname"] == "Demo"

    with pytest.raises(HTTPException) as exc_info:
        await plan_routes.parse_test_plan("pbad")
    assert exc_info.value.status_code == 400


def test_load_paths_config_ignores_invalid_entries(tmp_path, monkeypatch):
    cfg_file = tmp_path / "paths_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "test_plans_dir": None,
                "reports_dir": 123,
                "blank": "   ",
                "nul": "/tmp/bad\x00dir",
                "valid_dir": "  /tmp/custom_dir  ",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "PATHS_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_mod, "_paths_cache", None)

    loaded = config_mod.load_paths_config()
    assert loaded == {"valid_dir": "  /tmp/custom_dir  "}
    assert config_mod.settings.TEST_PLANS_DIR == config_mod.settings.TEST_PLANS_DIR_DEFAULT
    assert config_mod.settings.REPORTS_DIR == config_mod.settings.REPORTS_DIR_DEFAULT
