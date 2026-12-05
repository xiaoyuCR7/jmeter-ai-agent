"""Headless deployment mode: non-loopback remote MCP access with scoped Bearer tokens."""
import httpx
import pytest
from fastapi import FastAPI

from app.core import local_access
from app.core.config import settings, validate_deployment_security
from app.middleware.local_guard import LocalAccessMiddleware, TrustedHostMiddleware


def _headless_app(allowed_hosts: list[str]):
    app = FastAPI()
    app.add_api_route('/api/v1/mcp/status', lambda: {'ok': True}, methods=['GET'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    return app


def test_headless_rejects_empty_mcp_tokens(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'HOST', '0.0.0.0')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', [])
    monkeypatch.setattr(settings, 'ALLOWED_HOSTS', ['mcp.internal.example'])
    with pytest.raises(RuntimeError, match='MCP_API_TOKENS'):
        validate_deployment_security()


def test_headless_rejects_wildcard_allowed_hosts(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'HOST', '0.0.0.0')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['secret-mcp-token-123'])
    monkeypatch.setattr(settings, 'ALLOWED_HOSTS', ['*'])
    with pytest.raises(RuntimeError, match='ALLOWED_HOSTS'):
        validate_deployment_security()


def test_headless_accepts_valid_configuration(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'HOST', '0.0.0.0')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['secret-mcp-token-123'])
    monkeypatch.setattr(settings, 'ALLOWED_HOSTS', ['mcp.internal.example'])
    validate_deployment_security()


@pytest.mark.asyncio
async def test_headless_allows_non_loopback_with_valid_host_and_bearer(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    app = _headless_app(['mcp.internal.example'])
    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    async with httpx.AsyncClient(transport=transport, base_url='http://mcp.internal.example') as client:
        ok = await client.get('/api/v1/mcp/status', headers={'Authorization': 'Bearer mcp-token-abc'})
        assert ok.status_code == 200
        assert ok.json() == {'ok': True}

        bad_token = await client.get('/api/v1/mcp/status', headers={'Authorization': 'Bearer wrong'})
        assert bad_token.status_code == 401

        no_token = await client.get('/api/v1/mcp/status')
        assert no_token.status_code == 401


@pytest.mark.asyncio
async def test_headless_still_rejects_untrusted_host(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])

    app = _headless_app(['mcp.internal.example'])
    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    async with httpx.AsyncClient(transport=transport, base_url='http://evil.invalid') as client:
        resp = await client.get('/api/v1/mcp/status', headers={'Authorization': 'Bearer mcp-token-abc'})
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_local_mode_still_blocks_non_loopback(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'local')
    app = _headless_app(['localhost'])
    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    async with httpx.AsyncClient(transport=transport, base_url='http://localhost') as client:
        resp = await client.get('/api/v1/mcp/status')
        assert resp.status_code == 403


def test_approval_authorization_rejects_regular_mcp_token_in_headless(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    mcp_scope = {
        'type': 'http',
        'headers': [(b'authorization', b'Bearer mcp-token-abc')],
    }
    approval_scope = {
        'type': 'http',
        'headers': [(b'authorization', b'Bearer approval-token-xyz')],
    }
    assert local_access.is_authorized(mcp_scope) is True
    assert local_access.is_approval_authorized(mcp_scope) is False
    assert local_access.is_approval_authorized(approval_scope) is True
