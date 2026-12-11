import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import console_routes, model_routes, project_routes
from app.models.schemas import (
    AIModelConfig,
    EnvironmentConfig,
    ProjectEnvironments,
    ProjectInfo,
    SECRET_MASK,
    UpdateProjectRequest,
)


def test_update_project_preserves_masked_environment_secrets(monkeypatch):
    existing_env = EnvironmentConfig(
        id="env-1",
        name="prod",
        base_url="https://api.example.com",
        variables={"token": "super-secret-token", "region": "us"},
        headers={"Authorization": "Bearer real-secret"},
        secret_keys=["token", "Authorization"],
    )
    proj = ProjectInfo(
        id="proj-1",
        name="Demo",
        environments=ProjectEnvironments(active_id="env-1", environments=[existing_env]),
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    monkeypatch.setitem(project_routes.store.projects, "proj-1", proj)
    persisted = {}

    async def fake_persist(updated):
        persisted["project"] = updated

    monkeypatch.setattr(project_routes, "_persist_project", fake_persist)

    req = UpdateProjectRequest(
        environments=ProjectEnvironments(
            active_id="env-1",
            environments=[
                EnvironmentConfig(
                    id="env-1",
                    name="prod-renamed",
                    base_url="https://api.example.com",
                    variables={"token": SECRET_MASK, "region": "eu"},
                    headers={"Authorization": SECRET_MASK},
                    secret_keys=["token", "Authorization"],
                )
            ],
        )
    )
    updated = asyncio.run(project_routes.update_project("proj-1", req))
    env_after = updated.environments.environments[0]
    assert env_after.variables["token"] == "super-secret-token"
    assert env_after.variables["region"] == "eu"
    assert env_after.headers["Authorization"] == "Bearer real-secret"
    assert persisted["project"].environments.environments[0].variables["token"] == "super-secret-token"


def test_console_project_requirements_verdict_maps_expected_status_and_gap_pct():
    raw = {
        "verdict": "fail",
        "passed": 1,
        "failed": 1,
        "missing": 0,
        "items": [
            {
                "requirement_id": "req-1",
                "metric": "p95",
                "operator": "<=",
                "expected": 200.0,
                "actual": 150.0,
                "status": "pass",
                "gap_pct": -25.0,
            },
            {
                "requirement_id": "req-2",
                "metric": "error_rate",
                "operator": "<=",
                "expected": 1.0,
                "actual": 2.5,
                "status": "fail",
                "gap_pct": 150.0,
            },
        ],
    }
    projected = console_routes._project_requirements_verdict(raw, evaluation_source="stored")
    assert projected is not None
    assert len(projected["items"]) == 2
    assert projected["items"][0]["threshold"] == 200.0
    assert projected["items"][0]["passed"] is True
    assert projected["items"][0]["gap_percent"] == -25.0
    assert projected["items"][1]["threshold"] == 1.0
    assert projected["items"][1]["passed"] is False
    assert projected["items"][1]["gap_percent"] == 150.0


def test_update_model_config_rejects_duplicate_id_and_invalidates_renamed_id(monkeypatch):
    stored = [
        {"id": "m1", "name": "Model 1", "provider": "openai", "adapter_type": "openai_compatible", "model": "gpt-4o", "api_key": "k1"},
        {"id": "m2", "name": "Model 2", "provider": "openai", "adapter_type": "openai_compatible", "model": "gpt-4o-mini", "api_key": "k2"},
    ]
    monkeypatch.setattr(model_routes, "load_user_model_configs", lambda: [dict(c) for c in stored])
    saved_snapshots = []
    monkeypatch.setattr(model_routes, "save_user_model_configs", lambda cfgs: saved_snapshots.append(cfgs))
    monkeypatch.setattr(model_routes, "_fill_context_window", AsyncMock(side_effect=lambda cfg: cfg))
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(model_routes.AIAdapterFactory, "invalidate", invalidate_mock)

    # Duplicate target ID -> 409
    dup_model = AIModelConfig(
        id="m2", name="Renamed", provider="openai", adapter_type="openai_compatible", model="gpt-4o", api_key="***"
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(model_routes.update_model_config("m1", dup_model))
    assert exc_info.value.status_code == 409
    assert not saved_snapshots

    # Valid rename -> invalidates both old and new IDs
    renamed = AIModelConfig(
        id="m1-new", name="Renamed", provider="openai", adapter_type="openai_compatible", model="gpt-4o", api_key="***"
    )
    res = asyncio.run(model_routes.update_model_config("m1", renamed))
    assert res["success"] is True
    assert saved_snapshots[-1][0]["id"] == "m1-new"
    assert saved_snapshots[-1][0]["api_key"] == "k1"
    assert len(invalidate_mock.call_args_list) == 1
    assert invalidate_mock.call_args_list[0].args == ("m1", "m1-new")


def test_update_project_preserves_secret_keys_when_omitted_with_masked_values(monkeypatch):
    existing_env = EnvironmentConfig(
        id="env-1",
        name="prod",
        base_url="https://api.example.com",
        variables={"token": "super-secret-token", "region": "us"},
        headers={"Authorization": "Bearer real-secret"},
        secret_keys=["token", "Authorization"],
    )
    proj = ProjectInfo(
        id="proj-sec-omitted",
        name="Demo",
        environments=ProjectEnvironments(active_id="env-1", environments=[existing_env]),
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    monkeypatch.setitem(project_routes.store.projects, "proj-sec-omitted", proj)
    persisted = {}

    async def fake_persist(updated):
        persisted["project"] = updated

    monkeypatch.setattr(project_routes, "_persist_project", fake_persist)

    req = UpdateProjectRequest(
        environments=ProjectEnvironments(
            active_id="env-1",
            environments=[
                EnvironmentConfig(
                    id="env-1",
                    name="prod",
                    base_url="https://api.example.com",
                    variables={"token": SECRET_MASK, "region": "eu"},
                    headers={"Authorization": SECRET_MASK},
                    # secret_keys intentionally omitted (defaults to [])
                )
            ],
        )
    )
    updated = asyncio.run(project_routes.update_project("proj-sec-omitted", req))
    env_after = updated.environments.environments[0]
    assert env_after.variables["token"] == "super-secret-token"
    assert env_after.headers["Authorization"] == "Bearer real-secret"
    assert sorted(env_after.secret_keys) == ["Authorization", "token"]
    dumped = updated.model_dump()
    assert dumped["environments"]["environments"][0]["variables"]["token"] == SECRET_MASK
    assert dumped["environments"]["environments"][0]["headers"]["Authorization"] == SECRET_MASK


def test_ai_adapter_factory_invalidate_evicts_both_keys_before_awaiting_retire(monkeypatch):
    from app.services.ai.adapters.factory import AIAdapterFactory

    class FakeAdapter:
        def __init__(self, name):
            self.name = name
            self.retired = False
            self._closed = False

        async def retire(self):
            # Yield control; a concurrent caller re-populates destination key "m2"
            if self.name == "old-m1":
                await asyncio.sleep(0)
                AIAdapterFactory._adapters["m2"] = new_m2
            self.retired = True
            self._closed = True

    old_m1 = FakeAdapter("old-m1")
    old_m2 = FakeAdapter("old-m2")
    new_m2 = FakeAdapter("new-m2")
    monkeypatch.setattr(AIAdapterFactory, "_adapters", {"m1": old_m1, "m2": old_m2})
    monkeypatch.setattr(AIAdapterFactory, "_retired", set())

    asyncio.run(AIAdapterFactory.invalidate("m1", "m2"))
    assert old_m1.retired is True
    assert old_m2.retired is True
    assert new_m2.retired is False
    assert AIAdapterFactory._adapters.get("m2") is new_m2
