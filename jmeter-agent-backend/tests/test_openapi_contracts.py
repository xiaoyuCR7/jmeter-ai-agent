"""OpenAPI import contracts using only temporary SQLite/files and fake execution."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import pytest
import pytest_asyncio

from app.services.openapi_importer import OpenAPIImporter


def spec():
    return {'openapi': '3.0.3', 'info': {'title': 'Fixture', 'version': '1'},
        'servers': [{'url': 'https://api.invalid/v1'}],
        'security': [{'token': []}],
        'components': {'securitySchemes': {'token': {'type': 'http', 'scheme': 'bearer'}},
            'parameters': {'Id': {'in': 'path', 'name': 'id', 'required': True, 'schema': {'type': 'string', 'example': 'a b'}}},
            'requestBodies': {'Payload': {'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Payload'}}}}},
            'schemas': {'Payload': {'type': 'object', 'properties': {'name': {'type': 'string', 'example': 'Alice'}}}}},
        'paths': {'/users/{id}': {'parameters': [{'$ref': '#/components/parameters/Id'}],
            'post': {'requestBody': {'$ref': '#/components/requestBodies/Payload'},
                'parameters': [{'in': 'query', 'name': 'page', 'schema': {'type': 'integer', 'default': 2}}],
                'responses': {'201': {'description': 'Created'}}}}}}


def _mock_spec_network(monkeypatch, handle, *, resolved_ip='93.184.216.34'):
    import httpx
    import socket
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', (resolved_ip, port))
        ],
    )
    original = httpx.AsyncClient

    def _client(**kwargs):
        kwargs.pop('transport', None)
        return original(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', _client)


@pytest.mark.asyncio
@pytest.mark.parametrize('location', ['http://169.254.169.254/latest', 'https://other.invalid/spec',
                                    'http://docs.invalid/spec', 'https://user:password@docs.invalid/spec'])
async def test_url_import_does_not_follow_redirect_to_new_authority(monkeypatch, location):
    import httpx
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={'location': location})
    _mock_spec_network(monkeypatch, handle)
    result = await OpenAPIImporter().import_from_url('https://docs.invalid/start')
    assert not result.success
    assert len(calls) == 1
    assert 'password' not in result.error


@pytest.mark.asyncio
async def test_url_import_same_origin_redirect_uses_final_base_url(monkeypatch):
    import httpx
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.path == '/start':
            return httpx.Response(302, headers={'location': '/v2/spec.json'})
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(spec()).encode()))
    _mock_spec_network(monkeypatch, handle)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='imported')
    assert await importer.import_from_url('https://docs.invalid/start') == 'imported'
    assert importer.import_from_dict.call_args.args[1] == 'https://docs.invalid/v2/spec.json'
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_url_import_caps_stream_before_parsing_and_closes(monkeypatch):
    import httpx
    import app.services.openapi_importer as module
    class Body(httpx.AsyncByteStream):
        consumed = 0
        closed = False
        async def __aiter__(self):
            for _ in range(20):
                self.consumed += 1
                yield b'x' * 65536
        async def aclose(self):
            self.closed = True
    body = Body()
    _mock_spec_network(monkeypatch, lambda request: httpx.Response(200, stream=body))
    monkeypatch.setattr(module, 'MAX_SPEC_BYTES', 65536, raising=False)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock()
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert not result.success and 'size' in result.error.lower()
    assert body.consumed <= 2 and body.closed
    importer.import_from_dict.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_import_total_deadline_cancels_stalled_stream(monkeypatch):
    import asyncio
    import httpx
    import app.services.openapi_importer as module
    class StalledBody(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b'never'
        async def aclose(self):
            self.closed = True
    body = StalledBody()
    _mock_spec_network(monkeypatch, lambda request: httpx.Response(200, stream=body))
    monkeypatch.setattr(module, 'SPEC_FETCH_TIMEOUT_SECONDS', .01)
    result = await asyncio.wait_for(OpenAPIImporter().import_from_url('https://docs.invalid/spec?token=secret'), .5)
    assert not result.success and 'TimeoutError' in result.error
    assert body.closed and 'secret' not in result.error


def spec_transport(monkeypatch, payload, encoding='', headers=None):
    """Keep raw wire bytes lazy, as in a real streaming HTTP response."""
    import httpx
    requests = []
    class Body(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            for offset in range(0, len(payload), 7):
                yield payload[offset:offset + 7]
        async def aclose(self):
            self.closed = True
    body = Body()
    def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=body, headers={'content-encoding': encoding, **(headers or {})})
    _mock_spec_network(monkeypatch, handle)
    return body, requests


@pytest.mark.asyncio
@pytest.mark.parametrize('url', [
    'http://169.254.169.254/latest/meta-data/',
    'http://169.254.170.2/v2/credentials',
    'http://[fd00:ec2::254]/latest/meta-data/',
    'http://[::ffff:169.254.169.254]/latest/meta-data/',
])
async def test_url_import_blocks_cloud_metadata_ip_literals(monkeypatch, url):
    import httpx
    def forbidden_client(**kwargs):
        raise AssertionError('httpx.AsyncClient must not be created for blocked metadata IPs')
    monkeypatch.setattr(httpx, 'AsyncClient', forbidden_client)
    result = await OpenAPIImporter().import_from_url(url)
    assert not result.success
    assert 'cloud metadata' in result.error.lower()


@pytest.mark.asyncio
async def test_url_import_blocks_hostname_resolving_to_cloud_metadata(monkeypatch):
    import httpx
    import socket
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('169.254.169.254', port))
        ],
    )
    def forbidden_client(**kwargs):
        raise AssertionError('httpx.AsyncClient must not be created when DNS resolves to metadata IP')
    monkeypatch.setattr(httpx, 'AsyncClient', forbidden_client)
    result = await OpenAPIImporter().import_from_url('https://metadata.invalid/openapi.json')
    assert not result.success
    assert 'cloud metadata' in result.error.lower()


@pytest.mark.asyncio
async def test_url_import_pins_resolved_dns_and_disables_ambient_env_proxy(monkeypatch):
    import httpx
    import socket
    import app.services.openapi_importer as module

    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port)),
        ],
    )
    captured = {}
    real_build = module._build_pinned_transport

    def spy_build(expected_host, pinned_ips, **kwargs):
        captured['expected_host'] = expected_host
        captured['pinned_ips'] = pinned_ips
        captured['build_kwargs'] = kwargs
        return real_build(expected_host, pinned_ips, **kwargs)

    monkeypatch.setattr(module, '_build_pinned_transport', spy_build)
    original = httpx.AsyncClient

    def spy_client(**kwargs):
        captured['trust_env'] = kwargs.get('trust_env')
        captured['has_transport'] = kwargs.get('transport') is not None
        kwargs['transport'] = httpx.MockTransport(
            lambda req: httpx.Response(200, stream=httpx.ByteStream(json.dumps(spec()).encode()))
        )
        return original(**kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', spy_client)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='imported')
    assert await importer.import_from_url('https://docs.invalid/spec') == 'imported'
    assert captured['expected_host'] == 'docs.invalid'
    assert captured['pinned_ips'] == ('93.184.216.34',)
    assert captured['trust_env'] is False
    assert captured['has_transport'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_length', ['not-a-number', '100, 100', ''])
async def test_url_import_handles_malformed_content_length_via_stream_cap(monkeypatch, bad_length):
    raw = json.dumps(spec()).encode()
    spec_transport(monkeypatch, raw, '', headers={'content-length': bad_length})
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='imported')
    assert await importer.import_from_url('https://docs.invalid/spec') == 'imported'
    assert importer.import_from_dict.call_args.args[0] == spec()


@pytest.mark.asyncio
async def test_url_import_rejects_unknown_charset_cleanly(monkeypatch):
    import httpx
    raw = json.dumps(spec()).encode()
    spec_transport(monkeypatch, raw, '')
    monkeypatch.setattr(httpx.Response, 'encoding', property(lambda self: 'nonexistent-encoding-xyz'))
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock()
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert not result.success
    assert 'character encoding' in result.error.lower()
    assert 'LookupError' not in result.error
    importer.import_from_dict.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_import_rejects_undecodable_bytes_cleanly(monkeypatch):
    spec_transport(
        monkeypatch,
        b'\xff\xfeinvalid-utf8',
        '',
        headers={'content-type': 'application/json; charset=utf-8'},
    )
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock()
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert not result.success
    assert 'could not be decoded' in result.error.lower()
    importer.import_from_dict.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['identity', 'gzip', 'deflate', 'raw-deflate', 'gzip-members'])
async def test_spec_bounded_decoding_preserves_negotiated_encodings(monkeypatch, kind):
    import gzip
    import zlib
    raw = json.dumps(spec()).encode()
    encoding = kind
    if kind == 'identity':
        payload = raw
    elif kind == 'gzip':
        payload = gzip.compress(raw)
    elif kind == 'deflate':
        payload = zlib.compress(raw)
    elif kind == 'raw-deflate':
        encoding, payload = 'deflate', zlib.compress(raw, wbits=-zlib.MAX_WBITS)
    else:
        encoding, payload = 'gzip', gzip.compress(raw[:50]) + gzip.compress(raw[50:])
    body, requests = spec_transport(monkeypatch, payload, encoding)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='imported')
    assert await importer.import_from_url('https://docs.invalid/spec') == 'imported'
    assert importer.import_from_dict.call_args.args[0] == spec()
    assert body.closed
    assert set(requests[0].headers['accept-encoding'].replace(' ', '').split(',')) <= {'gzip', 'deflate', 'identity'}


@pytest.mark.asyncio
async def test_compressed_spec_caps_each_decompression_allocation(monkeypatch):
    import gzip
    import zlib
    import app.services.openapi_importer as module
    payload = gzip.compress(b'a' * 1_000_000)
    body, _ = spec_transport(monkeypatch, payload, 'gzip')
    monkeypatch.setattr(module, 'MAX_SPEC_BYTES', 2048)
    original = zlib.decompressobj
    calls = []
    class BoundedSpy:
        def __init__(self, *args, **kwargs):
            self.inner = original(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def decompress(self, data, max_length=0):
            output = self.inner.decompress(data, max_length)
            calls.append((max_length, len(output)))
            return output
    monkeypatch.setattr(zlib, 'decompressobj', BoundedSpy)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock()
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert not result.success and 'size' in result.error.lower() and body.closed
    assert calls and all(0 < cap <= 2049 and size <= cap for cap, size in calls)
    importer.import_from_dict.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['truncated', 'checksum', 'unsupported', 'stacked', 'wire_limit'])
async def test_bad_compressed_spec_fails_before_import(monkeypatch, kind):
    import gzip
    import app.services.openapi_importer as module
    encoding = 'gzip'
    payload = gzip.compress(json.dumps(spec()).encode())
    if kind == 'truncated':
        payload = payload[:-8]
    elif kind == 'checksum':
        payload = payload[:-8] + b'\x00' * 8
    elif kind == 'unsupported':
        encoding, payload = 'unknown', json.dumps(spec()).encode()
    elif kind == 'stacked':
        encoding = 'gzip, gzip'
        payload = gzip.compress(payload)
    else:
        # Decoded JSON fits, but compressed padding exceeds the wire limit.
        monkeypatch.setattr(module, 'MAX_SPEC_BYTES', 2048)
        payload += b'\x00' * 4096
    body, _ = spec_transport(monkeypatch, payload, encoding)
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='unexpected import')
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert result != 'unexpected import' and not result.success and body.closed
    importer.import_from_dict.assert_not_awaited()


@pytest.mark.asyncio
async def test_compressed_spec_accepts_exact_decoded_limit(monkeypatch):
    import gzip
    import app.services.openapi_importer as module
    raw = json.dumps(spec()).encode()
    monkeypatch.setattr(module, 'MAX_SPEC_BYTES', len(raw))
    spec_transport(monkeypatch, gzip.compress(raw), 'gzip')
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='imported')
    assert await importer.import_from_url('https://docs.invalid/spec') == 'imported'


@pytest.mark.asyncio
async def test_many_empty_gzip_members_are_bounded_before_import(monkeypatch):
    import gzip
    import app.services.openapi_importer as module
    monkeypatch.setattr(module, 'MAX_SPEC_GZIP_MEMBERS', 2, raising=False)
    payload = gzip.compress(b'') * 2 + gzip.compress(json.dumps(spec()).encode())
    spec_transport(monkeypatch, payload, 'gzip')
    importer = OpenAPIImporter()
    importer.import_from_dict = AsyncMock(return_value='unexpected import')
    result = await importer.import_from_url('https://docs.invalid/spec')
    assert result != 'unexpected import' and not result.success and 'member' in result.error.lower()
    importer.import_from_dict.assert_not_awaited()


@pytest_asyncio.fixture
async def imported(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.models import db
    from app.core.config import settings
    from app.services.storage import store
    import app.services.execution_lifecycle as lifecycle
    import subprocess
    def forbidden(*args, **kwargs):
        raise AssertionError('Real subprocesses are forbidden in import contract tests')
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    monkeypatch.setattr(lifecycle, 'get_executor', forbidden)
    engine = create_async_engine('sqlite+aiosqlite:///' + str(tmp_path / 'state.db'))
    monkeypatch.setattr(db, '_engine', engine)
    monkeypatch.setattr(db, '_async_session_factory', async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, 'TEST_PLANS_DIR_DEFAULT', str(tmp_path / 'plans'))
    monkeypatch.setattr(settings, 'REPORTS_DIR_DEFAULT', str(tmp_path / 'reports'))
    monkeypatch.setattr('app.core.config.load_paths_config', lambda: {})
    for key in ('_projects', '_test_plans', '_executions'):
        monkeypatch.setattr(store, key, {})
    await db.init_db()
    execute = AsyncMock(return_value=SimpleNamespace(id='fake-run', status=SimpleNamespace(value='completed'), error_message=None))
    monkeypatch.setattr(lifecycle.execution_lifecycle, 'execute', execute)
    from app.core import text
    lang = text.set_lang('en')
    try:
        yield SimpleNamespace(execute=execute, store=store)
    finally:
        text.reset_lang(lang)
        await engine.dispose()


def test_standard_http_bearer_and_local_refs_are_parsed():
    parsed = OpenAPIImporter()._parse_spec(spec(), '')
    assert parsed.auth_type == 'bearer'
    assert parsed.endpoints[0].parameters[0]['name'] == 'id'
    assert parsed.endpoints[0].security == [{'token': []}]


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('info', []), ('paths', []), ('components', None), ('servers', [False]),
    ('servers', [{'url': 'http://fixture.invalid', 'variables': None}]),
    ('components', {'securitySchemes': {'bad': {'type': None}}}),
    ('paths', {'/': {'get': {'parameters': [None]}}})])
async def test_invalid_spec_sections_fail_before_any_project_creation(field, value):
    document = spec()
    document[field] = value
    result = await OpenAPIImporter().import_from_dict(document)
    assert not result.success and result.error


@pytest.mark.parametrize('kind', ['cycle', 'deep', 'large', 'expanded_refs'])
def test_spec_structure_and_reference_expansion_have_finite_budgets(monkeypatch, kind):
    import app.services.openapi_importer as module
    document = spec()
    if kind == 'cycle':
        document['info']['self'] = document['info']
    elif kind == 'deep':
        cursor = document['info']
        for i in range(70):
            cursor['child'] = {}
            cursor = cursor['child']
    elif kind == 'large':
        monkeypatch.setattr(module, 'MAX_SPEC_BYTES', 512)
        document['info']['description'] = 'x' * 513
    else:
        monkeypatch.setattr(module, 'MAX_SPEC_NODES', 1000, raising=False)
        schema = {'type': 'string'}
        document['components']['schemas']['level0'] = schema
        for level in range(1, 9):
            document['components']['schemas'][f'level{level}'] = {
                'left': {'$ref': f'#/components/schemas/level{level-1}'},
                'right': {'$ref': f'#/components/schemas/level{level-1}'}}
        document['paths']['/users/{id}']['post']['requestBody'] = {'$ref': '#/components/schemas/level8'}
    with pytest.raises(ValueError, match='budget|limit|cyclic'):
        OpenAPIImporter()._parse_spec(document, '')


def test_swagger_host_basepath_and_scheme_are_preserved():
    parsed = OpenAPIImporter()._parse_spec({'swagger': '2.0', 'host': '[::1]:8080',
        'basePath': '/v2', 'schemes': ['http'], 'paths': {'/users': {'get': {}}}}, 'https://docs.invalid/spec.json')
    assert parsed.base_url == 'http://[::1]:8080/v2'
    assert len(parsed.endpoints) == 1


@pytest.mark.asyncio
async def test_import_preserves_request_and_registers_plan_and_project(imported):
    from app.services.db_store import db_store
    result = await OpenAPIImporter().import_from_dict(spec())
    assert result.success, result.error
    assert await db_store.get_project(result.project_id)
    assert len(imported.store.test_plans) == 1
    root = ET.parse(result.jmx_paths[0]).getroot()
    sampler = root.find('.//HTTPSamplerProxy')
    assert sampler.find("stringProp[@name='HTTPSampler.path']").text == '/v1/users/a%20b?page=2'
    assert root.find(".//stringProp[@name='ThreadGroup.num_threads']").text == '1'
    assert root.find(".//intProp[@name='LoopController.loops']").text == '1'
    assert root.find(".//boolProp[@name='ThreadGroup.scheduler']").text == 'false'
    plan = next(iter(imported.store.test_plans.values()))
    assert (plan.test_config.concurrent_users, plan.test_config.iterations, plan.test_config.duration_seconds) == (1, 1, 0)
    assert sampler.find(".//stringProp[@name='Argument.value']").text == '{"name": "Alice"}'
    assert root.find(".//collectionProp[@name='Asserion.test_strings']/stringProp").text == '201'
    assert 'Bearer ${auth_token}' in ET.tostring(root, encoding='unicode')
    assert any('auth_token' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_generation_failure_is_not_success(imported, monkeypatch):
    from app.services.jmeter.jmx_generator import JMXGenerator
    def fail(*args, **kwargs):
        raise ValueError('fixture generation failure')
    monkeypatch.setattr(JMXGenerator, 'generate_basic_jmx', fail)
    result = await OpenAPIImporter().import_from_dict(spec())
    assert not result.success
    assert 'fixture generation failure' in result.error
    assert not result.jmx_paths


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_point', ['save', 'register'])
async def test_incomplete_baseline_import_rolls_back_new_project_and_file(imported, monkeypatch,
                                                                          failure_point):
    from pathlib import Path
    from app.core.config import settings
    from app.services.db_store import db_store
    from app.services.jmeter.jmx_generator import JMXGenerator
    import app.services.execution_lifecycle as lifecycle

    if failure_point == 'save':
        monkeypatch.setattr(JMXGenerator, 'save_jmx', lambda *args, **kwargs:
                            (_ for _ in ()).throw(OSError('fixture save failure')))
    else:
        monkeypatch.setattr(lifecycle.execution_lifecycle, 'register_path',
                            AsyncMock(side_effect=RuntimeError('fixture registration failure')))

    result = await OpenAPIImporter().import_from_dict(spec())

    assert not result.success
    assert await db_store.get_project(result.project_id) is None
    assert imported.store.get_project(result.project_id) is None
    assert not list((Path(settings.TEST_PLANS_DIR) / result.project_id).glob('*.jmx'))


@pytest.mark.asyncio
async def test_a_generated_plan_that_fails_its_checks_creates_nothing(imported, monkeypatch):
    from app.services.db_store import db_store
    from app.services.jmeter import jmx_lint
    refusal = [{'severity': 'error', 'code': 'jmeter_load', 'message': 'JMeter 无法加载：fixture'}]
    monkeypatch.setattr(jmx_lint, 'check', lambda content, expected=(): (refusal, refusal))
    result = await OpenAPIImporter().import_from_dict(spec())
    assert not result.success and 'fixture' in result.error
    assert await db_store.get_project(result.project_id) is None
    assert not imported.store.test_plans
    imported.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_or_cyclic_refs_are_actionable_failure(imported):
    document = spec()
    document['paths']['/users/{id}']['parameters'][0]['$ref'] = 'https://outside.invalid/params.json'
    result = await OpenAPIImporter().import_from_dict(document)
    assert not result.success and '$ref' in result.error
    imported.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_inline_api_project_rename_keeps_cache_version_in_sync(imported):
    from app.api import workflow_routes
    from app.services.db_store import db_store
    from app.services.execution_lifecycle import persist_project

    result = await workflow_routes.openapi_import({
        'spec': spec(), 'project_name': 'Renamed fixture',
    })
    project_id = result['project_id']
    persisted = await db_store.get_project(project_id)
    cached = imported.store.get_project(project_id)

    assert cached.name == persisted['name'] == 'Renamed fixture'
    assert cached.storage_version == persisted['storage_version']
    cached.description = 'next valid update'
    await persist_project(cached, create=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('value', [True, False, 'true', None])
async def test_the_import_api_no_longer_runs_tests(monkeypatch, value):
    from fastapi import HTTPException
    from app.api import workflow_routes
    fake = AsyncMock()
    monkeypatch.setattr(OpenAPIImporter, 'import_from_dict', fake)
    with pytest.raises(HTTPException) as error:
        await workflow_routes.openapi_import({'spec': spec(), 'execute': value})
    assert error.value.status_code == 422
    fake.assert_not_awaited()


@pytest.mark.asyncio
async def test_cyclic_ref_fails_and_a_missing_path_example_uses_a_placeholder(imported):
    document = spec()
    document['components']['parameters']['Id'] = {'$ref': '#/components/parameters/Id'}
    result = await OpenAPIImporter().import_from_dict(document)
    assert not result.success and 'Cyclic $ref' in result.error
    document = spec()
    del document['components']['parameters']['Id']['schema']['example']
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    assert result.jmx_paths and not imported.execute.await_count
    root = ET.parse(result.jmx_paths[0]).getroot()
    assert root.find('.//HTTPSamplerProxy').find("stringProp[@name='HTTPSampler.path']").text == '/v1/users/sample?page=2'
    assert any('parameter id' in warning and 'placeholder' in warning for warning in result.warnings)
    imported.execute.assert_not_awaited()


def test_swagger_without_host_preserves_basepath_from_source_origin():
    parsed = OpenAPIImporter()._parse_spec({'swagger': '2.0', 'basePath': '/v2',
        'paths': {'/health': {'get': {}}}}, 'https://docs.invalid/swagger.json')
    assert parsed.base_url == 'https://docs.invalid/v2'


@pytest.mark.asyncio
async def test_operation_server_override_is_not_silently_ignored(imported):
    document = spec()
    document['paths']['/users/{id}']['post']['servers'] = [{'url': 'https://other.invalid'}]
    result = await OpenAPIImporter().import_from_dict(document)
    assert not result.success and 'server' in result.error


def test_yaml_timestamps_and_similar_scalars_become_json_values():
    """PyYAML turns unquoted timestamps into datetime; that must not reject the spec."""
    import base64
    from datetime import date, datetime, timezone
    import yaml
    text = """
