"""Tests for PR-D: async execution & capacity-search callbacks with SSRF & anti-DNS-rebinding guard."""
import hashlib
import hmac
import json
import socket
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import settings
from app.models.schemas import (
    DetailedTestSummary,
    TestConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
    TestSummary,
)
from app.services import experiments, notifications
from app.services.confirmations import compute_request_hash
from app.services.execution_lifecycle import execution_lifecycle
from app.services.storage import store


def _fake_addrinfo(ip: str):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    sockaddr = (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443)
    return [(family, socket.SOCK_STREAM, 6, '', sockaddr)]


@pytest.fixture
def mock_webhook_transport(monkeypatch):
    received: list[httpx.Request] = []
    replies: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        reply = replies.pop(0) if replies else 200
        return reply if isinstance(reply, httpx.Response) else httpx.Response(reply)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        notifications.httpx,
        'AsyncClient',
        lambda **kwargs: real_client(**{**kwargs, 'transport': httpx.MockTransport(handler)}),
    )
    monkeypatch.setattr(notifications, 'RETRY_DELAYS', (0, 0, 0))
    monkeypatch.setattr(notifications.settings, 'WEBHOOK_URL', None)
    monkeypatch.setattr(notifications.settings, 'WEBHOOK_SECRET', 'test-secret')
    monkeypatch.setattr(notifications.settings, 'WEBHOOK_ALLOWED_HOSTS', ['hooks.example.com', '*.callbacks.example.com'])
    monkeypatch.setattr(notifications.settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', False)
    return SimpleNamespace(
        received=received,
        replies=replies,
        bodies=lambda: [json.loads(r.content) for r in received],
    )


def test_validate_callback_url_fail_closed_when_whitelist_empty(monkeypatch):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', [])
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', False)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))

    with pytest.raises(ValueError, match='WEBHOOK_ALLOWED_HOSTS is empty'):
        notifications.validate_callback_url('https://hooks.example.com/cb')


def test_validate_callback_url_rejects_wildcard_only_and_unlisted_host(monkeypatch):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['*'])
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))
    with pytest.raises(ValueError, match='not allowed'):
        notifications.validate_callback_url('https://evil.example.org/cb')

    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['hooks.example.com'])
    with pytest.raises(ValueError, match='not allowed'):
        notifications.validate_callback_url('https://other.example.com/cb')


def test_validate_callback_url_scheme_and_credentials_checks(monkeypatch):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['hooks.example.com', 'localhost'])
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', False)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))

    with pytest.raises(ValueError, match='https'):
        notifications.validate_callback_url('http://hooks.example.com/cb')
    with pytest.raises(ValueError, match='https'):
        notifications.validate_callback_url('http://localhost:8080/cb')
    with pytest.raises(ValueError, match='credentials'):
        notifications.validate_callback_url('https://user:pass@hooks.example.com/cb')

    # Localhost http allowed only when WEBHOOK_ALLOW_PRIVATE_IPS=True and whitelisted
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', True)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('127.0.0.1'))
    assert notifications.validate_callback_url('http://localhost:8080/cb') == 'http://localhost:8080/cb'


@pytest.mark.parametrize('blocked_ip', [
    '127.0.0.1',
    '::1',
    '10.0.0.5',
    '172.16.0.10',
    '192.168.1.20',
    '169.254.169.254',
    '100.64.0.1',
    '::ffff:169.254.169.254',
    '::ffff:127.0.0.1',
])
def test_validate_callback_url_blocks_private_loopback_and_metadata_ips(monkeypatch, blocked_ip):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['hooks.example.com'])
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', False)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo(blocked_ip))

    with pytest.raises(ValueError, match='blocked private or metadata IP'):
        notifications.validate_callback_url('https://hooks.example.com/cb')


