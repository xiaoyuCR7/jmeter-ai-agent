import asyncio
from datetime import datetime
import inspect
import os
import pytest
from fastapi import HTTPException

from app.api import plan_routes, project_routes, system_routes
from app.models.schemas import GenerateTestPlanRequest, TestPlanInfo
from app.services import report_retention
from app.services.confirmations import ConfirmationManager
from app.services.storage import store


@pytest.mark.asyncio
async def test_confirmation_pending_redacts_secrets_in_arguments_and_details():
    mgr = ConfirmationManager(timeout_seconds=5.0)
    task = asyncio.create_task(
        mgr.ask(
            "run_jmeter_test",
            {
                "project_id": "proj-1",
                "api_key": "sk-secret-123",
                "headers": {"Authorization": "Bearer super-secret-token"},
                "url": "https://user:pass@example.com/api",
            },
            details={"token": "tok-abc", "note": "ok"},
        )
    )
    await asyncio.sleep(0)
    pending = mgr.list_pending()
    assert len(pending) == 1
    entry = pending[0]
    assert entry["arguments"]["api_key"] == "<redacted>"
    assert entry["arguments"]["headers"]["Authorization"] == "<redacted>"
    assert "pass@" not in entry["arguments"]["url"]
    assert entry["details"]["token"] == "<redacted>"
    assert entry["details"]["note"] == "ok"

    mgr.decide(entry["id"], approved=False)
    assert await task == 'denied'


@pytest.mark.asyncio
async def test_report_retention_prune_rejects_bool_and_overflow_days():
    with pytest.raises(ValueError):
        await report_retention.prune(True)
    with pytest.raises(ValueError):
        await report_retention.prune(report_retention.MAX_RETENTION_DAYS + 1)
    with pytest.raises(ValueError):
        await report_retention.prune(0)

    with pytest.raises(HTTPException) as exc:
        await system_routes.prune_reports({"days": report_retention.MAX_RETENTION_DAYS + 1})
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_generate_test_plan_rejects_unknown_project_id(monkeypatch):
    async def _noop():
        return None

    monkeypatch.setattr(plan_routes, "ensure_default_project", _noop)
    req = GenerateTestPlanRequest(
        api_doc="GET https://example.com/health",
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
    )
    with pytest.raises(HTTPException) as exc:
        await plan_routes.generate_test_plan(req, project_id="non-existent-project-id-xyz")
    assert exc.value.status_code == 404


def _make_plan(plan_id: str, jmx_path: str) -> TestPlanInfo:
    return TestPlanInfo(
        id=plan_id,
        project_id="default",
        name="Test",
        description="",
        jmx_path=jmx_path,
        created_at=datetime.utcnow(),
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
        endpoints_count=0,
    )


@pytest.mark.asyncio
async def test_delete_test_plan_does_not_unlink_outside_test_plans_dir(tmp_path, monkeypatch):
    outside = tmp_path / "outside.jmx"
    outside.write_text("<jmeterTestPlan/>", encoding="utf-8")

    plan = _make_plan("plan-outside", str(outside))
    monkeypatch.setitem(store.test_plans, "plan-outside", plan)

    async def _noop_del(_pid: str):
        return None

    monkeypatch.setattr(plan_routes, "_delete_test_plan_from_db", _noop_del)
    res = await plan_routes.delete_test_plan("plan-outside")
    assert res == {"success": True}
    assert outside.exists()


@pytest.mark.asyncio
async def test_get_jmx_content_decodes_utf16_and_invalid_utf8(tmp_path, monkeypatch):
    utf16_file = tmp_path / "utf16.jmx"
    utf16_file.write_bytes("<jmeterTestPlan>你好</jmeterTestPlan>".encode("utf-16"))
    monkeypatch.setitem(store.test_plans, "plan-u16", _make_plan("plan-u16", str(utf16_file)))
    res1 = await plan_routes.get_jmx_content("plan-u16")
    assert "你好" in res1["content"]

    bad_utf8 = tmp_path / "bad.jmx"
    bad_utf8.write_bytes(b"<jmx>\x80\x81</jmx>")
    monkeypatch.setitem(store.test_plans, "plan-bad", _make_plan("plan-bad", str(bad_utf8)))
    res2 = await plan_routes.get_jmx_content("plan-bad")
    assert "\ufffd" in res2["content"]


def test_project_routes_uses_drop_lock_if_idle():
    src = inspect.getsource(project_routes._forget_project)
    assert "_drop_lock_if_idle" in src
    assert "_locks.pop(" not in src
    assert os.path.exists(project_routes.__file__)
