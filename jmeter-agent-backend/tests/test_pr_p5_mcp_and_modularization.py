"""Regression and unit tests for PR-P5: MCP protocol enhancements, operations tools,
modularization re-exports, zero-dep migrations, watch_goals cascade, engine dispose,
and tool output truncation.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from app.core.config import settings
from app.models import db as db_mod
from app.models.db import (
    GoalRunLogModel,
    WatchGoalModel,
    get_engine,
    get_session_factory,
    init_db,
)
from app.services.ai.adapters.base import (
    AIChatMessage,
    BaseAIAdapter,
    DEFAULT_MAX_TOOL_OUTPUT_CHARS,
    truncate_tool_output,
)
from app.services.ai.agent.tools import get_all_builtin_tools
from app.services.ai.agent.tools.operations import (
    cancel_capacity_search,
    get_approval_ticket_status,
    list_approval_tickets,
    list_capacity_searches,
    list_executions,
)
from app.services.mcp_server import MCPServer


def _rpc(method: str, req_id=1, params=None) -> dict:
    body = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


# ── Module A: 5 New Operations MCP Tools ─────────────────────────────────────


def test_five_operations_tools_registered_with_expected_risks():
    tools = {t.name: t for t in get_all_builtin_tools()}
    expected_read = {
        "list_approval_tickets",
        "get_approval_ticket_status",
        "list_executions",
        "list_capacity_searches",
    }
    for name in expected_read:
        assert name in tools
        assert tools[name].risk == "read"
    assert "cancel_capacity_search" in tools
    assert tools["cancel_capacity_search"].risk == "write"


@pytest.mark.asyncio
async def test_operations_tools_end_to_end(monkeypatch, tmp_path):
    from app.services import confirmations, db_store, experiments

    db_file = tmp_path / "approvals.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_async_session_factory", None)
    await init_db()
    try:
        mgr = confirmations.ConfirmationManager()
        monkeypatch.setattr(confirmations, "confirmations", mgr)
        ticket_id = await mgr._create_ticket(
            tool_name="execute_test",
            arguments={"jmx_path": "demo.jmx"},
            details={"jmx_path": "demo.jmx"},
            reason="Run demo.jmx",
            ttl_seconds=600,
        )

        listed = await list_approval_tickets(status="pending", limit=10)
        assert listed["total"] == 1
        assert listed["tickets"][0]["ticket_id"] == ticket_id

        status_res = await get_approval_ticket_status(ticket_id=ticket_id)
        assert status_res["ticket"]["ticket_id"] == ticket_id
        assert status_res["ticket"]["status"] == "pending"

        missing_res = await get_approval_ticket_status(ticket_id="missing-ticket")
        assert "error" in missing_res

        # Real DBStore.list_executions with test_plan_id/status filters and persisted summary_data
        await db_store.db_store.create_project({"id": "p1", "name": "Checkout", "base_url": "https://example.com"})
        await db_store.db_store.create_test_plan({
            "id": "plan-1", "project_id": "p1", "name": "Smoke", "jmx_path": "smoke.jmx", "test_type": "baseline",
        })
        await db_store.db_store.create_execution({
            "id": "exec-1",
            "project_id": "p1",
            "test_plan_id": "plan-1",
            "status": "completed",
            "jmx_path": "smoke.jmx",
            "summary_data": {"total_requests": 100, "error_rate": 0.0, "throughput": 50.5, "p95_response_time": 42.0},
        })
        execs = await list_executions(project_id="p1", test_plan_id="plan-1", status="completed", limit=5)
        assert execs["total"] == 1
        assert execs["executions"][0]["id"] == "exec-1"
        assert execs["executions"][0]["summary"]["throughput"] == 50.5
        assert (await list_executions(project_id="p1", test_plan_id="plan-1", status="failed", limit=5))["total"] == 0

        # Real CapacitySearch instance serialization (no non-existent attributes)
        real_search = experiments.CapacitySearch(
            id="cs-1",
            plan_id="plan-1",
            project_id="p1",
            status="running",
            max_error_rate=5.0,
            steps=[experiments.CapacityStep(threads=10, status="passed")],
            capacity_threads=10,
            capacity_throughput=120.5,
        )
        monkeypatch.setattr(experiments, "list_searches", lambda plan_id: [real_search])
        searches = await list_capacity_searches(plan_id="plan-1", project_id="p1")
        assert searches["total"] == 1
        assert searches["searches"][0]["id"] == "cs-1"
        assert searches["searches"][0]["capacity_threads"] == 10
        assert searches["searches"][0]["steps_count"] == 1

        monkeypatch.setattr(experiments, "load_search", lambda sid: real_search if sid == "cs-1" else None)
        monkeypatch.setattr(experiments, "cancel_search", AsyncMock(return_value=True))
        cancelled = await cancel_capacity_search(search_id="cs-1")
        assert cancelled["cancelled"] is True
        assert cancelled["search_status"] == "cancelled"
        assert "status" not in cancelled
    finally:
        if db_mod._engine is not None:
            await db_mod._engine.dispose()


# ── Module B: MCP Protocol Enhancements ──────────────────────────────────────


@pytest.mark.asyncio
async def test_mcp_resource_templates_and_single_item_resources(monkeypatch):
    from app.services import db_store, storage
    from app.services.ai.agent.tools import evidence as evidence_tools

    server = MCPServer()
    server.register_all_resources()

    tpl_resp = await server.handle_request(json.dumps(_rpc("resources/templates/list", 1, {})))
    templates = tpl_resp["result"]["resourceTemplates"]
    uri_templates = {t["uriTemplate"] for t in templates}
    assert "resource://executions/{id}" in uri_templates
    assert "resource://executions/{id}/evidence" in uri_templates

    # Slim resource://executions strips bulky fields
    monkeypatch.setattr(
        db_store.db_store,
        "list_executions",
        AsyncMock(
            return_value={
                "executions": [
                    {
                        "id": "exec-42",
                        "status": "completed",
                        "ai_analysis_data": {"text": "HUGE_REPORT"},
                        "summary_data": {"total_requests": 1000, "timeline_segments": []},
                        "context_snapshot": {"huge": True},
                    }
                ],
                "total": 1,
            }
        ),
    )
    list_resp = await server.handle_request(
        json.dumps(_rpc("resources/read", 2, {"uri": "resource://executions"}))
    )
    payload = json.loads(list_resp["result"]["contents"][0]["text"])
    assert payload["total"] == 1
    row = payload["executions"][0]
    assert row["id"] == "exec-42"
    assert "ai_analysis_data" not in row
    assert "summary_data" not in row
    assert "context_snapshot" not in row

    # Single execution resource returns serialized TestExecutionInfo JSON object
    from app.models.schemas import TestExecutionInfo, TestExecutionStatus
    real_exec = TestExecutionInfo(
        id="exec-42",
        project_id="p1",
        test_plan_id="plan-1",
        status=TestExecutionStatus.COMPLETED,
        jmx_path="smoke.jmx",
    )
    monkeypatch.setattr(storage.store, "get_execution_full", AsyncMock(return_value=real_exec))
    detail_resp = await server.handle_request(
        json.dumps(_rpc("resources/read", 3, {"uri": "resource://executions/exec-42"}))
    )
    detail = json.loads(detail_resp["result"]["contents"][0]["text"])
    assert isinstance(detail, dict)
    assert detail["id"] == "exec-42"
    assert detail["status"] == "completed"

    # Single execution evidence resource
    monkeypatch.setattr(
        evidence_tools,
        "get_execution_evidence",
        AsyncMock(return_value={"execution_id": "exec-42", "verdict": "pass"}),
    )
    ev_resp = await server.handle_request(
        json.dumps(_rpc("resources/read", 4, {"uri": "resource://executions/exec-42/evidence"}))
    )
    ev = json.loads(ev_resp["result"]["contents"][0]["text"])
    assert ev["verdict"] == "pass"

    # Missing execution returns -32602
    monkeypatch.setattr(storage.store, "get_execution_full", AsyncMock(return_value=None))
    miss_resp = await server.handle_request(
        json.dumps(_rpc("resources/read", 5, {"uri": "resource://executions/does-not-exist"}))
    )
    assert miss_resp["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_mcp_cursor_pagination_across_list_methods(monkeypatch):
    server = MCPServer()
    server.register_all_agent_tools()
    server.register_all_resources()
    server.register_all_prompts()
    monkeypatch.setattr(server, "PAGE_SIZE", 2)

    p1 = (await server.handle_request(json.dumps(_rpc("resources/list", 1, {}))))["result"]
    assert len(p1["resources"]) == 2
    assert p1["nextCursor"] == "2"

    p2 = (await server.handle_request(json.dumps(_rpc("resources/list", 2, {"cursor": p1["nextCursor"]}))))["result"]
    assert len(p2["resources"]) == 2
    assert p2["nextCursor"] == "4"

    p3 = (await server.handle_request(json.dumps(_rpc("resources/list", 3, {"cursor": p2["nextCursor"]}))))["result"]
    assert len(p3["resources"]) >= 1
    assert "nextCursor" not in p3

    bad = await server.handle_request(json.dumps(_rpc("tools/list", 4, {"cursor": "not-a-number"})))
    assert bad["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_mcp_standardized_error_envelope_and_bilingual_prompts():
    server = MCPServer()
    server.register_all_prompts()

    async def needs_param(x: str):
        return {"x": x}

    server.register_tool(
        "needs_param",
        "Needs x",
        {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        needs_param,
        risk="read",
    )

    # Invalid arguments envelope
    inv = (
        await server.handle_request(
            json.dumps(_rpc("tools/call", 1, {"name": "needs_param", "arguments": {}}))
        )
    )["result"]
    assert inv["isError"] is True
    inv_body = json.loads(inv["content"][0]["text"])
    assert inv_body["error_code"] == "invalid_arguments"
    assert inv_body["status"] == "invalid_arguments"
    assert inv_body["error"]

    # Bilingual prompt
    en_prompt = (
        await server.handle_request(
            json.dumps(
                _rpc(
                    "prompts/get",
                    2,
                    {"name": "analyze-execution", "arguments": {"execution_id": "run-9", "language": "en"}},
                )
            )
        )
    )["result"]
    assert "Analyze execution run-9" in en_prompt["messages"][0]["content"]["text"]

    zh_prompt = (
        await server.handle_request(
            json.dumps(
                _rpc(
                    "prompts/get",
                    3,
                    {"name": "analyze-execution", "arguments": {"execution_id": "run-9"}},
                )
            )
        )
    )["result"]
    assert "请分析执行 run-9" in zh_prompt["messages"][0]["content"]["text"]


@pytest.mark.asyncio
async def test_mcp_http_delete_cancels_inflight_session_and_get_allow_header(monkeypatch):
    from app.api import mcp_routes

    server = MCPServer()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_tool():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    server.register_tool("slow_tool", "Slow", {}, slow_tool, risk="read")
    monkeypatch.setattr(mcp_routes, "mcp_server", server)
    app = FastAPI()
    app.include_router(mcp_routes.router, prefix="/api/v1")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        get_resp = await client.get("/api/v1/mcp")
        assert get_resp.status_code == 405
        assert "DELETE" in get_resp.headers.get("allow", "")

        # Launch slow request tied to a session id, then DELETE that session
        req_task = asyncio.create_task(
            server.handle_request(
                json.dumps(_rpc("tools/call", 99, {"name": "slow_tool", "arguments": {}})),
                http_session="sess-abc",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        del_resp = await client.delete("/api/v1/mcp", headers={"Mcp-Session-Id": "sess-abc"})
        assert del_resp.status_code == 204
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        res = await req_task
        assert res["error"]["code"] == -32800

        # Subsequent POST using the terminated Mcp-Session-Id must receive HTTP 404
        after_del = await client.post(
            "/api/v1/mcp",
            json=_rpc("ping", 100),
            headers={"Mcp-Session-Id": "sess-abc"},
        )
        assert after_del.status_code == 404


# ── Module C: Modularization & Backward-Compatible Re-Exports ────────────────


@pytest.mark.asyncio
async def test_modularization_reexports_and_stream_writer(tmp_path):
    from app.services import execution_lifecycle, execution_persistence, http_safety, notifications
    from app.services.engines import async_stream_engine, sse_parser, stream_writer
    from app.services.jmeter import jtl_accumulator, report_parser, stream_metrics_parser

    # http_safety re-exports
    assert notifications._ip_is_blocked is http_safety._ip_is_blocked
    assert notifications._PinnedNetworkBackend is http_safety._PinnedNetworkBackend
    assert notifications._build_pinned_transport is http_safety._build_pinned_transport
    assert async_stream_engine._PinnedNetworkBackend is http_safety._PinnedNetworkBackend
    assert http_safety.sanitize_url("https://user:pass@example.com:8443/v1/chat?token=abc#frag") == (
        "https://example.com:8443/v1/chat"
    )

    # sse_parser & stream_writer re-exports
    assert async_stream_engine._parse_openai_sse_chunk is sse_parser._parse_openai_sse_chunk
    assert async_stream_engine._parse_anthropic_sse_chunk is sse_parser._parse_anthropic_sse_chunk
    assert async_stream_engine.JTL_FIELDNAMES is stream_writer.JTL_FIELDNAMES

    # execution_persistence re-exports
    assert execution_lifecycle.persist_project is execution_persistence.persist_project
    assert execution_lifecycle.persist_execution is execution_persistence.persist_execution
    assert execution_lifecycle.active_environment is execution_persistence.active_environment
    assert execution_lifecycle.check_environment_limits is execution_persistence.check_environment_limits

    # report_parser re-exports
    assert report_parser._Accumulator is jtl_accumulator._Accumulator
    assert report_parser._latency_stats is jtl_accumulator._latency_stats
    assert callable(stream_metrics_parser.parse_stream_metrics)

    # AsyncBufferedStreamWriter direct batch write
    jtl_path = tmp_path / "results.jtl"
    stream_path = tmp_path / "stream_metrics.jsonl"
    stop_event = asyncio.Event()
    writer = stream_writer.AsyncBufferedStreamWriter(jtl_path, stream_path, stop_event, batch_size=2)
    writer.start()
    row = {k: "" for k in stream_writer.JTL_FIELDNAMES}
    row.update({"label": "chat", "elapsed": 42, "success": "true"})
    await writer.record_sample(row, {"label": "chat", "ttft_ms": 12.5, "output_tokens": 5})
    await writer.close()
    assert writer.sample_count == 1
    assert "chat" in jtl_path.read_text(encoding="utf-8")
    assert "12.5" in stream_path.read_text(encoding="utf-8")


# ── Module D: Migrations, WatchGoal Cascade, Engine Dispose, Context Truncation


@pytest.mark.asyncio
async def test_zero_dep_schema_migrations_v3_idempotent(tmp_path, monkeypatch):
    db_file = tmp_path / "mig.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_async_session_factory", None)
    try:
        await init_db()
        await init_db()  # Idempotent second run
        engine = get_engine()
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT version FROM schema_migrations ORDER BY version"))).fetchall()
            versions = [r[0] for r in rows]
        assert 1 in versions
        assert 2 in versions
        assert 3 in versions
    finally:
        if db_mod._engine is not None:
            await db_mod._engine.dispose()


@pytest.mark.asyncio
async def test_forget_project_cascades_watch_goals_and_run_logs(tmp_path, monkeypatch):
    from app.api import project_routes
    from app.services import goal_runtime as gr_mod
    from app.services.storage import store

    db_file = tmp_path / "cascade.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_async_session_factory", None)
    await init_db()
    factory = get_session_factory()

    try:
        async with factory() as session:
            session.add(
                WatchGoalModel(
                    id="goal-1",
                    project_id="proj-del",
                    name="Nightly watch",
                    interval_seconds=3600,
                    status="active",
                )
            )
            await session.flush()
            session.add(
                GoalRunLogModel(
                    id="log-1",
                    goal_id="goal-1",
                    status="ok",
                )
            )
            await session.commit()

        gr_mod.goal_runtime._locks["goal-1"] = asyncio.Lock()
        monkeypatch.setattr(store, "delete_project", lambda pid: None)

        await project_routes._forget_project("proj-del", [])

        async with factory() as session:
            goals = (await session.execute(select(WatchGoalModel).where(WatchGoalModel.project_id == "proj-del"))).scalars().all()
            logs = (await session.execute(select(GoalRunLogModel).where(GoalRunLogModel.goal_id == "goal-1"))).scalars().all()
        assert goals == []
        assert logs == []
        assert "goal-1" not in gr_mod.goal_runtime._locks
    finally:
        if db_mod._engine is not None:
            await db_mod._engine.dispose()


def test_truncate_tool_output_and_base_adapter_truncation():
    short = "hello world"
    assert truncate_tool_output(short, max_chars=100) == short

    big = "HEAD_" + ("A" * 5000) + "_MIDDLE_" + ("B" * 5000) + "_TAIL"
    truncated = truncate_tool_output(big, max_chars=1000)
    assert len(truncated) <= 1000
    assert truncated.startswith("HEAD_")
    assert truncated.endswith("_TAIL")
    assert "truncated" in truncated

    class _DummyAdapter(BaseAIAdapter):
        @property
        def provider_name(self) -> str:
            return "dummy"

        async def chat(self, messages, tools=None, **kwargs):
            raise NotImplementedError

        async def chat_stream(self, messages, tools=None, **kwargs):
            raise NotImplementedError

        async def generate(self, prompt, **kwargs):
            raise NotImplementedError

    adapter = _DummyAdapter(api_key="", model="dummy", max_tokens=2000)
    huge_tool_content = "START_MARKER " + ("x" * (DEFAULT_MAX_TOOL_OUTPUT_CHARS + 5000)) + " END_MARKER"
    msgs = [
        AIChatMessage(role="system", content="sys"),
        AIChatMessage(role="user", content="run"),
        AIChatMessage(role="assistant", content="calling tool", tool_calls=[{"id": "c1", "name": "t", "arguments": {}}]),
        AIChatMessage(role="tool", tool_call_id="c1", content=huge_tool_content),
    ]
    out = adapter._truncate_messages(msgs)
    tool_msg = next(m for m in out if m.role == "tool")
    assert len(tool_msg.content) <= DEFAULT_MAX_TOOL_OUTPUT_CHARS
    assert "START_MARKER" in tool_msg.content
    assert "END_MARKER" in tool_msg.content


def test_main_lifespan_registers_db_engine_dispose():
    main_text = Path("app/main.py").read_text(encoding="utf-8")
    assert "_dispose_db_engine" in main_text
    assert "get_engine().dispose()" in main_text
