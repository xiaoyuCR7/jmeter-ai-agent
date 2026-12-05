"""Privileged approval ticket HTTP API (via routes.router) and real MCP + JMX E2E flow."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.api import routes
from app.core import local_access
from app.core.config import settings

_REAL_IS_AUTHORIZED = local_access.is_authorized
_REAL_IS_LOOPBACK_CLIENT = local_access.is_loopback_client


@pytest.fixture(autouse=True)
def _restore_real_local_access(monkeypatch):
    """Keep real auth & loopback checks active without modifying shared conftest.py."""
    monkeypatch.setattr(local_access, "is_authorized", _REAL_IS_AUTHORIZED)
    monkeypatch.setattr(local_access, "is_loopback_client", _REAL_IS_LOOPBACK_CLIENT)


from app.middleware.local_guard import LocalAccessMiddleware, TrustedHostMiddleware
from app.models.db import ApprovalTicketRow, get_session_factory, init_db
from app.models.schemas import APIEndpoint, TestConfig as LoadConfig
from app.services.confirmations import confirmations
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.mcp_server import MCPServer


def _api_app() -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["mcp.internal.example"])
    return app


def _write_real_jmx(plans_dir: Path, name: str, base_url: str, *, users: int = 20, duration: int = 60) -> Path:
    xml_text = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name="health", method="GET", path="/api/health")],
        LoadConfig(test_type="baseline", concurrent_users=users, duration_seconds=duration),
        base_url,
    )
    jmx_path = plans_dir / name
    jmx_path.parent.mkdir(parents=True, exist_ok=True)
    jmx_path.write_text(xml_text, encoding="utf-8")
    return jmx_path


@pytest.mark.asyncio
async def test_decide_auth_and_status_codes_403_404_409(tmp_path, monkeypatch):
    await init_db()
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))
    jmx_path = _write_real_jmx(plans_dir, "over_budget.jmx", "https://staging.example.internal", users=200, duration=60)

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - '*.example.internal'\nmax_threads: 50\nmax_duration_seconds: 300\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-regular-token"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "approval-admin-token")

    outcome = await confirmations.ask_with_policy("execute_test", {"jmx_path": str(jmx_path)})
    assert outcome.status == "approval_required"
    ticket_id = outcome.ticket_id

    app = _api_app()
    transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://mcp.internal.example") as client:
        # Listing pending tickets works for authorized caller via /api/v1/approvals mounted in routes.py
        listed = await client.get("/api/v1/approvals", headers={"Authorization": "Bearer mcp-regular-token"})
        assert listed.status_code == 200
        assert any(t["ticket_id"] == ticket_id for t in listed.json())

        # Regular MCP token MUST NOT be allowed to self-approve (403)
        forbidden = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer mcp-regular-token"},
            json={"approved": True},
        )
        assert forbidden.status_code == 403

        # Unknown ticket ID returns 404
        not_found = await client.post(
            "/api/v1/approvals/non-existent-ticket-id/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": True},
        )
        assert not_found.status_code == 404

        # Privileged approval token succeeds (200)
        approved = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": True},
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"

        # Re-deciding an already-decided ticket returns 409 Conflict
        conflict_decided = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": False},
        )
        assert conflict_decided.status_code == 409

        # Expired pending ticket also returns 409 Conflict
        expired_outcome = await confirmations.ask_with_policy("execute_test", {"jmx_path": str(jmx_path)})
        expired_id = expired_outcome.ticket_id
        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        async with get_session_factory()() as session:
            await session.execute(
                update(ApprovalTicketRow)
                .where(ApprovalTicketRow.ticket_id == expired_id)
                .values(expires_at=past)
            )
            await session.commit()

        conflict_expired = await client.post(
            f"/api/v1/approvals/{expired_id}/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": True},
        )
        assert conflict_expired.status_code == 409


@pytest.mark.asyncio
async def test_real_mcp_and_jmx_approval_ticket_e2e_and_single_use(tmp_path, monkeypatch):
    await init_db()
    plans_dir = tmp_path / "test_plans"
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(plans_dir))
    jmx_path = _write_real_jmx(plans_dir, "e2e_plan.jmx", "https://staging.example.internal", users=120, duration=60)

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        "allowed_hosts:\n  - '*.example.internal'\nmax_threads: 50\nmax_duration_seconds: 300\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-regular-token"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "approval-admin-token")

    executed_paths: list[str] = []

    async def run_jmx(jmx_path: str):
        executed_paths.append(jmx_path)
        return {"status": "started", "jmx_path": jmx_path}

    server = MCPServer()
    server.register_tool(
        "execute_test",
        "Run JMeter test plan",
        {"type": "object", "properties": {"jmx_path": {"type": "string"}}, "required": ["jmx_path"]},
        run_jmx,
        risk="execute",
    )

    init_resp = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        },
    }))
    instructions = init_resp["result"]["instructions"].lower()
    assert "get_execution_evidence" in instructions
    assert "tight" in instructions or "polling" in instructions
    assert "approval_ticket_id" in instructions

    # 1. First MCP call triggers approval_required due to real JMX thread count (120 > 50)
    first = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "execute_test", "arguments": {"jmx_path": str(jmx_path)}},
    }))
    assert first["result"]["isError"] is True
    payload = json.loads(first["result"]["content"][0]["text"])
    assert payload["data"]["status"] == "approval_required"
    ticket_id = payload["data"]["ticket_id"]
    assert payload["data"]["reason"]
    assert executed_paths == []

    # 2. Operator approves ticket via real HTTP API
    app = _api_app()
    transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://mcp.internal.example") as client:
        approve_resp = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": True},
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["status"] == "approved"

    # 3. Retry exact MCP call with _meta.approval_ticket_id succeeds
    second = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {
            "name": "execute_test",
            "arguments": {"jmx_path": str(jmx_path)},
            "_meta": {"approval_ticket_id": ticket_id},
        },
    }))
    assert second["result"]["isError"] is False
    assert executed_paths == [str(jmx_path)]

    # 4. Replaying the consumed ticket must be rejected
    replay = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {
            "name": "execute_test",
            "arguments": {"jmx_path": str(jmx_path)},
            "_meta": {"approval_ticket_id": ticket_id},
        },
    }))
    assert replay["result"]["isError"] is True
    assert executed_paths == [str(jmx_path)]
