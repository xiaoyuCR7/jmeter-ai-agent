import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import analysis_routes, approvals, model_routes
from app.services import goal_runtime
from app.services.ai.agent.tools import jmeter as jmeter_tools
from app.services.ai.agent.tools import jmx as jmx_tools
from app.services.ai.agent.tools import memory as memory_tools
from app.services.ai.agent.tools import run_scope


MINIMAL_JMX = """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan testname="Plan" enabled="true"/>
    <hashTree>
      <ThreadGroup testname="TG" enabled="true">
        <stringProp name="ThreadGroup.num_threads">10</stringProp>
        <stringProp name="ThreadGroup.ramp_time">5</stringProp>
        <stringProp name="ThreadGroup.duration">60</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
      </ThreadGroup>
      <hashTree/>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""


def test_async_paths_use_peek_execution_not_sync_get_execution(monkeypatch):
    class _FakeStore:
        def __init__(self):
            self.peek_calls = []

        def get_execution(self, execution_id):
            raise AssertionError("synchronous store.get_execution must not be called in async path")

        def peek_execution(self, execution_id):
            self.peek_calls.append(execution_id)
            return SimpleNamespace(
                id=execution_id,
                test_plan_id="plan-1",
                progress=100,
                start_time=None,
                end_time=None,
                report_dir=None,
                log_path=None,
                error_message=None,
                report_status=None,
                report_error=None,
                resource_snapshot_pre=None,
                resource_snapshot_post=None,
                summary=SimpleNamespace(total_requests=10, model_dump=lambda: {"total_requests": 10}),
                detail_loaded=True,
                status=SimpleNamespace(value="completed"),
            )

        async def get_execution_full(self, execution_id):
            raise RuntimeError("db unavailable")

    fake = _FakeStore()
    monkeypatch.setattr(analysis_routes, "store", fake)
    got = asyncio.run(analysis_routes._execution("exec-1"))
    assert got.id == "exec-1"
    assert fake.peek_calls == ["exec-1"]

    from app.services import storage as storage_mod

    monkeypatch.setattr(storage_mod, "store", fake)
    status = asyncio.run(jmeter_tools.get_execution_status("exec-2"))
    assert status["execution_id"] == "exec-2"
    assert "exec-2" in fake.peek_calls

    assert "store.get_execution(" not in Path(memory_tools.__file__).read_text(encoding="utf-8")
    assert "store.get_execution(" not in Path(run_scope.__file__).read_text(encoding="utf-8")


def test_run_scope_bounded_int_and_huge_bucket_seconds(tmp_path):
    assert run_scope._bounded_int(True, 20, 1, 50) == 20
    assert run_scope._bounded_int(float("inf"), 20, 1, 50) == 20
    assert run_scope._bounded_int(float("nan"), 20, 1, 50) == 20
    assert run_scope._bounded_int("not-a-num", 20, 1, 50) == 20
    assert run_scope._bounded_int(10**400, 20, 1, 50) == 50
    assert run_scope._bounded_int(-5, 20, 1, 50) == 1

    jtl = tmp_path / "result.jtl"
    jtl.write_text(
        "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect\n"
        "1700000000000,12,GET /ping,200,OK,tg 1-1,text,true,,100,50,1,1,http://example.com/ping,10,0,2\n",
        encoding="utf-8",
    )
    res = run_scope._samples(str(jtl), None, False, None, None, None, 10, 10**400)
    assert res["matched"] == 1
    assert res.get("buckets") is None


def test_update_jmx_rejects_bool_negative_and_non_int(tmp_path, monkeypatch):
    jmx_file = tmp_path / "plan.jmx"
    jmx_file.write_text(MINIMAL_JMX, encoding="utf-8")
    monkeypatch.setattr("app.core.config.safe_path", lambda p, allowed_dirs=None: str(jmx_file))

    for kwargs in (
        {"concurrent_users": True},
        {"concurrent_users": 0},
        {"concurrent_users": 1.5},
        {"ramp_up_seconds": -1},
        {"duration_seconds": -5},
        {"think_time_ms": False},
        {"think_time_ms": -10},
    ):
        res = asyncio.run(jmx_tools.update_jmx(str(jmx_file), **kwargs))
        assert "error" in res, f"expected error for {kwargs}, got {res}"


def test_goal_runtime_int_and_limit_validators():
    assert goal_runtime._require_int(60, "interval_seconds", 10, 3600) == 60
    assert goal_runtime._require_int(60.0, "interval_seconds", 10, 3600) == 60
    for bad in (True, False, float("nan"), float("inf"), 10.5, "abc", 5, 99999999):
        with pytest.raises(ValueError):
            goal_runtime._require_int(bad, "interval_seconds", 10, 3600)

    assert goal_runtime._bounded_limit(None) == 50
    assert goal_runtime._bounded_limit(500) == 200
    assert goal_runtime._bounded_limit(0) == 1
    for bad in (True, False, float("nan"), float("inf"), 12.5, "abc"):
        with pytest.raises(ValueError):
            goal_runtime._bounded_limit(bad)


def test_approvals_decide_rejects_invalid_ticket_id(monkeypatch):
    called = False

    async def _never_called(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(approvals.confirmations, "decide_ticket", _never_called)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            approvals.decide_approval_ticket(
                "../bad-id",
                approvals.ApprovalDecisionRequest(approved=True),
                None,
            )
        )
    assert exc_info.value.status_code == 400
    assert not called


def test_model_routes_delete_offloads_file_io_via_to_thread(monkeypatch):
    offloaded = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(model_routes.asyncio, "to_thread", _spy_to_thread)
    monkeypatch.setattr(model_routes, "_load_writable_model_configs", lambda: [{"id": "m1"}])
    saved = []
    monkeypatch.setattr(model_routes, "save_user_model_configs", lambda cfgs: saved.append(cfgs))

    async def _noop_invalidate(*args, **kwargs):
        return None

    monkeypatch.setattr(model_routes.AIAdapterFactory, "invalidate", _noop_invalidate)

    result = asyncio.run(model_routes.delete_model_config("m1"))
    assert result["success"] is True
    assert saved == [[]]
    assert len(offloaded) == 2