def test_validate_callback_url_always_blocks_cloud_metadata_even_when_private_allowed(monkeypatch):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['hooks.example.com'])
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', True)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('169.254.169.254'))

    with pytest.raises(ValueError, match='blocked private or metadata IP'):
        notifications.validate_callback_url('https://hooks.example.com/cb')


def test_validate_callback_url_accepts_public_whitelisted_https(monkeypatch):
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOWED_HOSTS', ['*.callbacks.example.com'])
    monkeypatch.setattr(settings, 'WEBHOOK_ALLOW_PRIVATE_IPS', False)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))

    url = 'https://ci.callbacks.example.com/webhook?token=abc'
    assert notifications.validate_callback_url(url) == url


@pytest.mark.asyncio
async def test_delivery_blocks_dns_rebinding_right_before_send(mock_webhook_transport, monkeypatch, caplog):
    # DNS rebinds to cloud metadata IP right when delivery attempts to send
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('169.254.169.254'))
    execution = TestExecutionInfo(
        id='exec-rebind',
        project_id='proj',
        test_plan_id='plan',
        status=TestExecutionStatus.COMPLETED,
        jmx_path='missing.jmx',
        context_snapshot={'callback': {'host': 'hooks.example.com', 'tag': 'pr-42'}},
    )
    notifications.register_execution_callback('exec-rebind', 'https://hooks.example.com/cb?secret=TOPSECRET')
    notifications._send('test.completed', execution)
    await notifications.drain()

    assert mock_webhook_transport.received == []
    assert 'SSRF guard blocked delivery' in caplog.text
    assert 'TOPSECRET' not in caplog.text


