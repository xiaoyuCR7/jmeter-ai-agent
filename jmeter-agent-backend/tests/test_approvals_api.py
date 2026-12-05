"""Privileged approval ticket HTTP API and MCP anti-polling / _meta.approval_ticket_id flow."""
import json
import httpx
import pytest
from fastapi import FastAPI

from app.api.approvals import router as approvals_router
from app.core.config import settings
from app.middleware.local_guard import LocalAccessMiddleware, TrustedHostMiddleware
from app.models.db import init_db
from app.services.confirmations import confirmations
from app.services.mcp_server import MCPServer


def _approvals_app():
    app = FastAPI()
    app.include_router(approvals_router)
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["mcp.internal.example"])
    return app


@pytest.mark.asyncio
async def test_decide_rejects_regular_mcp_token_and_accepts_approval_token(tmp_path, monkeypatch):
    await init_db()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("allowed_hosts: []\n", encoding="utf-8")
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))
    monkeypatch.setattr(settings, "MCP_API_TOKENS", ["mcp-regular-token"])
    monkeypatch.setattr(settings, "APPROVAL_API_TOKEN", "approval-admin-token")

    outcome = await confirmations.ask_with_policy("execute_test", {"target_url": "https://other.local"})
    assert outcome.status == "approval_required"
    ticket_id = outcome.ticket_id

    app = _approvals_app()
    transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://mcp.internal.example") as client:
        # Listing pending tickets works for authorized caller
        listed = await client.get("/api/v1/approvals", headers={"Authorization": "Bearer mcp-regular-token"})
        assert listed.status_code == 200
        assert any(t["ticket_id"] == ticket_id for t in listed.json())

        # Regular MCP token MUST NOT be allowed to self-approve
        forbidden = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer mcp-regular-token"},
            json={"approved": True},
        )
        assert forbidden.status_code == 403

        # Privileged approval token succeeds
        approved = await client.post(
            f"/api/v1/approvals/{ticket_id}/decide",
            headers={"Authorization": "Bearer approval-admin-token"},
            json={"approved": True},
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"


@pytest.mark.asyncio
async def test_mcp_initialize_instructions_and_meta_ticket_execution(tmp_path, monkeypatch):
    await init_db()
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("allowed_hosts: []\n", encoding="utf-8")
    monkeypatch.setattr(settings, "DEPLOY_MODE", "headless")
    monkeypatch.setattr(settings, "POLICY_FILE", str(policy_file))

    called: list[str] = []

    async def run_load(target_url: str):
        called.append(target_url)
        return {"status": "started"}

    server = MCPServer()
    server.register_tool(
        "execute_test",
        "Run load test",
        {"type": "object", "properties": {"target_url": {"type": "string"}}, "required": ["target_url"]},
        run_load,
        risk="execute",
    )

    init_resp = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test-client", "version": "1.0"}},
    }))
    instructions = init_resp["result"]["instructions"].lower()
    assert "get_execution_evidence" in instructions
    assert "tight" in instructions or "polling" in instructions
    assert "approval_ticket_id" in instructions

    first = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "execute_test", "arguments": {"target_url": "https://staging.local/a"}},
    }))
    assert first["result"]["isError"] is True
    payload = json.loads(first["result"]["content"][0]["text"])
    ticket_id = payload["data"]["ticket_id"]
    assert called == []

    await confirmations.decide_ticket(ticket_id, approved=True)

    second = await server.handle_request(json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {
            "name": "execute_test",
            "arguments": {"target_url": "https://staging.local/a"},
            "_meta": {"approval_ticket_id": ticket_id},
        },
    }))
    assert second["result"]["isError"] is False
    assert called == ["https://staging.local/a"]
