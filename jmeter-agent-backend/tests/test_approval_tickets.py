"""SQLite-persisted approval tickets: non-blocking headless flow, single-use, tamper-proof hashing."""
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.models.db import ApprovalTicketRow, get_session_factory, init_db
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.confirmations import confirmations


@pytest.mark.asyncio
async def test_headless_require_approval_returns_ticket_immediately(tmp_path, monkeypatch):
    await init_db()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - 'staging.*'\nmax_threads: 100\nauto_approve_tools:\n  - execute_test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    calls: list[tuple[str, int]] = []

    async def handler(target_url: str, threads: int):
        calls.append((target_url, threads))
        return {"status": "started"}

    registry = ToolRegistry(source="mcp")
    registry.register(Tool(
        "execute_test", "run load test",
        {"type": "object", "properties": {"target_url": {"type": "string"}, "threads": {"type": "integer"}}},
        handler, risk="execute",
    ))

    started = time.monotonic()
    result = await registry.execute("execute_test", {"target_url": "https://staging.local/api", "threads": 500})
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert not result.success
    assert result.data["status"] == "approval_required"
    assert len(result.data["ticket_id"]) == 32
    assert calls == []

    # Approve ticket and execute once
    ticket_id = result.data["ticket_id"]
    decided = await confirmations.decide_ticket(ticket_id, approved=True)
    assert decided["status"] == "approved"

    # Tampered arguments must be rejected (TOCTOU protection)
    tampered = await registry.execute(
        "execute_test",
        {"target_url": "https://staging.local/api", "threads": 5000},
        approval_ticket_id=ticket_id,
    )
    assert not tampered.success
    assert calls == []

    # Exact arguments succeed once
    ok = await registry.execute(
        "execute_test",
        {"target_url": "https://staging.local/api", "threads": 500},
        approval_ticket_id=ticket_id,
    )
    assert ok.success
    assert calls == [("https://staging.local/api", 500)]

    # Replaying consumed ticket is rejected
    replay = await registry.execute(
        "execute_test",
        {"target_url": "https://staging.local/api", "threads": 500},
        approval_ticket_id=ticket_id,
    )
    assert not replay.success
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_expired_ticket_is_rejected(tmp_path, monkeypatch):
    await init_db()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("allowed_hosts: []\n", encoding="utf-8")
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    outcome = await confirmations.ask_with_policy("execute_test", {"target_url": "https://other.local"})
    assert outcome.status == "approval_required"
    ticket_id = outcome.ticket_id
    await confirmations.decide_ticket(ticket_id, approved=True)

    # Backdate expires_at in SQLite
    async with get_session_factory()() as session:
        row = await session.get(ApprovalTicketRow, ticket_id)
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        await session.commit()

    retry = await confirmations.ask_with_policy(
        "execute_test", {"target_url": "https://other.local"}, approval_ticket_id=ticket_id
    )
    assert retry.status == "denied"
    assert "expired" in (retry.reason or "").lower()
