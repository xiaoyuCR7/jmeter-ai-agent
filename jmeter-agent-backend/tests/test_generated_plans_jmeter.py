"""Generated plans against real JMeter and a local server: what they send, not what their XML says.

Starts JMeter, so it only runs on request:
    RUN_JMETER_TESTS=1 pytest tests/test_generated_plans_jmeter.py
Every bug here passed XML-level tests: a plan JMeter refused, assertions that checked nothing.
"""
import csv
import json
import os
import subprocess
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.models.schemas import APIEndpoint, ExtractionRule, ResponseCheck, TestConfig as LoadConfig, VariableBinding
from app.services.jmeter import jmx_lint
from app.services.jmeter.jmx_generator import JMXGenerator

pytestmark = pytest.mark.skipif(not os.environ.get('RUN_JMETER_TESTS'), reason='set RUN_JMETER_TESTS=1 to start JMeter')

JMETER = Path(__file__).resolve().parents[2] / 'bin' / ('jmeter.bat' if os.name == 'nt' else 'jmeter')


@pytest.fixture
def service():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode()
            path, auth = self.path.split('?')[0], self.headers.get('Authorization')
            seen.append((self.command, path, auth, raw))
            if path == '/login':
                return self._reply(200, {'code': 0, 'token': 'tok'})
            if path == '/public':
                return self._reply(401 if auth else 200, {'code': 0})
            if path == '/broken':
                return self._reply(200, {'code': 500})
            if auth != 'Bearer tok':
                return self._reply(401, {'code': 401})
            if self.command == 'POST':
                return self._reply(201, {'code': 0, 'id': 101})
            return self._reply(200 if path in ('/orders', '/orders/101') else 404, {'code': 0})

        do_GET = do_POST = _handle

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_address[1]}', seen
    server.shutdown()


