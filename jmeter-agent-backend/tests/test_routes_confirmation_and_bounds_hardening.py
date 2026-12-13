import asyncio
from datetime import datetime
import inspect
import os
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import plan_routes, project_routes, system_routes
from app.core.config import MAX_REPORTS_RETENTION_DAYS, Settings, settings
from app.models.schemas import GenerateTestPlanRequest, ProjectInfo, TestPlanInfo
from app.services import report_retention
from app.services.confirmations import (
    ConfirmationManager, _preview_callback_url, _preview_url, _redact_arguments_for_storage,
)
from app.services.goal_runtime import GoalRuntime
from app.services.jmeter.jmx_generator import JMXGenerator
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
async def test_confirmation_pending_preview_keeps_nonsecret_selectors():
    mgr = ConfirmationManager(timeout_seconds=5.0)
    target = "https://user:pass@api.example.com/v1/chat?operation=checkout&token=sekrit"
    callback = "https://hooks.example.com/alerts/pager?token=abc&channel=ops"
    task = asyncio.create_task(
        mgr.ask(
            "run_llm_benchmark",
            {
                "target_url": target,
                "callback_url": callback,
                "api_key": "sk-secret",
                "headers": {
                    "Authorization": "Bearer super-secret-token",
                    "Api-Key": "sk-header",
                    "X-Api-Version": "2024-10-01",
                    "X-Route": "canary",
                },
            },
            details={
                "url": "https://spec.example.com/openapi.yaml?spec=payments&api_key=hidden",
                "headers": {"Accept": "application/json", "Cookie": "sid=secret"},
            },
        )
    )
    await asyncio.sleep(0)
    entry = mgr.list_pending()[0]
    arguments = entry["arguments"]
    assert "pass@" not in arguments["target_url"]
    assert "sekrit" not in arguments["target_url"]
    assert "/v1/chat" in arguments["target_url"]
    assert "operation=checkout" in arguments["target_url"]
    assert "token=<redacted>" in arguments["target_url"]
    assert "/alerts/pager" in arguments["callback_url"]
    assert "channel=ops" in arguments["callback_url"]
    assert "token=<redacted>" in arguments["callback_url"]
    assert arguments["api_key"] == "<redacted>"
    assert arguments["headers"]["Authorization"] == "<redacted>"
    assert arguments["headers"]["Api-Key"] == "<redacted>"
    assert arguments["headers"]["X-Api-Version"] == "2024-10-01"
    assert arguments["headers"]["X-Route"] == "canary"
    assert "spec=payments" in entry["details"]["url"]
    assert "hidden" not in entry["details"]["url"]
    assert "api_key=<redacted>" in entry["details"]["url"]
    assert entry["details"]["headers"]["Accept"] == "application/json"
    assert entry["details"]["headers"]["Cookie"] == "<redacted>"
    stored = _redact_arguments_for_storage({"callback_url": callback, "target_url": target})
    assert stored["callback_url"] == "https://hooks.example.com"
    assert "operation=checkout" not in stored["target_url"]

    mgr.decide(entry["id"], approved=False)
    assert await task == "denied"


def test_preview_redacts_exact_key_and_callback_path_tokens_without_collapsing_selectors():
    shown = _preview_url(
        "https://api.example.com/v1/chat?operation=checkout&key=secret&keyword=route&checkout&empty="
    )
    assert "operation=checkout" in shown
    assert "key=<redacted>" in shown
    assert "secret" not in shown
    assert "keyword=route" in shown
    assert shown == (
        "https://api.example.com/v1/chat?operation=checkout&key=<redacted>&keyword=route&checkout&empty="
    )
    bare = _preview_url("https://api.example.com/v1?checkout")
    empty = _preview_url("https://api.example.com/v1?checkout=")
    assert bare.endswith("?checkout")
    assert not bare.endswith("?checkout=")
    assert empty.endswith("?checkout=")

    secret_a = "https://hooks.example.com/notify/Abcd1234ef/abcdefghijklmnopqrstuvwx"
    secret_b = "https://hooks.example.com/notify/Abcd1234ef/abcdefghijklmnopqrstuvwy"
    preview_a = _preview_callback_url(secret_a)
    preview_b = _preview_callback_url(secret_b)
    assert "abcdefghijklmnopqrstuvwx" not in preview_a
    assert "Abcd1234ef" not in preview_a
    assert preview_a.startswith("https://hooks.example.com/notify/")
    assert "<redacted:" in preview_a
    assert preview_a != preview_b
    readable = _preview_callback_url("https://hooks.example.com/alerts/pager?channel=ops")
    assert "/alerts/pager" in readable
    assert "channel=ops" in readable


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
    assert res["success"] is True
    assert res["retained_paths"] == [str(outside)]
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


