"""Tests for project tool environment validation, adapter factory malformed-config resilience, and async I/O offload."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from app.core import config as config_mod
from app.models.schemas import ProjectEnvironment, ProjectInfo
from app.services.ai.adapters.factory import AIAdapterFactory
from app.services.ai.agent.tools import evidence as evidence_tools
from app.services.ai.agent.tools import project as project_tools
from app.services.ai.agents.workflow_agent import WorkflowAgent, _Draft
from app.services.storage import store


@pytest.mark.asyncio
async def test_create_project_rejects_jmeter_function_crlf_and_bad_scheme():
    res = await project_tools.create_project(
        name="bad-scheme",
        base_url="file:///etc/passwd",
    )
    assert "error" in res

    res = await project_tools.create_project(
        name="bad-var",
        base_url="https://api.example.com",
        variables={"token": "${__groovy(1+1)}"},
    )
    assert "error" in res

    res = await project_tools.create_project(
        name="bad-header",
        base_url="https://api.example.com",
        headers={"X-Test": "ok\r\nInjected: 1"},
    )
    assert "error" in res


@pytest.mark.asyncio
async def test_update_project_env_rejects_malicious_inputs_without_mutating(monkeypatch):
    pid = "proj_val_test"
    proj = ProjectInfo(
        id=pid,
        name="ValTest",
        environment=ProjectEnvironment(base_url="https://safe.example.com", headers={}, variables={}),
        created_at=datetime.now(),
    )
    monkeypatch.setitem(store.projects, pid, proj)

    res = await project_tools.update_project_env(
        project_id=pid,
        base_url="javascript:alert(1)",
    )
    assert "error" in res
    assert store.projects[pid].environment.base_url == "https://safe.example.com"

    res = await project_tools.update_project_env(
        project_id=pid,
        variables={"x": "${__FileToString(/etc/passwd)}"},
    )
    assert "error" in res
    assert store.projects[pid].environment.variables == {}

    res = await project_tools.update_project_env(
        project_id=pid,
        headers={"Bad Header": "v"},
    )
    assert "error" in res
    assert store.projects[pid].environment.headers == {}


def test_read_user_model_configs_rejects_entries_missing_id_or_model(tmp_path, monkeypatch):
    cfg_file = tmp_path / "models.json"
    cfg_file.write_text(json.dumps([{"name": "no-id-or-model"}]), encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg_file))

    configs, readable = config_mod._read_user_model_configs_file()
    assert configs == []
    assert readable is False


def test_adapter_factory_guards_against_malformed_configs(monkeypatch):
    malformed = [
        {"name": "missing-id", "model": "gpt-4o", "enabled": True},
        {"id": "missing-model", "name": "No Model", "enabled": True},
        {"id": "valid-no-name", "model": "gpt-4o-mini", "enabled": True},
    ]
    monkeypatch.setattr("app.services.ai.adapters.factory.get_all_model_configs", lambda: malformed)

    available = AIAdapterFactory.get_available_models()
    assert available == [{"id": "valid-no-name", "name": "valid-no-name", "model": "gpt-4o-mini"}]
    assert AIAdapterFactory.get_model_config("valid-no-name") == malformed[2]
    assert AIAdapterFactory.get_model_config("does-not-exist") is None

    with pytest.raises(ValueError, match="AI model name not configured"):
        AIAdapterFactory.create("missing-model")


@pytest.mark.asyncio
async def test_get_capacity_search_offloads_to_thread_and_handles_invalid_id(monkeypatch):
    calls: list[tuple] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        calls.append((func, args))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(evidence_tools.asyncio, "to_thread", spy_to_thread)

    res = await evidence_tools.get_capacity_search("../bad-id")
    assert "error" in res
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_workflow_agent_discard_empty_offloads_rmtree(tmp_path, monkeypatch):
    monkeypatch.setattr(type(config_mod.settings), "TEST_PLANS_DIR", property(lambda _self: str(tmp_path)))
    project_dir = tmp_path / "emptyproj"
    project_dir.mkdir()

    async def fake_delete_project(pid: str):
        return True

    from app.services import db_store as db_mod
    monkeypatch.setattr(db_mod.db_store, "delete_project", fake_delete_project)

    offloaded: list = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        offloaded.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("app.services.ai.agents.workflow_agent.asyncio.to_thread", spy_to_thread)

    draft = _Draft(project_id="emptyproj", project_name="Empty")
    await WorkflowAgent._discard_empty(draft)
    assert shutil.rmtree in offloaded
    assert not project_dir.exists()


@pytest.mark.asyncio
async def test_update_jmx_tree_locked_offloads_staging_and_replace(tmp_path, monkeypatch):
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo, TestType

    jmx_file = tmp_path / "plan.jmx"
    jmx_file.write_text("<jmeterTestPlan/>", encoding="utf-8")
    plan = TestPlanInfo(
        id="p1",
        project_id="default",
        name="Plan 1",
        jmx_path=str(jmx_file),
        created_at=datetime.now(),
        test_config=TestConfig(test_type=next(iter(TestType))),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, "p1", plan)
    monkeypatch.setattr(plan_routes, "build_jmx", lambda tree: "<jmeterTestPlan version='1.2'/>")
    monkeypatch.setattr(plan_routes.jmx_lint, "executed_load", lambda raw: {})

    async def fake_persist(updated):
        store.test_plans[updated.id] = updated

    monkeypatch.setattr(plan_routes, "_persist_test_plan", fake_persist)

    offloaded: list = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        offloaded.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(plan_routes.asyncio, "to_thread", spy_to_thread)

    class _FakeReq:
        name = None
        tree = {"type": "TestPlan"}

    res = await plan_routes._update_jmx_tree_locked(plan, _FakeReq())
    assert res["success"] is True
    assert os.replace in offloaded
    assert len(offloaded) >= 2
    assert Path(jmx_file).read_text(encoding="utf-8") == "<jmeterTestPlan version='1.2'/>"