def run_plan(plan, folder):
    path, results = folder / 'plan.jmx', folder / 'out.jtl'
    path.write_text(plan, encoding='utf-8')
    subprocess.run([str(JMETER), '-n', '-t', str(path), '-l', str(results), '-j', str(folder / 'jmeter.log')],
                   stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    assert results.exists(), (folder / 'jmeter.log').read_text(encoding='utf-8', errors='replace')[-800:]
    with results.open(encoding='utf-8') as stream:
        return list(csv.DictReader(stream))


BEARER = VariableBinding(variable_name='token', target_location='header', target_key='Authorization',
                         template='Bearer ${token}')
FLOW = [
    APIEndpoint(name='Login', method='POST', path='/login', body={'u': 'a'}, phase='once_per_user',
                extractions=[ExtractionRule(ref_name='token', extract_type='json_path', expression='$.token')]),
    APIEndpoint(name='Public', method='GET', path='/public'),
    APIEndpoint(name='Create', method='POST', path='/orders', body=[{'sku': 'A'}], expected_status=201, bindings=[BEARER],
                depends_on=['Login'], response_checks=[ResponseCheck(json_path='$.code', expected='0')],
                extractions=[ExtractionRule(ref_name='order_id', extract_type='json_path', expression='$.id')]),
    APIEndpoint(name='Read', method='GET', path='/orders/{id}', depends_on=['Create'], bindings=[
        BEARER, VariableBinding(variable_name='order_id', target_location='path', target_key='id', template='${order_id}')]),
    APIEndpoint(name='Rare', method='GET', path='/orders', weight=25, depends_on=['Login'], bindings=[BEARER]),
]


def test_a_full_flow_runs_clean(service, tmp_path):
    url, seen = service
    plan = JMXGenerator().generate_basic_jmx(FLOW, LoadConfig(
        test_type='baseline', concurrent_users=2, ramp_up_seconds=1, duration_seconds=4, think_time_ms=20), url)
    assert jmx_lint.lint(plan) == []
    rows = run_plan(plan, tmp_path)
    assert [row for row in rows if row['success'] != 'true'] == []
    counts = Counter(row['label'] for row in rows)
    assert counts['Login'] == 2  # Once per user, however long the run.
    assert 0 < counts['Rare'] < counts['Read'] * 0.5
    assert not any(auth for method, path, auth, _ in seen if path in ('/login', '/public'))


@pytest.mark.parametrize('endpoint,failure', [
    (APIEndpoint(name='x', method='GET', path='/login', expected_status=201), 'Expected status 201'),
    (APIEndpoint(name='x', method='GET', path='/broken', response_checks=[ResponseCheck(json_path='$.code', expected='0')]), 'code'),
])
def test_assertions_really_fail_requests(service, tmp_path, endpoint, failure):
    url, _ = service
    plan = JMXGenerator().generate_basic_jmx([endpoint], LoadConfig(
        test_type='custom', concurrent_users=1, ramp_up_seconds=0, duration_seconds=0, iterations=1), url)
    row = run_plan(plan, tmp_path)[0]
    assert row['success'] == 'false' and failure in row['failureMessage']


def test_an_expected_error_status_passes(service, tmp_path):
    url, _ = service
    plan = JMXGenerator().generate_basic_jmx([APIEndpoint(name='x', method='GET', path='/private', expected_status=401)],
                                             LoadConfig(test_type='custom', concurrent_users=1, ramp_up_seconds=0,
                                                        duration_seconds=0, iterations=1), url)
    assert run_plan(plan, tmp_path)[0]['success'] == 'true'


def test_steps_add_threads_over_time(service, tmp_path):
    url, _ = service
    plan = JMXGenerator().generate_basic_jmx([APIEndpoint(name='x', method='GET', path='/public')], LoadConfig(
        test_type='ramp_up', concurrent_users=4, step_users=2, step_duration=3, think_time_ms=50), url)
    rows = run_plan(plan, tmp_path)
    first = min(int(row['timeStamp']) for row in rows)
    early = max(int(row['allThreads']) for row in rows if int(row['timeStamp']) - first < 2000)
    assert early == 2 and max(int(row['allThreads']) for row in rows) == 4


def test_a_failed_login_stops_that_user_instead_of_failing_everything_after_it(service, tmp_path):
    url, seen = service
    endpoints = [APIEndpoint(name='Login', method='GET', path='/private', phase='once_per_user'),
                 APIEndpoint(name='Next', method='GET', path='/public')]
    plan = JMXGenerator().generate_basic_jmx(endpoints, LoadConfig(
        test_type='baseline', concurrent_users=2, ramp_up_seconds=0, duration_seconds=2), url)
    assert Counter(row['label'] for row in run_plan(plan, tmp_path)) == {'Login': 2}
    assert {path for _, path, _, _ in seen} == {'/private'}


def test_setup_runs_once_before_the_load(service, tmp_path):
    url, seen = service
    endpoints = [APIEndpoint(name='Seed', method='POST', path='/login', phase='setup'),
                 APIEndpoint(name='Public', method='GET', path='/public')]
    plan = JMXGenerator().generate_basic_jmx(endpoints, LoadConfig(
        test_type='baseline', concurrent_users=2, ramp_up_seconds=0, duration_seconds=2, think_time_ms=50), url)
    rows = run_plan(plan, tmp_path)
    assert Counter(row['label'] for row in rows)['Seed'] == 1 and seen[0][1] == '/login'


def test_load_check_tells_jmeter_refusal_from_a_good_plan(service, monkeypatch):
    from app.services.jmeter import executor
    url, seen = service
    monkeypatch.setattr(executor, 'get_executor', lambda: type('E', (), {'jmeter_path': str(JMETER)})())
    import importlib
    check = importlib.reload(jmx_lint).load_check  # conftest replaces it for every other test
    plan = JMXGenerator().generate_basic_jmx([APIEndpoint(name='x', method='GET', path='/public')],
                                             LoadConfig(test_type='baseline', concurrent_users=5, duration_seconds=60), url)
    assert check(plan) == {'checked': True, 'ok': True, 'error': None}
    assert seen == []  # Nothing reached the target.
    refused = check(plan.replace('</CookieManager>', '</CookieManager><hashTree/>', 1).replace('<CacheManager', '<NoSuchElement', 1)
                    .replace('</CacheManager>', '</NoSuchElement>', 1))
    assert refused['checked'] and refused['ok'] is False


def test_mcp_jmx_template_runs_clean_and_catches_jsonrpc_errors(tmp_path):
    from app.services.jmeter import script_risk
    from app.services.jmeter.mcp_template import generate_mcp_jmx

    state = {
        "init_count": 0,
        "seen_sessions": [],
        "seen_hosts": [],
        "seen_accepts": [],
        "seen_versions": [],
        "seen_ids": [],
        "deleted_sessions": [],
        "fail_notif": False,
        "tool_hits": Counter(),
    }

    class MCPHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _reply(self, status, body, session_id=None):
            data = json.dumps(body).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            if session_id:
                self.send_header('Mcp-Session-Id', session_id)
            self.end_headers()
            self.wfile.write(data)

        def do_DELETE(self):
            sid = self.headers.get('Mcp-Session-Id')
            if sid:
                state["deleted_sessions"].append(sid)
            state["seen_versions"].append(('delete', self.headers.get('MCP-Protocol-Version')))
            # Return 405 to verify JMeter tolerates servers that decline DELETE without failing the run
            self.send_response(405)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode('utf-8')
            req = json.loads(raw)
            method, req_id = req.get('method'), req.get('id')
            state["seen_hosts"].append(self.headers.get('Host'))
            state["seen_accepts"].append(self.headers.get('Accept') or '')
            if req_id is not None:
                state["seen_ids"].append(req_id)
            sid = self.headers.get('Mcp-Session-Id')
            if method == 'initialize':
                state["init_count"] += 1
                return self._reply(200, {
                    'jsonrpc': '2.0', 'id': req_id,
                    'result': {'protocolVersion': '2025-06-18', 'serverInfo': {'name': 'mock', 'version': '1.0'}},
                }, session_id=f'jmeter-sess-{state["init_count"]}')
            if method == 'notifications/initialized':
                state["seen_sessions"].append(('notif', sid))
                state["seen_versions"].append(('notif', self.headers.get('MCP-Protocol-Version')))
                if state["fail_notif"]:
                    return self._reply(503, {'error': 'unavailable'})
                self.send_response(202)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if method == 'tools/call':
                name = (req.get('params') or {}).get('name')
                state["seen_sessions"].append((name, sid))
                state["seen_versions"].append((name, self.headers.get('MCP-Protocol-Version')))
                state["tool_hits"][name] += 1
                if name in ('echo', 'echo_two'):
                    # Nested "error" and "isError":true text inside valid result must NOT false-fail
                    return self._reply(200, {
                        'jsonrpc': '2.0', 'id': req_id,
                        'result': {
                            'content': [{'type': 'text', 'text': '{"error": "nested", "isError": true}'}],
                            'isError': False,
                        },
                    })
                if name == 'wrong_id':
                    return self._reply(200, {
                        'jsonrpc': '2.0', 'id': 'wrong-response-id',
                        'result': {'content': [{'type': 'text', 'text': 'mismatched'}], 'isError': False},
                    })
                if name == 'empty_obj':
                    return self._reply(200, {})
                if name == 'fail_rpc':
                    return self._reply(200, {
                        'jsonrpc': '2.0', 'id': req_id,
                        'error': {'code': -32000, 'message': 'rpc_boom'},
                    })
                if name == 'fail_tool':
                    return self._reply(200, {
                        'jsonrpc': '2.0', 'id': req_id,
                        'result': {'content': [{'type': 'text', 'text': 'tool_boom'}], 'isError': True},
                    })
            return self._reply(400, {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32601, 'message': 'unknown'}})

    server = ThreadingHTTPServer(('127.0.0.1', 0), MCPHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # 1. Reuse session + DNSCacheManager pinning + weighted tools + unique IDs + response ID & JSONPath assertions
        pinned_url = f'http://mcp-pinned.invalid:{port}/mcp'
        plan = generate_mcp_jmx(
            pinned_url,
            [
                {'name': 'echo', 'arguments': {'text': 'hi'}, 'weight': 2},
                {'name': 'echo_two', 'arguments': {}, 'weight': 1},
                {'name': 'wrong_id', 'arguments': {}, 'weight': 1},
                {'name': 'empty_obj', 'arguments': {}, 'weight': 1},
                {'name': 'fail_rpc', 'arguments': {}, 'weight': 1},
                {'name': 'fail_tool', 'arguments': {}, 'weight': 1},
            ],
            concurrency=1,
            duration_seconds=0,
            ramp_up_seconds=0,
            iterations=1,
            session_mode='reuse_session',
            pinned_ips=('127.0.0.1',),
        )
        assert jmx_lint.lint(plan) == []
        assert script_risk.scan(plan.encode('utf-8')) == []
        reuse_dir = tmp_path / 'reuse'
        reuse_dir.mkdir()
        rows = run_plan(plan, reuse_dir)
        by_label = {row['label']: row for row in rows}
        assert by_label['mcp-lifecycle:initialize']['success'] == 'true'
        assert by_label['mcp:echo']['success'] == 'true'
        assert by_label['mcp:echo_two']['success'] == 'true'
        assert by_label['mcp:wrong_id']['success'] == 'false'
        assert by_label['mcp:empty_obj']['success'] == 'false'
        assert by_label['mcp:fail_rpc']['success'] == 'false'
        assert by_label['mcp:fail_tool']['success'] == 'false'
        assert state["tool_hits"]['echo'] == 2
        assert state["tool_hits"]['echo_two'] == 1
        assert state["tool_hits"]['fail_rpc'] == 1
        assert all(sid == 'jmeter-sess-1' for _, sid in state["seen_sessions"])
        assert any(h == f'mcp-pinned.invalid:{port}' for h in state["seen_hosts"])
        # Streamable-HTTP Accept header must advertise both application/json and text/event-stream
        assert all('application/json' in a and 'text/event-stream' in a for a in state["seen_accepts"])
        # Every JSON-RPC request in the session must have a unique ID across initialize & all tool samplers
        assert len(state["seen_ids"]) == len(set(state["seen_ids"]))
        # Negotiated protocolVersion (2025-06-18) must be sent on follow-up requests
        assert all(ver == '2025-06-18' for _, ver in state["seen_versions"])

        # 2. Failed handshake (notifications/initialized 503) must skip tools/call
        state["fail_notif"] = True
        state["tool_hits"].clear()
        bad_dir = tmp_path / 'bad_handshake'
        bad_dir.mkdir()
        run_plan(plan, bad_dir)
        assert sum(state["tool_hits"].values()) == 0
        state["fail_notif"] = False

        # 3. new_session_per_request creates a separate session per tool call and sends DELETE cleanup even on failure
        state["seen_sessions"].clear()
        state["deleted_sessions"].clear()
        per_req_plan = generate_mcp_jmx(
            f'http://127.0.0.1:{port}/mcp',
            [
                {'name': 'echo', 'arguments': {'text': 'a'}},
                {'name': 'fail_tool', 'arguments': {}},
            ],
            concurrency=1,
            duration_seconds=0,
            ramp_up_seconds=0,
            iterations=1,
            session_mode='new_session_per_request',
        )
        assert jmx_lint.lint(per_req_plan) == []
        assert script_risk.scan(per_req_plan.encode('utf-8')) == []
        per_req_dir = tmp_path / 'per_req'
        per_req_dir.mkdir()
        per_req_rows = run_plan(per_req_plan, per_req_dir)
        tool_sids = [sid for name, sid in state["seen_sessions"] if name in ('echo', 'fail_tool')]
        assert len(tool_sids) == 2 and len(set(tool_sids)) == 2
        assert set(tool_sids).issubset(set(state["deleted_sessions"]))
        # Best-effort cleanup tolerates 405 without failing and carries negotiated MCP-Protocol-Version
        cleanup_rows = [r for r in per_req_rows if r['label'] == 'mcp-lifecycle:session_cleanup']
        assert len(cleanup_rows) == 2 and all(r['success'] == 'true' for r in cleanup_rows)
        assert any(kind == 'delete' and ver == '2025-06-18' for kind, ver in state["seen_versions"])
    finally:
        server.shutdown()