def _use_plans_dir(monkeypatch, plans: str) -> None:
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", plans)
    monkeypatch.setattr("app.core.config.load_paths_config", lambda: {})


def _symlink(link, target, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"symlinks are not available here: {exc}")


class _FixedUUID:
    def __init__(self, hex_value: str):
        self.hex = hex_value


def _stub_plan_generation(monkeypatch, hex_value: str):
    async def generate_from_ai(self, **kwargs):
        return "<jmeterTestPlan></jmeterTestPlan>"

    monkeypatch.setattr(JMXGenerator, "generate_from_ai", generate_from_ai)
    monkeypatch.setattr(plan_routes.jmx_lint, "lint", lambda content: [])
    monkeypatch.setattr(plan_routes.jmx_lint, "errors", lambda report: [])
    monkeypatch.setattr(plan_routes.jmx_lint, "load_check", lambda content: {"checked": False, "ok": True})
    monkeypatch.setattr(plan_routes.uuid, "uuid4", lambda: _FixedUUID(hex_value))

    added = []

    async def ensure():
        if "default" not in store.projects:
            store.projects["default"] = ProjectInfo(id="default", name="默认项目")
            added.append("default")

    monkeypatch.setattr(plan_routes, "ensure_default_project", ensure)
    return added


@pytest.mark.asyncio
async def test_generate_collision_leaves_existing_plan_file(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    project_dir = plans / "default"
    project_dir.mkdir(parents=True)
    existing = project_dir / "abcd1234.jmx"
    existing.write_text("OLD", encoding="utf-8")
    _use_plans_dir(monkeypatch, str(plans))
    added = _stub_plan_generation(monkeypatch, "abcd1234extra")
    req = GenerateTestPlanRequest(
        api_doc="GET https://example.com/health",
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
    )
    try:
        with pytest.raises(HTTPException) as exc:
            await plan_routes.generate_test_plan(req, project_id="default")
        assert exc.value.status_code == 409
        assert existing.read_text(encoding="utf-8") == "OLD"
    finally:
        if added:
            store.projects.pop("default", None)


@pytest.mark.asyncio
async def test_generate_persist_failure_removes_only_unregistered_file(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    (plans / "default").mkdir(parents=True)
    _use_plans_dir(monkeypatch, str(plans))
    added = _stub_plan_generation(monkeypatch, "newplan1extra")

    async def boom(info):
        raise RuntimeError("db down")

    monkeypatch.setattr(plan_routes, "_persist_test_plan", boom)
    req = GenerateTestPlanRequest(
        api_doc="GET https://example.com/health",
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
    )
    created = plans / "default" / "newplan1.jmx"
    try:
        with pytest.raises(HTTPException) as exc:
            await plan_routes.generate_test_plan(req, project_id="default")
        assert exc.value.status_code == 500
        assert not created.exists()
    finally:
        if added:
            store.projects.pop("default", None)


@pytest.mark.asyncio
async def test_generate_persist_failure_keeps_file_registered_to_another_plan(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    project_dir = plans / "default"
    project_dir.mkdir(parents=True)
    shared = project_dir / "abcd1234.jmx"
    _use_plans_dir(monkeypatch, str(plans))
    added = _stub_plan_generation(monkeypatch, "abcd1234extra")
    owner = _make_plan("otherid1", str(shared))
    monkeypatch.setitem(store.test_plans, owner.id, owner)

    async def boom(info):
        raise RuntimeError("stale version")

    monkeypatch.setattr(plan_routes, "_persist_test_plan", boom)
    req = GenerateTestPlanRequest(
        api_doc="GET https://example.com/health",
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
    )
    try:
        with pytest.raises(HTTPException) as exc:
            await plan_routes.generate_test_plan(req, project_id="default")
        assert exc.value.status_code == 500
        assert shared.is_file()
        assert "<jmeterTestPlan>" in shared.read_text(encoding="utf-8")
    finally:
        if added:
            store.projects.pop("default", None)


@pytest.mark.asyncio
async def test_delete_project_unlinks_symlink_and_keeps_target(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    plans.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("stay", encoding="utf-8")
    project_id = "aliasproj"
    link = plans / project_id
    _symlink(link, target, directory=True)
    _use_plans_dir(monkeypatch, str(plans))
    monkeypatch.setitem(store.projects, project_id, ProjectInfo(id=project_id, name="Alias"))
    forgot = []

    async def forget(pid, executions):
        forgot.append(pid)

    async def delete_db(pid):
        return None

    monkeypatch.setattr(project_routes, "_forget_project", forget)
    monkeypatch.setattr(project_routes.db_store, "delete_project", delete_db)
    res = await project_routes.delete_project(project_id)
    assert res == {"success": True}
    assert forgot == [project_id]
    assert not link.is_symlink()
    assert (target / "keep.txt").read_text(encoding="utf-8") == "stay"


@pytest.mark.asyncio
async def test_delete_project_continues_cleanup_when_plan_unlink_fails(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    project_id = "dangling1"
    (plans / project_id).mkdir(parents=True)
    link = plans / "gone.jmx"
    _symlink(link, plans / "missing.jmx")
    _use_plans_dir(monkeypatch, str(plans))
    monkeypatch.setitem(store.projects, project_id, ProjectInfo(id=project_id, name="Dangling"))
    plan = _make_plan("plan-dangling", str(link)).model_copy(update={"project_id": project_id})
    monkeypatch.setitem(store.test_plans, plan.id, plan)
    forgot = []

    async def forget(pid, executions):
        forgot.append(pid)

    async def delete_db(pid):
        return None

    def boom(path):
        raise OSError("permission denied")

    monkeypatch.setattr(project_routes, "_forget_project", forget)
    monkeypatch.setattr(project_routes.db_store, "delete_project", delete_db)
    monkeypatch.setattr("app.api.shared.os.unlink", boom)
    res = await project_routes.delete_project(project_id)
    assert forgot == [project_id]
    assert res["success"] is True
    assert res["retained_paths"] == [str(link)]
    assert link.is_symlink()


def test_reparse_junction_and_fallback_detection(monkeypatch, tmp_path):
    class Mount:
        st_reparse_tag = 0xA0000003
        st_mode = 0o040000  # directory, so os.path.islink does not treat the stat as a symlink

    class Plain:
        st_reparse_tag = 0
        st_mode = 0o040000

    monkeypatch.setattr(project_routes.os, "lstat", lambda path: Mount())
    assert project_routes._reparse_junction("proj") is True
    monkeypatch.setattr(project_routes.os, "lstat", lambda path: Plain())
    assert project_routes._reparse_junction("proj") is False

    real = tmp_path / "real"
    real.mkdir()
    monkeypatch.setattr(project_routes.os.path, "isjunction", None, raising=False)
    monkeypatch.setattr(project_routes.os, "lstat", lambda path: Mount())
    assert project_routes._directory_alias_kind(str(real)) == "junction"


def test_reports_retention_setting_and_scheduler_share_the_cap(monkeypatch):
    assert MAX_REPORTS_RETENTION_DAYS == report_retention.MAX_RETENTION_DAYS
    Settings(REPORTS_RETENTION_DAYS=0)
    Settings(REPORTS_RETENTION_DAYS=MAX_REPORTS_RETENTION_DAYS)
    with pytest.raises(ValidationError):
        Settings(REPORTS_RETENTION_DAYS=MAX_REPORTS_RETENTION_DAYS + 1)
    assert report_retention.scheduled_retention_days(0) is None
    assert report_retention.scheduled_retention_days(MAX_REPORTS_RETENTION_DAYS) == MAX_REPORTS_RETENTION_DAYS
    assert report_retention.scheduled_retention_days(MAX_REPORTS_RETENTION_DAYS + 1) is None
    assert report_retention.scheduled_retention_days(True) is None
    monkeypatch.setattr(settings, "REPORTS_RETENTION_DAYS", MAX_REPORTS_RETENTION_DAYS + 1)
    snapshot = report_retention.usage()
    assert snapshot["retention_days"] == MAX_REPORTS_RETENTION_DAYS + 1
    assert snapshot["retention_scheduled"] is False


@pytest.mark.asyncio
async def test_keep_pruned_skips_over_cap_without_calling_prune(monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_RETENTION_DAYS", report_retention.MAX_RETENTION_DAYS + 1)
    report_retention._retention_over_cap_logged = False
    calls = []

    async def prune(*args, **kwargs):
        calls.append(args)

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(report_retention, "prune", prune)
    monkeypatch.setattr(report_retention.asyncio, "sleep", stop)
    try:
        with pytest.raises(asyncio.CancelledError):
            await report_retention.keep_pruned()
        assert calls == []
    finally:
        report_retention._retention_over_cap_logged = False


@pytest.mark.asyncio
async def test_delete_project_reports_file_kept_behind_a_removed_alias(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    plans.mkdir()
    outside = tmp_path / "legacy"
    outside.mkdir()
    kept = outside / "kept.jmx"
    kept.write_text("OLD", encoding="utf-8")
    project_id = "aliaskeep"
    link = plans / project_id
    _symlink(link, outside, directory=True)
    _use_plans_dir(monkeypatch, str(plans))
    monkeypatch.setitem(store.projects, project_id, ProjectInfo(id=project_id, name="Alias"))
    plan = _make_plan("plan-kept", str(link / "kept.jmx")).model_copy(update={"project_id": project_id})
    monkeypatch.setitem(store.test_plans, plan.id, plan)

    async def forget(pid, executions):
        return None

    async def delete_db(pid):
        return None

    monkeypatch.setattr(project_routes, "_forget_project", forget)
    monkeypatch.setattr(project_routes.db_store, "delete_project", delete_db)
    res = await project_routes.delete_project(project_id)
    assert kept.read_text(encoding="utf-8") == "OLD"
    assert not link.exists()
    assert os.path.realpath(kept) in res["retained_paths"]


def test_exclusive_save_rejects_symlink_leaf_without_following_it(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    project_dir = plans / "default"
    project_dir.mkdir(parents=True)
    outside = tmp_path / "outside.jmx"
    outside.write_text("OLD", encoding="utf-8")
    link = project_dir / "abcd1234.jmx"
    _symlink(link, outside)
    _use_plans_dir(monkeypatch, str(plans))
    generator = JMXGenerator()
    with pytest.raises(FileExistsError):
        generator.save_jmx("<jmeterTestPlan/>", project_id="default", plan_id="abcd1234", exclusive=True)
    assert outside.read_text(encoding="utf-8") == "OLD"
    with pytest.raises(ValueError, match="within its project"):
        generator.save_jmx("<jmeterTestPlan/>", project_id="default", plan_id="abcd1234", exclusive=False)


@pytest.mark.asyncio
async def test_deleted_goal_status_does_not_wait_on_a_held_lock():
    runtime = GoalRuntime()
    goal_id = "gonegoal1"
    lock = runtime._lock_for(goal_id)
    await lock.acquire()

    async def missing(_goal_id):
        return False

    runtime._goal_exists = missing
    try:
        with pytest.raises(LookupError):
            await asyncio.wait_for(runtime.update_status(goal_id, "pause"), timeout=0.2)
        with pytest.raises(LookupError):
            await asyncio.wait_for(runtime.run_goal_once(goal_id), timeout=0.2)
        assert goal_id in runtime._locks
        assert lock.locked()
    finally:
        if lock.locked():
            lock.release()
    with pytest.raises(LookupError):
        await runtime.update_status(goal_id, "pause")
    assert goal_id not in runtime._locks