@pytest.mark.asyncio
async def test_per_execution_callback_delivers_with_hmac_and_tag(mock_webhook_transport, monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))
    from app.services import requirements as requirement_service
    monkeypatch.setattr(requirement_service, 'get_requirements', AsyncMock(return_value=None))

    start = datetime(2026, 12, 5, 10, 0, 0)
    execution = TestExecutionInfo(
        id='exec-cb-1',
        project_id='proj',
        test_plan_id='plan',
        status=TestExecutionStatus.COMPLETED,
        jmx_path='missing.jmx',
        start_time=start,
        end_time=start + timedelta(seconds=30),
        summary=DetailedTestSummary(
            total_requests=50, avg_response_time=40, min_response_time=5, max_response_time=100,
            error_rate=0.0, throughput=10.0, received_bytes_per_sec=100, sent_bytes_per_sec=50,
            percentiles={'p95': 80, 'p99': 95},
        ),
        context_snapshot={'callback': {'host': 'hooks.example.com', 'tag': 'pr-101'}},
    )
    notifications.register_execution_callback('exec-cb-1', 'https://hooks.example.com/cb?token=xyz')
    notifications._send('test.completed', execution)
    await notifications.drain()

    assert len(mock_webhook_transport.received) == 1
    req = mock_webhook_transport.received[0]
    body = mock_webhook_transport.bodies()[0]
    assert body['event'] == 'test.completed'
    assert body['callback_tag'] == 'pr-101'
    ts = req.headers['X-JMeter-Agent-Timestamp']
    expected_sig = 'sha256=' + hmac.new(b'test-secret', ts.encode() + b'.' + req.content, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(req.headers['X-JMeter-Agent-Signature'], expected_sig)


@pytest.mark.asyncio
async def test_capacity_search_emits_capacity_completed_callback_without_persisting_url(
    tmp_path, mock_webhook_transport, monkeypatch
):
    monkeypatch.setattr(settings, 'BASE_DIR', str(tmp_path))
    monkeypatch.setattr(settings, 'TEST_PLANS_DIR_DEFAULT', str(tmp_path / 'plans'))
    monkeypatch.setattr(settings, 'REPORTS_DIR_DEFAULT', str(tmp_path / 'reports'))
    monkeypatch.setattr(settings, 'AUTO_ANALYSIS_ENABLED', False)
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'local')
    monkeypatch.setattr(settings, 'POLICY_FILE', '')
    monkeypatch.setattr(socket, 'getaddrinfo', lambda host, port, **kw: _fake_addrinfo('93.184.216.34'))

    plans_dir = tmp_path / 'plans' / 'proj_cb'
    plans_dir.mkdir(parents=True, exist_ok=True)
    jmx = plans_dir / 'p.jmx'
    jmx.write_text('<jmeterTestPlan/>', encoding='utf-8')
    plan = TestPlanInfo(
        id='plan_cb',
        project_id='proj_cb',
        name='Cap Plan',
        jmx_path=str(jmx),
        created_at=datetime.now(),
        test_config=TestConfig(test_type='concurrency'),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, 'plan_cb', plan)

    prepared_map = {}

    async def fake_prepare(jmx_path, execution_id='', *, test_plan_id=None, threads=None, **kwargs):
        eid = f'exec_cap_{len(prepared_map)}'
        info = TestExecutionInfo(
            id=eid, project_id=plan.project_id, test_plan_id=plan.id,
            status=TestExecutionStatus.PENDING, jmx_path=jmx_path, source_jmx_path=jmx_path,
            report_dir=str(tmp_path / 'reports' / eid), log_path=str(tmp_path / 'reports' / eid / 'j.log'),
        )
        prepared_map[eid] = info
        return info

    async def fake_wait(eid):
        info = prepared_map[eid]
        info.status = TestExecutionStatus.COMPLETED
        info.summary = TestSummary(
            total_requests=100, error_count=0, error_rate=0.0, avg_response_time=20,
            min_response_time=5, max_response_time=50, throughput=50.0,
            percentiles={'p95': 40.0}, received_bytes_per_sec=100, sent_bytes_per_sec=50,
        )
        return info

    monkeypatch.setattr(execution_lifecycle, 'prepare', fake_prepare)
    monkeypatch.setattr(execution_lifecycle, 'submit_prepared', lambda prepared, **kw: None)
    monkeypatch.setattr(execution_lifecycle, 'wait', fake_wait)
    monkeypatch.setattr(experiments, 'requirement_verdict', AsyncMock(return_value='pass'))
    monkeypatch.setattr('app.services.evidence.load_generator_saturated', lambda _e: False)

    secret_cb = 'https://hooks.example.com/cap?secret=DO_NOT_SAVE'
    search = await experiments.start_capacity_search(
        plan.id,
        start_threads=10,
        max_threads=10,
        confirm_stop=False,
        refine_steps=0,
        callback_url=secret_cb,
        callback_tag='cap-job-7',
    )
    task = experiments._running.get(search.id)
    if task is not None:
        await task
    await notifications.drain()

    # Persisted search JSON must NOT contain the secret callback URL
    saved_json = (tmp_path / 'capacity_searches' / f'{search.id}.json').read_text(encoding='utf-8')
    assert 'DO_NOT_SAVE' not in saved_json
    assert 'cap-job-7' in saved_json

    assert len(mock_webhook_transport.received) == 1
    body = mock_webhook_transport.bodies()[0]
    assert body['event'] == 'capacity.completed'
    assert body['search_id'] == search.id
    assert body['capacity_threads'] == 10
    assert body['callback_tag'] == 'cap-job-7'


def test_request_hash_binds_callback_url_and_tag():
    h1 = compute_request_hash('execute_test', {'jmx_path': '/a.jmx', 'callback_url': 'https://hooks.example.com/1', 'callback_tag': 't1'})
    h2 = compute_request_hash('execute_test', {'jmx_path': '/a.jmx', 'callback_url': 'https://hooks.example.com/2', 'callback_tag': 't1'})
    h3 = compute_request_hash('execute_test', {'jmx_path': '/a.jmx', 'callback_url': 'https://hooks.example.com/1', 'callback_tag': 't2'})
    assert h1 != h2
    assert h1 != h3


