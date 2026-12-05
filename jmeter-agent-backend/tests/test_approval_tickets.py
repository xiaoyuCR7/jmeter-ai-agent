"""SQLite-persisted approval tickets: non-blocking headless flow, TOCTOU JMX hashing, atomic concurrency."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

import pytest

from app.core.config import settings
from app.models.db import ApprovalTicketRow, get_session_factory, init_db
from app.models.schemas import APIEndpoint, TestConfig as LoadConfig
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.ai.agent.tools.jmeter import _with_script_approval
from app.services.confirmations import TicketNotFoundError, TicketStateError, approved_details, confirmations
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.jmeter.script_risk import ScriptApprovalRequired


def _write_jmx(plans_dir: Path, filename: str, base_url: str, users: int = 20, duration: int = 60) -> Path:
    xml_text = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name="orders", method="GET", path="/api/orders")],
        LoadConfig(test_type="baseline", concurrent_users=users, duration_seconds=duration),
        base_url,
    )
    jmx_path = plans_dir / filename
    jmx_path.parent.mkdir(parents=True, exist_ok=True)
    jmx_path.write_text(xml_text, encoding="utf-8")
    return jmx_path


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

    # Re-deciding an already-decided ticket raises TicketStateError (409)
    with pytest.raises(TicketStateError):
        await confirmations.decide_ticket(ticket_id, approved=False)

    # Non-existent ticket raises TicketNotFoundError (404)
    with pytest.raises(TicketNotFoundError):
        await confirmations.decide_ticket("0" * 32, approved=True)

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
async def test_jmx_toctou_modification_invalidates_approved_ticket(tmp_path, monkeypatch):
    await init_db()
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - 'staging.*'\nmax_threads: 50\nauto_approve_tools:\n  - execute_test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    jmx_path = _write_jmx(plans_dir, "toctou.jmx", "https://staging.api.local", users=200, duration=60)
    outcome = await confirmations.ask_with_policy("execute_test", {"jmx_path": str(jmx_path)})
    assert outcome.status == "approval_required"
    ticket_id = outcome.ticket_id
    await confirmations.decide_ticket(ticket_id, approved=True)

    # Mutate .jmx bytes on disk AFTER human approval
    jmx_path.write_text(jmx_path.read_text(encoding="utf-8") + "\n<!-- tampered -->\n", encoding="utf-8")

    retry = await confirmations.ask_with_policy(
        "execute_test", {"jmx_path": str(jmx_path)}, approval_ticket_id=ticket_id
    )
    assert retry.status == "denied"
    assert "jmx" in (retry.reason or "").lower() or "match" in (retry.reason or "").lower()


@pytest.mark.asyncio
async def test_concurrent_ticket_consumption_allows_exactly_one(tmp_path, monkeypatch):
    await init_db()
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - 'staging.*'\nmax_threads: 50\nauto_approve_tools:\n  - execute_test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    jmx_path = _write_jmx(plans_dir, "race.jmx", "https://staging.api.local", users=200, duration=60)
    outcome = await confirmations.ask_with_policy("execute_test", {"jmx_path": str(jmx_path)})
    assert outcome.status == "approval_required"
    ticket_id = outcome.ticket_id
    await confirmations.decide_ticket(ticket_id, approved=True)

    results = await asyncio.gather(
        *[
            confirmations.ask_with_policy(
                "execute_test", {"jmx_path": str(jmx_path)}, approval_ticket_id=ticket_id
            )
            for _ in range(5)
        ]
    )
    approved_count = sum(1 for r in results if r.status == "approved")
    denied_count = sum(1 for r in results if r.status == "denied")
    assert approved_count == 1
    assert denied_count == 4


@pytest.mark.asyncio
async def test_with_script_approval_fails_fast_in_headless_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", "")
    approved_details.set(None)

    async def run_needs_script(jmx_path, **kwargs):
        if kwargs.get("approved_sha256") != "deadbeef":
            raise ScriptApprovalRequired([{"name": "Groovy Signer", "kind": "JSR223PreProcessor"}], "deadbeef")
        return {"ok": True}

    started = time.monotonic()
    with pytest.raises(ValueError, match="Explicit approval ticket is required"):
        await _with_script_approval(run_needs_script, "execute_test", "/tmp/plan.jmx")
    assert time.monotonic() - started < 1.0

    # When ticket approval sets matching plan_sha256, it succeeds without blocking
    approved_details.set({"plan_sha256": "deadbeef"})
    assert await _with_script_approval(run_needs_script, "execute_test", "/tmp/plan.jmx") == {"ok": True}

    # Same fail-fast behavior for ProductionRunNeedsConfirmation
    approved_details.set(None)

    async def run_needs_prod(jmx_path, **kwargs):
        if not kwargs.get("confirm_production"):
            raise ProductionRunNeedsConfirmation("prod", "https://prod.local", 100)
        return {"ok": "prod"}

    started = time.monotonic()
    with pytest.raises(ValueError, match="Explicit approval ticket is required"):
        await _with_script_approval(run_needs_prod, "execute_test", "/tmp/plan.jmx")
    assert time.monotonic() - started < 1.0

    approved_details.set({"production_approved": True})
    assert await _with_script_approval(run_needs_prod, "execute_test", "/tmp/plan.jmx") == {"ok": "prod"}
    approved_details.set(None)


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