openapi: 3.0.3
info: {title: Clock, version: '1'}
paths:
  /ticks:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                createdAt:
                  type: string
                  format: date-time
                  example: 2026-02-06T10:30:00.000Z
      responses: {'201': {description: Created}}
"""
    loaded = yaml.safe_load(text)
    example = loaded['paths']['/ticks']['post']['requestBody']['content']['application/json']['schema']['properties']['createdAt']['example']
    assert isinstance(example, datetime) and example.tzinfo is not None
    loaded['info']['when'] = date(2026, 2, 6)
    loaded['info']['blob'] = b'\x00\x01'
    loaded['info']['tags'] = {datetime(2026, 2, 6, 10, 30, tzinfo=timezone.utc)}
    OpenAPIImporter()._parse_spec(loaded, '')
    assert loaded['paths']['/ticks']['post']['requestBody']['content']['application/json']['schema']['properties']['createdAt']['example'].startswith('2026-02-06T10:30:00')
    assert loaded['info']['when'] == '2026-02-06'
    assert loaded['info']['blob'] == base64.b64encode(b'\x00\x01').decode('ascii')
    assert loaded['info']['tags'] == ['2026-02-06T10:30:00+00:00']


def test_values_with_no_json_form_still_reject_the_spec():
    document = spec()
    document['info']['extra'] = object()
    with pytest.raises(ValueError, match='unsupported non-JSON'):
        OpenAPIImporter()._parse_spec(document, '')


@pytest.mark.asyncio
async def test_yaml_timestamp_example_is_imported(imported):
    import yaml
    text = """