@pytest.mark.asyncio
async def test_pinned_network_backend_dials_validated_ip_without_redns():
    dialed: list[tuple[str, int]] = []

    class FakeInnerBackend:
        async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, **kwargs):
            dialed.append((host, port))
            return 'fake-stream'

    backend = notifications._PinnedNetworkBackend(FakeInnerBackend(), 'hooks.example.com', ('93.184.216.34',))
    stream = await backend.connect_tcp('hooks.example.com', 443)
    assert stream == 'fake-stream'
    assert dialed == [('93.184.216.34', 443)]

    with pytest.raises(httpx.ConnectError, match='Unexpected callback host'):
        await backend.connect_tcp('evil.example.com', 443)


def test_register_execution_callback_does_not_evict_running_executions(monkeypatch):
    monkeypatch.setattr(notifications, '_execution_callbacks', {})
    monkeypatch.setattr(notifications, 'MAX_EXECUTION_CALLBACKS', 2)

    e1 = TestExecutionInfo(
        id='exec-run-1', project_id='p1', test_plan_id='tp1',
        status=TestExecutionStatus.RUNNING, jmx_path='/a.jmx', report_dir='/r', log_path='/l',
    )
    e2 = TestExecutionInfo(
        id='exec-run-2', project_id='p1', test_plan_id='tp1',
        status=TestExecutionStatus.PENDING, jmx_path='/a.jmx', report_dir='/r', log_path='/l',
    )
    monkeypatch.setitem(store.executions, 'exec-run-1', e1)
    monkeypatch.setitem(store.executions, 'exec-run-2', e2)

    notifications.register_execution_callback('exec-run-1', 'https://hooks.example.com/1', project_id='p1')
    notifications.register_execution_callback('exec-run-2', 'https://hooks.example.com/2', project_id='p1')

    with pytest.raises(ValueError, match='Too many active execution callbacks'):
        notifications.register_execution_callback('exec-run-3', 'https://hooks.example.com/3', project_id='p1')

    assert 'exec-run-1' in notifications._execution_callbacks
    assert 'exec-run-2' in notifications._execution_callbacks

    # Once exec-run-1 finishes, capacity can be reclaimed cleanly
    e1.status = TestExecutionStatus.COMPLETED
    notifications.register_execution_callback('exec-run-3', 'https://hooks.example.com/3', project_id='p1')
    assert 'exec-run-1' not in notifications._execution_callbacks
    assert 'exec-run-2' in notifications._execution_callbacks
    assert 'exec-run-3' in notifications._execution_callbacks


def test_execution_callback_meta_blocks_cross_project_id_reuse(monkeypatch):
    monkeypatch.setattr(notifications, '_execution_callbacks', {})
    notifications.register_execution_callback('reused-id', 'https://hooks.example.com/old', project_id='proj-a')
    other_exec = TestExecutionInfo(
        id='reused-id', project_id='proj-b', test_plan_id='tp1',
        status=TestExecutionStatus.COMPLETED, jmx_path='/a.jmx', report_dir='/r', log_path='/l',
    )
    url, _ = notifications._execution_callback_meta(other_exec)
    assert url is None


def test_redact_callback_url_in_ticket_arguments_keeps_request_hash():
    from app.services.confirmations import _redact_arguments_for_storage
    raw_args = {
        'jmx_path': '/plans/p.jmx',
        'callback_url': 'https://hooks.example.com:8443/hook/secret-path?token=TOP_SECRET#frag',
        'callback_tag': 'pr-9',
    }
    redacted = _redact_arguments_for_storage(raw_args)
    assert redacted['callback_url'] == 'https://hooks.example.com:8443'
    assert 'TOP_SECRET' not in json.dumps(redacted)
    assert 'secret-path' not in json.dumps(redacted)
    # Original unredacted arguments still produce a distinct hash per token
    assert compute_request_hash('execute_test', raw_args) != compute_request_hash('execute_test', redacted)
