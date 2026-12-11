"""Regression tests for JMeter lint, run guard, stream metrics, JMX builder, load variants, and plan/MCP routes."""
from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api import mcp_routes, plan_routes
from app.services.jmeter import jmx_builder, jmx_lint, load_variants, run_guard, stream_metrics_parser
from app.services.jmeter.report_parser import ReportParser

_REAL_LOAD_CHECK = jmx_lint.load_check


def test_without_threads_zeroes_intprop_longprop_and_stringprop():
    jmx = (
        '<jmeterTestPlan><hashTree><TestPlan/>'
        '<hashTree>'
        '<ThreadGroup><intProp name="ThreadGroup.num_threads">25</intProp></ThreadGroup>'
        '<ThreadGroup><longProp name="ThreadGroup.num_threads">50</longProp></ThreadGroup>'
        '<ThreadGroup><stringProp name="ThreadGroup.num_threads">10</stringProp></ThreadGroup>'
        '</hashTree></hashTree></jmeterTestPlan>'
    )
    zeroed = jmx_lint._without_threads(jmx)
    root = ET.fromstring(zeroed)
    values = [p.text for p in root.iter() if p.get('name') == 'ThreadGroup.num_threads']
    assert values == ['0', '0', '0']


def test_load_check_returns_structured_failure_on_invalid_xml():
    fake_executor = SimpleNamespace(jmeter_path='/usr/bin/jmeter')
    with patch('app.services.jmeter.executor.get_executor', return_value=fake_executor):
        result = _REAL_LOAD_CHECK('<broken xml')
    assert result['checked'] is True
    assert result['ok'] is False
    assert result['error']


def test_jtl_tail_skips_leading_blank_lines(tmp_path):
    jtl = tmp_path / 'out.jtl'
    jtl.write_text(
        '\n\r\ntimeStamp,elapsed,label,success\n1700000000000,120,GET /health,true\n',
        encoding='utf-8',
    )
    tail = run_guard.JtlTail(str(jtl))
    rows = tail.read()
    assert len(rows) == 1
    assert rows[0]['label'] == 'GET /health'
    assert rows[0]['success'] == 'true'

    with jtl.open('a', encoding='utf-8') as f:
        f.write('1700000001000,200,GET /health,false\n')
    rows2 = tail.read()
    assert len(rows2) == 1
    assert rows2[0]['success'] == 'false'


def test_stream_metrics_parser_handles_subnormal_elapsed_and_huge_tpot(tmp_path):
    jsonl = tmp_path / 'stream_metrics.jsonl'
    records = [
        {'label': 'chat', 'output_tokens': 10, 'elapsed_ms': 1e-322, 'ttft_ms': 5},
        {'label': 'chat', 'output_tokens': 10, 'elapsed_ms': 1e-308, 'ttft_ms': 5},
        {'label': 'chat', 'output_tokens': 5, 'elapsed_ms': 1000, 'tpot_ms': 1e308},
        {'label': 'chat', 'output_tokens': 5, 'elapsed_ms': 500, 'ttft_ms': 100},
    ]
    jsonl.write_text('\n'.join(json.dumps(r) for r in records) + '\n', encoding='utf-8')
    parsed = stream_metrics_parser.parse_stream_metrics(ReportParser(), str(jsonl))
    assert parsed is not None
    assert parsed.total_streams == 4
    assert parsed.per_stream_tokens_per_sec_avg > 0


def test_build_jmx_stringifies_root_attrs_and_rejects_invalid_tree():
    valid = {
        'testclass': 'TestPlan',
        'testname': 'Plan',
        'properties': {'__root_attrs': {'version': 1.2}},
        'children': [],
    }
    xml = jmx_builder.build_jmx(valid)
    assert 'version="1.2"' in xml

    bad_tag = {'testclass': 'Bad Tag', 'testname': 'Plan', 'properties': {}, 'children': []}
    with pytest.raises(ValueError, match='Invalid JMX tree'):
        jmx_builder.build_jmx(bad_tag)

    bad_source = {
        'testclass': 'TestPlan',
        'testname': 'Plan',
        'properties': {'__source': {'props': [('', '<not-xml')], 'snapshot': {}}},
        'children': [],
    }
    with pytest.raises(ValueError, match='Invalid JMX tree'):
        jmx_builder.build_jmx(bad_source)


def test_scale_threads_rejects_bool_and_corrupt_xml():
    valid_jmx = (
        b'<jmeterTestPlan><hashTree><TestPlan/><hashTree>'
        b'<ThreadGroup enabled="true" testname="TG">'
        b'<stringProp name="ThreadGroup.num_threads">5</stringProp>'
        b'</ThreadGroup></hashTree></hashTree></jmeterTestPlan>'
    )
    with pytest.raises(ValueError):
        load_variants.scale_threads(valid_jmx, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        load_variants.scale_threads(b'<broken', 10)


def test_parse_test_plan_returns_400_on_corrupt_jmx_and_sanitizes_500(tmp_path):
    bad_file = tmp_path / 'bad.jmx'
    bad_file.write_text('<broken', encoding='utf-8')
    fake_plan = SimpleNamespace(id='p1', jmx_path=str(bad_file))

    with patch.dict(plan_routes.store.test_plans, {'p1': fake_plan}, clear=False):
        with pytest.raises(HTTPException) as exc_400:
            asyncio.run(plan_routes.parse_test_plan('p1'))
        assert exc_400.value.status_code == 400

        with patch('app.api.plan_routes.parse_jmx', side_effect=RuntimeError('/secret/path/boom')):
            with pytest.raises(HTTPException) as exc_500:
                asyncio.run(plan_routes.parse_test_plan('p1'))
            assert exc_500.value.status_code == 500
            assert '/secret/path/boom' not in exc_500.value.detail
            assert 'RuntimeError' in exc_500.value.detail


def test_mcp_post_handles_null_result_without_type_error():
    class FakeRequest:
        headers = {}

        async def stream(self):
            yield b'{"jsonrpc":"2.0","id":1,"method":"ping"}'

        async def is_disconnected(self):
            await asyncio.sleep(10)
            return False

    with patch.object(
        mcp_routes.mcp_server,
        'handle_request',
        new=AsyncMock(return_value={'jsonrpc': '2.0', 'id': 1, 'result': None}),
    ):
        resp = asyncio.run(mcp_routes.mcp_streamable_http(FakeRequest()))
    assert resp.status_code == 200
    assert 'Mcp-Session-Id' not in resp.headers