openapi: 3.0.3
info: {title: Clock, version: '1'}
servers: [{url: 'https://clock.example'}]
paths:
  /ticks:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                createdAt:
                  type: string
                  format: date-time
                  example: 2026-02-06T10:30:00.000Z
      responses: {'201': {description: Created}}
"""
    result = await OpenAPIImporter().import_from_dict(yaml.safe_load(text))
    assert result.success, result.error
    body = ET.parse(result.jmx_paths[0]).getroot().find(".//stringProp[@name='Argument.value']").text
    assert '2026-02-06T10:30:00' in body
    imported.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_endpoint_without_an_example_does_not_abort_import(imported):
    document = spec()
    document['paths']['/health'] = {'get': {'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/login'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['password'],
            'properties': {'password': {'type': 'string', 'format': 'password'}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/pets'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'array', 'items': {'type': 'string'}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    paths = [node.text or '' for node in ET.parse(result.jmx_paths[0]).getroot().findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/health' in paths and any(path.startswith('/v1/users/') for path in paths)
    assert not any('login' in path or 'pets' in path for path in paths)
    assert any('Skipped' in warning and '/login' in warning and 'password' in warning and 'not invented' in warning
               for warning in result.warnings)
    assert any('Skipped' in warning and '/pets' in warning for warning in result.warnings)
    imported.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_bundled_reqres_yaml_imports_a_plan(imported):
    import yaml
    from pathlib import Path
    loaded = yaml.safe_load((Path(__file__).resolve().parents[2] / 'reqres-openapi.yaml').read_text(encoding='utf-8'))
    created = loaded['components']['schemas']['UserCreateResponse']['properties']['createdAt']['example']
    updated = loaded['components']['schemas']['UserUpdateResponse']['properties']['updatedAt']['example']
    assert type(created).__name__ == 'datetime' and type(updated).__name__ == 'datetime'
    result = await OpenAPIImporter().import_from_dict(loaded)
    assert result.success, result.error
    assert result.endpoints_found > 1 and result.jmx_paths
    assert isinstance(loaded['components']['schemas']['UserCreateResponse']['properties']['createdAt']['example'], str)
    assert any('placeholder' in warning and 'resource' in warning for warning in result.warnings)
    paths = [node.text or '' for node in ET.parse(result.jmx_paths[0]).getroot().findall(".//stringProp[@name='HTTPSampler.path']")]
    assert paths
    imported.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_placeholder_size_budget_blocks_huge_min_length_and_array_cardinality(imported):
    document = spec()
    document['paths']['/health'] = {'get': {'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/huge-string'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['bio'],
            'properties': {'bio': {'type': 'string', 'minLength': 10**9}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/huge-array'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['tags'],
            'properties': {'tags': {'type': 'array', 'minItems': 1000, 'items': {'type': 'integer'}}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/bounded'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['ratio', 'count', 'items', 'empty', 'note'],
            'properties': {
                'ratio': {'type': 'number', 'minimum': 0, 'maximum': 1,
                          'exclusiveMinimum': True, 'exclusiveMaximum': True},
                'count': {'type': 'integer', 'minimum': 1.5},
                'items': {'type': 'array', 'minItems': 2, 'items': {'type': 'integer'}},
                'empty': {'type': 'array', 'maxItems': 0, 'items': {'type': 'integer'}},
                'note': {'type': 'string', 'minLength': 10, 'maxLength': 12},
            }}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/impossible-int'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['n'],
            'properties': {'n': {'type': 'integer', 'minimum': 0, 'maximum': 1,
                                 'exclusiveMinimum': True, 'exclusiveMaximum': True}}}}}},
        'responses': {'200': {'description': 'ok'}}}}

    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/health' in paths and '/v1/bounded' in paths
    assert not any(p.endswith(('/huge-string', '/huge-array', '/impossible-int')) for p in paths)
    assert any('/huge-string' in w and 'budget' in w for w in result.warnings)
    assert any('/huge-array' in w and 'budget' in w for w in result.warnings)
    assert any('/impossible-int' in w for w in result.warnings)

    bounded_sampler = next(
        s for s in root.findall('.//HTTPSamplerProxy')
        if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/bounded'
    )
    body = json.loads(bounded_sampler.find(".//stringProp[@name='Argument.value']").text)
    assert 0 < body['ratio'] < 1
    assert body['count'] == 2
    assert body['items'] == [1, 1]
    assert body['empty'] == []
    assert 10 <= len(body['note']) <= 12


@pytest.mark.asyncio
async def test_all_of_preserves_root_properties_and_rejects_unexemplified_credentials(imported):
    document = spec()
    document['paths']['/auth-allof'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object',
            'required': ['password'],
            'properties': {'password': {'type': 'string', 'format': 'password'}},
            'allOf': [{'type': 'object', 'properties': {'id': {'type': 'integer'}}}],
        }}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/safe-allof'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object',
            'required': ['title'],
            'properties': {'title': {'type': 'string'}},
            'allOf': [{'type': 'object', 'properties': {'id': {'type': 'integer'}}}],
        }}}},
        'responses': {'200': {'description': 'ok'}}}}

    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/safe-allof' in paths
    assert '/v1/auth-allof' not in paths
    assert any('/auth-allof' in w and 'password' in w and 'not invented' in w for w in result.warnings)

    safe_sampler = next(
        s for s in root.findall('.//HTTPSamplerProxy')
        if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/safe-allof'
    )
    body = json.loads(safe_sampler.find(".//stringProp[@name='Argument.value']").text)
    assert body == {'title': 'sample', 'id': 1}


@pytest.mark.asyncio
async def test_skipped_endpoints_do_not_exhaust_import_budget_and_oversized_int_is_local(imported):
    document = spec()
    # 9 endpoints that each synthesize ~60 KiB of strings before failing on a required password
    for idx in range(9):
        props = {f'f{k}': {'type': 'string', 'minLength': 1024} for k in range(60)}
        props['password'] = {'type': 'string', 'format': 'password'}
        document['paths'][f'/skipped-{idx}'] = {'post': {
            'requestBody': {'required': True, 'content': {'application/json': {'schema': {
                'type': 'object', 'required': list(props.keys()), 'properties': props}}}},
            'responses': {'200': {'description': 'ok'}}}}
    # Oversized integer bound outside float range on both integer and number parameters
    document['paths']['/huge-int'] = {'get': {
        'parameters': [{'name': 'big', 'in': 'query', 'required': True,
                        'schema': {'type': 'integer', 'minimum': 10**400}}],
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/huge-num'] = {'get': {
        'parameters': [{'name': 'big', 'in': 'query', 'required': True,
                        'schema': {'type': 'number', 'minimum': 10**400}}],
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/ok-after-skipped'] = {'get': {
        'parameters': [{'name': 'q', 'in': 'query', 'required': True, 'schema': {'type': 'string'}}],
        'responses': {'200': {'description': 'ok'}}}}

    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert any(p == '/v1/ok-after-skipped?q=sample' for p in paths)
    assert any(p.startswith('/v1/huge-int?big=') for p in paths)
    assert not any(p.startswith('/v1/huge-num') for p in paths)
    assert any('/huge-num' in w for w in result.warnings)


@pytest.mark.asyncio
async def test_all_of_merges_nested_object_properties_and_rejects_conflicting_scalars(imported):
    document = spec()
    document['paths']['/nested-allof'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {'type': 'object', 'required': ['a'], 'properties': {'a': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {'type': 'object', 'required': ['b'], 'properties': {'b': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/conflict-allof'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['n'], 'properties': {'n': {'type': 'integer', 'minimum': 10}}},
                {'type': 'object', 'required': ['n'], 'properties': {'n': {'type': 'integer', 'maximum': 5}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}

    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/nested-allof' in paths
    assert '/v1/conflict-allof' not in paths
    nested_sampler = next(
        s for s in root.findall('.//HTTPSamplerProxy')
        if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/nested-allof'
    )
    body = json.loads(nested_sampler.find(".//stringProp[@name='Argument.value']").text)
    assert body == {'payload': {'a': 1, 'b': 1}}


@pytest.mark.asyncio
async def test_import_counts_written_operations_separately_from_parsed_ones(imported):
    document = spec()
    document['paths']['/health'] = {'get': {'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/login'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['password'],
            'properties': {'password': {'type': 'string', 'format': 'password'}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    assert result.endpoints_found == 3
    assert result.endpoints_built == 2
    assert result.endpoints_found - result.endpoints_built == 1
    dumped = result.model_dump()
    assert dumped['endpoints_built'] == 2
    assert any('Skipped' in warning and '/login' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_all_of_keeps_object_example_and_refuses_extra_properties(imported):
    document = spec()
    document['paths']['/kept-example'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {
                        'type': 'object', 'additionalProperties': False,
                        'required': ['password'],
                        'example': {'password': 'from-spec', 'id': 7},
                        'properties': {
                            'password': {'type': 'string', 'format': 'password'},
                            'id': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {'type': 'object', 'required': ['id'],
                                'properties': {'id': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/closed-allof'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {'type': 'object', 'additionalProperties': False, 'required': ['a'],
                                'properties': {'a': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {'type': 'object', 'required': ['b'],
                                'properties': {'b': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/kept-example' in paths
    assert '/v1/closed-allof' not in paths
    kept = next(s for s in root.findall('.//HTTPSamplerProxy')
                if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/kept-example')
    body = json.loads(kept.find(".//stringProp[@name='Argument.value']").text)
    assert body['payload'] == {'password': 'from-spec', 'id': 7}
    assert 'sample' not in json.dumps(body)


@pytest.mark.asyncio
async def test_password_format_on_a_composed_string_is_not_replaced_with_sample(imported):
    document = spec()
    document['paths']['/pin'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['pin'],
            'properties': {'pin': {'format': 'password', 'oneOf': [{'type': 'string'}]}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/known-pin'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['pin'],
            'properties': {'pin': {'format': 'password', 'oneOf': [
                {'type': 'string', 'example': 'from-spec'}]}}}}}},
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/known-pin' in paths
    assert not any(path.startswith('/v1/pin') for path in paths)
    known = next(s for s in root.findall('.//HTTPSamplerProxy')
                 if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/known-pin')
    body = json.loads(known.find(".//stringProp[@name='Argument.value']").text)
    assert body['pin'] == 'from-spec'
    assert any('/pin' in warning and 'not invented' in warning for warning in result.warnings)
    assert not any("placeholder 'sample'" in warning or 'placeholder "sample"' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_invalid_operation_fields_skip_one_endpoint_instead_of_the_spec(imported):
    document = spec()
    # Each of these synthesizes about 60 KiB and then fails request validation.
    # That work must not be charged to the import budget, or the healthy sibling is skipped too.
    for idx in range(9):
        properties = {f'field{n}': {'type': 'string', 'minLength': 1024} for n in range(60)}
        document['paths'][f'/broken-{idx}'] = {'post': {
            'summary': ['not-a-name'],
            'requestBody': {'required': True, 'content': {'application/json': {'schema': {
                'type': 'object', 'required': list(properties), 'properties': properties}}}},
            'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/health'] = {'get': {
        'parameters': [{'name': 'probe', 'in': 'query', 'required': True, 'schema': {'type': 'string'}}],
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/health?probe=sample' in paths
    assert not any('/broken-' in path for path in paths)
    assert any('Skipped' in warning and '/broken-0' in warning for warning in result.warnings)
    assert not any('/broken-' in warning and 'using placeholder' in warning for warning in result.warnings)
    assert result.endpoints_built >= 1


@pytest.mark.asyncio
async def test_all_of_validates_preserved_enum_candidates_against_both_branches(imported):
    document = spec()
    document['paths']['/enum-second-valid'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {
                        'type': 'object', 'required': ['a'],
                        'enum': [{'a': 1}, {'a': 1, 'b': 2}],
                        'properties': {'a': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {
                        'type': 'object', 'required': ['b'],
                        'properties': {'b': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/enum-none-valid'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {
                        'type': 'object', 'required': ['a'],
                        'enum': [{'a': 1}, {'a': 1, 'b': 'wrong-type'}],
                        'properties': {'a': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {
                    'payload': {
                        'type': 'object', 'required': ['b'],
                        'properties': {'b': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    paths = [node.text or '' for node in root.findall(".//stringProp[@name='HTTPSampler.path']")]
    assert '/v1/enum-second-valid' in paths
    assert '/v1/enum-none-valid' not in paths
    valid_sampler = next(s for s in root.findall('.//HTTPSamplerProxy')
                         if s.find("stringProp[@name='HTTPSampler.path']").text == '/v1/enum-second-valid')
    body = json.loads(valid_sampler.find(".//stringProp[@name='Argument.value']").text)
    assert body == {'payload': {'a': 1, 'b': 2}}
    assert any('Skipped' in warning and '/enum-none-valid' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_all_of_accepts_integral_floats_and_rejects_fractions_and_booleans(imported):
    document = spec()
    def payload(example):
        return {'post': {
            'requestBody': {'required': True, 'content': {'application/json': {'schema': {
                'allOf': [
                    {'type': 'object', 'required': ['payload'], 'properties': {'payload': {
                        'type': 'object', 'required': ['a'], 'example': example,
                        'properties': {'a': {'type': 'integer'}}}}},
                    {'type': 'object', 'required': ['payload'], 'properties': {'payload': {
                        'type': 'object', 'required': ['a'],
                        'properties': {'a': {'type': 'integer'}}}}},
                ]}}}},
            'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/integral'] = payload({'a': 1.0})
    document['paths']['/integral-enum'] = {'post': {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'allOf': [
                {'type': 'object', 'required': ['payload'], 'properties': {'payload': {
                    'type': 'object', 'required': ['a'], 'enum': [{'a': 1.0}],
                    'properties': {'a': {'type': 'integer'}}}}},
                {'type': 'object', 'required': ['payload'], 'properties': {'payload': {
                    'type': 'object', 'required': ['a'],
                    'properties': {'a': {'type': 'integer'}}}}},
            ]}}}},
        'responses': {'200': {'description': 'ok'}}}}
    document['paths']['/fraction'] = payload({'a': 1.5})
    document['paths']['/bool-int'] = payload({'a': True})
    result = await OpenAPIImporter().import_from_dict(document)
    assert result.success, result.error
    root = ET.parse(result.jmx_paths[0]).getroot()
    bodies = {}
    for sampler in root.findall('.//HTTPSamplerProxy'):
        path = sampler.find("stringProp[@name='HTTPSampler.path']").text or ''
        raw = sampler.find(".//stringProp[@name='Argument.value']")
        if raw is not None and raw.text:
            bodies[path] = json.loads(raw.text)
    assert bodies['/v1/integral']['payload']['a'] == 1
    assert bodies['/v1/integral-enum']['payload']['a'] == 1
    assert '/v1/fraction' not in bodies
    assert '/v1/bool-int' not in bodies
    assert any('/fraction' in warning for warning in result.warnings)
    assert any('/bool-int' in warning for warning in result.warnings)
