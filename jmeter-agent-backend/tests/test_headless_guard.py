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


def test_headless_rejects_overlapping_approval_and_mcp_tokens(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'HOST', '0.0.0.0')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['shared-token'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'shared-token')
    monkeypatch.setattr(settings, 'ALLOWED_HOSTS', ['mcp.internal.example'])
    with pytest.raises(RuntimeError, match='overlap'):
        validate_deployment_security()


@pytest.mark.asyncio
async def test_headless_requires_auth_for_report_dashboards(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    app = FastAPI()
    app.add_api_route('/reports/run1/html/index.html', lambda: {'ok': True}, methods=['GET'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['mcp.internal.example'])

    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    async with httpx.AsyncClient(transport=transport, base_url='http://mcp.internal.example') as client:
        unauth = await client.get('/reports/run1/html/index.html')
        assert unauth.status_code == 401
        regular = await client.get('/reports/run1/html/index.html', headers={'Authorization': 'Bearer mcp-token-abc'})
        assert regular.status_code == 403
        privileged = await client.get('/reports/run1/html/index.html', headers={'Authorization': 'Bearer approval-token-xyz'})
        assert privileged.status_code == 200


@pytest.mark.asyncio
async def test_headless_restricts_regular_mcp_tokens_to_mcp_and_readonly_approvals(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    app = FastAPI()
    app.add_api_route('/api/v1/mcp', lambda: {'ok': True}, methods=['POST'])
    app.add_api_route('/api/v1/mcp/status', lambda: {'ok': True}, methods=['GET'])
    app.add_api_route('/api/v1/approvals', lambda: [], methods=['GET'])
    app.add_api_route('/api/v1/test-plans/p1/execute', lambda: {'started': True}, methods=['POST'])
    app.add_api_route('/api/v1/system/paths', lambda: {'updated': True}, methods=['PUT'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['mcp.internal.example'])

    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    mcp_headers = {'Authorization': 'Bearer mcp-token-abc'}
    admin_headers = {'Authorization': 'Bearer approval-token-xyz'}
    async with httpx.AsyncClient(transport=transport, base_url='http://mcp.internal.example') as client:
        assert (await client.post('/api/v1/mcp', headers=mcp_headers)).status_code == 200
        assert (await client.get('/api/v1/mcp/status', headers=mcp_headers)).status_code == 200
        assert (await client.get('/api/v1/approvals', headers=mcp_headers)).status_code == 200

        exec_blocked = await client.post('/api/v1/test-plans/p1/execute', headers=mcp_headers)
        assert exec_blocked.status_code == 403
        paths_blocked = await client.put('/api/v1/system/paths', headers=mcp_headers)
        assert paths_blocked.status_code == 403

        assert (await client.post('/api/v1/test-plans/p1/execute', headers=admin_headers)).status_code == 200
        assert (await client.put('/api/v1/system/paths', headers=admin_headers)).status_code == 200


@pytest.mark.asyncio
async def test_headless_allows_loopback_healthcheck_only_from_loopback(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])

    app = FastAPI()
    app.add_api_route('/health', lambda: {'status': 'healthy'}, methods=['GET'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['mcp.internal.example'])

    loopback_transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 50001))
    async with httpx.AsyncClient(transport=loopback_transport, base_url='http://127.0.0.1:8000') as client:
        ok = await client.get('/health')
        assert ok.status_code == 200

    remote_transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 50002))
    async with httpx.AsyncClient(transport=remote_transport, base_url='http://127.0.0.1:8000') as client:
        blocked = await client.get('/health')
        assert blocked.status_code == 400


@pytest.mark.asyncio
async def test_headless_confirmation_decide_rejects_regular_mcp_token(monkeypatch):
    from app.api.system_routes import decide_confirmation

    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    app = FastAPI()
    app.add_api_route('/api/v1/confirmations/{confirmation_id}', decide_confirmation, methods=['POST'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['mcp.internal.example'])

    transport = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321))
    async with httpx.AsyncClient(transport=transport, base_url='http://mcp.internal.example') as client:
        forbidden = await client.post(
            '/api/v1/confirmations/nonexistent',
            headers={'Authorization': 'Bearer mcp-token-abc'},
            json={'approved': True},
        )
        assert forbidden.status_code == 403

        # With privileged token, auth passes and reaches the confirmation lookup (409 for nonexistent)
        allowed = await client.post(
            '/api/v1/confirmations/nonexistent',
            headers={'Authorization': 'Bearer approval-token-xyz'},
            json={'approved': True},
        )
        assert allowed.status_code == 409


@pytest.mark.asyncio
async def test_headless_root_path_stripping_for_mcp_and_health(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-token-abc'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'approval-token-xyz')

    app = FastAPI()
    app.add_api_route('/health', lambda: {'status': 'healthy'}, methods=['GET'])
    app.add_api_route('/api/v1/mcp/status', lambda: {'ok': True}, methods=['GET'])
    app.add_api_route('/api/v1/projects', lambda: {'items': []}, methods=['GET'])
    app.add_middleware(LocalAccessMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['mcp.internal.example'])

    # Mounted behind reverse proxy with root_path='/jmeter'
    transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 44321), root_path='/jmeter')
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
        health = await client.get('/jmeter/health')
        assert health.status_code == 200

    remote = httpx.ASGITransport(app=app, client=('203.0.113.10', 44321), root_path='/jmeter')
    async with httpx.AsyncClient(transport=remote, base_url='http://mcp.internal.example') as client:
        mcp_ok = await client.get('/jmeter/api/v1/mcp/status', headers={'Authorization': 'Bearer mcp-token-abc'})
        assert mcp_ok.status_code == 200
        rest_forbidden = await client.get('/jmeter/api/v1/projects', headers={'Authorization': 'Bearer mcp-token-abc'})
        assert rest_forbidden.status_code == 403
        unauth = await client.get('/jmeter/api/v1/projects')
        assert unauth.status_code == 401
