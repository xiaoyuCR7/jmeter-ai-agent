"""Regression tests for agent loop timeout, BaseAgent.stream cleanup, BaseAIAdapter close shield, and memory storage."""
from __future__ import annotations

import asyncio
from contextlib import aclosing

import aiosqlite
import pytest

from app.services.ai.adapters.base import BaseAIAdapter
from app.services.ai.agent.base import BaseAgent
from app.services.ai.agent.loop import execute_tool
from types import SimpleNamespace
from app.services.ai.agent.tool_registry import ToolRegistry
from app.services.ai.agent.types import AgentResult, ToolResult
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.storage import MemoryDatabase


@pytest.mark.asyncio
async def test_execute_tool_does_not_double_wrap_confirmation_wait():
    registry = ToolRegistry()

    fake_tool = SimpleNamespace(name="slow_confirm_tool", timeout_seconds=0.05, require_confirmation=True)
    registry.get = lambda _name: fake_tool  # type: ignore[method-assign]

    async def slow_execute(name, args):
        # Simulate confirmation wait taking longer than tool.timeout_seconds before handler runs.
        await asyncio.sleep(0.12)
        return ToolResult(True, data={"ok": True}, tool_name=name)

    registry.execute = slow_execute  # type: ignore[method-assign]
    result = await execute_tool(registry, "slow_confirm_tool", {})
    assert result.success is True
    assert result.data == {"ok": True}


@pytest.mark.asyncio
async def test_base_agent_stream_aclose_does_not_reraise_failed_task():
    class DummyAgent(BaseAgent):
        async def run(self, task: str, context=None) -> AgentResult:
            return AgentResult(True, "ok")

    agent = DummyAgent(name="dummy", adapter=None, tools=ToolRegistry())

    async def failing_op():
        agent.emit("progress", "step 1")
        raise RuntimeError("boom")

    seen = []
    async with aclosing(agent.stream(failing_op)) as stream:
        async for ev in stream:
            seen.append(ev.type)
            break
    assert seen == ["progress"]


@pytest.mark.asyncio
async def test_adapter_operation_shields_close_client_on_cancellation():
    closed = asyncio.Event()

    class FakeClient:
        async def close(self):
            await asyncio.sleep(0.05)
            closed.set()

    class DummyAdapter(BaseAIAdapter):
        def __init__(self):
            self.client = FakeClient()

        async def chat(self, *args, **kwargs):
            return ""

        async def chat_stream(self, *args, **kwargs):
            yield ""

        async def chat_with_tools(self, *args, **kwargs):
            return None

        async def generate(self, *args, **kwargs):
            return "" 

    adapter = DummyAdapter()
    started = asyncio.Event()

    async def worker():
        async with adapter._operation():
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(worker())
    await started.wait()
    await adapter.retire()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(closed.wait(), timeout=1.0)
    assert adapter._closed is True


@pytest.mark.asyncio
async def test_memory_store_adopt_legacy_handles_empty_column_overlap(tmp_path, monkeypatch):
    from app.core import config

    monkeypatch.setattr(config.settings, "BASE_DIR", str(tmp_path))
    legacy_path = tmp_path / "legacy_facts.db"
    main_path = tmp_path / "memory.db"

    async with aiosqlite.connect(str(legacy_path)) as legacy_db:
        await legacy_db.execute("CREATE TABLE facts (unrelated_col TEXT)")
        await legacy_db.execute("INSERT INTO facts VALUES ('x')")
        await legacy_db.commit()

    class DummyStore(MemoryDatabase):
        TABLE = "facts"
        LEGACY_FILE = "legacy_facts.db"

        async def _ensure_schema(self, db):
            await db.execute("CREATE TABLE IF NOT EXISTS facts (id TEXT PRIMARY KEY)")

    store = DummyStore(db_path=str(main_path))
    db = await store._get_db()
    await store._ensure_schema(db)
    store._adopted = False
    await store._adopt_legacy(db)
    assert store._adopted is True
    assert (tmp_path / "legacy_facts.db.migrated").exists()
    await store.close()


def test_fact_ledger_jtl_hash_handles_directory_and_missing(tmp_path):
    assert FactLedger._jtl_hash(str(tmp_path)) == ""
    assert FactLedger._jtl_hash(str(tmp_path / "missing.jtl")) == ""
    assert FactLedger._jtl_hash("") == ""
