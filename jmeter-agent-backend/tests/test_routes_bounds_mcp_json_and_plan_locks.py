import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api import mcp_routes, plan_routes, system_routes
from app.api.goal_routes import CreateWatchGoalRequest
from app.main import app


def test_create_watch_goal_request_rejects_huge_integers():
    with pytest.raises(ValidationError):
        CreateWatchGoalRequest(name="g1", interval_seconds=10**12)
    with pytest.raises(ValidationError):
        CreateWatchGoalRequest(name="g2", cooldown_seconds=10**12)
    with pytest.raises(ValidationError):
        CreateWatchGoalRequest(name="g3", max_runs=10**12)

    valid = CreateWatchGoalRequest(name="ok", interval_seconds=60, cooldown_seconds=300, max_runs=10)
    assert valid.interval_seconds == 60


def test_mcp_routes_sanitize_json_value_replaces_non_finite_floats():
    raw = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "score": float("nan"),
            "max": float("inf"),
            "min": float("-inf"),
            "ok": 42.5,
            "nested": [1, float("nan"), {"v": float("inf")}],
        },
    }
    sanitized = mcp_routes._sanitize_json_value(raw)
    assert sanitized["result"]["score"] is None
    assert sanitized["result"]["max"] is None
    assert sanitized["result"]["min"] is None
    assert sanitized["result"]["ok"] == 42.5
    assert sanitized["result"]["nested"] == [1, None, {"v": None}]
    assert math.isfinite(sanitized["result"]["ok"])


@pytest.mark.asyncio
async def test_approvals_and_baselines_reject_huge_int_params():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        r_off = await client.get("/api/v1/approvals", params={"offset": 10**20})
        assert r_off.status_code == 422

        r_act = await client.post(f"/api/v1/baselines/{10**20}/activate")
        assert r_act.status_code == 422

        r_del = await client.delete(f"/api/v1/baselines/{10**20}")
        assert r_del.status_code == 422


@pytest.mark.asyncio
async def test_plan_routes_delete_cleans_lock_and_read_caps_size(tmp_path, monkeypatch):
    from app.services.storage import store

    big_jmx = tmp_path / "oversized.jmx"
    big_jmx.write_bytes(b"a" * (plan_routes._MAX_JMX_READ_BYTES + 10))
    dummy_plan = SimpleNamespace(id="plan-cap-test", jmx_path=str(big_jmx))

    monkeypatch.setitem(store.test_plans, "plan-cap-test", dummy_plan)

    with pytest.raises(HTTPException) as exc_parse:
        await plan_routes.parse_test_plan("plan-cap-test")
    assert exc_parse.value.status_code == 413

    with pytest.raises(HTTPException) as exc_content:
        await plan_routes.get_jmx_content("plan-cap-test")
    assert exc_content.value.status_code == 413

    monkeypatch.setattr(plan_routes, "_delete_test_plan_from_db", AsyncMock(return_value=None))
    monkeypatch.setattr(plan_routes, "dispose_contained_jmx", lambda _p: None)

    res = await plan_routes.delete_test_plan("plan-cap-test")
    assert res["success"] is True
    assert "plan-cap-test" not in plan_routes._plan_save_locks


@pytest.mark.asyncio
async def test_system_paths_rejects_existing_regular_file_with_400(tmp_path):
    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("hello", encoding="utf-8")
    valid_dir = tmp_path / "reports"
    valid_dir.mkdir()

    with pytest.raises(HTTPException) as exc:
        await system_routes.update_paths_config(
            {"test_plans_dir": str(regular_file), "reports_dir": str(valid_dir)}
        )
    assert exc.value.status_code == 400
