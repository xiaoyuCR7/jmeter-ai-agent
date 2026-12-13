"""Regression tests for jmeter tool read_test_log, report_parser, sse_parser, run_guard, and distributed_executor."""

import asyncio
import os
import sys
import zlib

import pytest

from app.core.config import settings
from app.services.ai.agent.tools import jmeter as jmeter_tools
from app.services.engines import sse_parser
from app.services.jmeter import run_guard
from app.services.jmeter.distributed_executor import DistributedExecutor
from app.services.jmeter.report_parser import ReportParser


@pytest.mark.asyncio
async def test_read_test_log_rejects_directory_and_invalid_lines(tmp_path, monkeypatch):
    monkeypatch.setattr('app.core.config.safe_path', lambda p: p)

    # Directory should return structured error instead of raising IsADirectoryError
    dir_res = await jmeter_tools.read_test_log(str(tmp_path), lines=10)
    assert 'error' in dir_res and dir_res['log'] == ''

    log_file = tmp_path / 'test.log'
    log_file.write_text('line1\nline2\n', encoding='utf-8', newline='\n')

    # Invalid lines (bool or out of range) should return structured error instead of raising ValueError
    bool_res = await jmeter_tools.read_test_log(str(log_file), lines=True)
    assert 'error' in bool_res and bool_res['log'] == ''

    bad_res = await jmeter_tools.read_test_log(str(log_file), lines=0)
    assert 'error' in bad_res and bad_res['log'] == ''

    ok_res = await jmeter_tools.read_test_log(str(log_file), lines=1)
    assert ok_res == {'log': 'line2\n', 'line_count': 1}


def test_report_parser_bucket_sort_key_and_read_log_bool_guard(tmp_path):
    assert ReportParser._bucket_sort_key('-30-0s') == -30
    assert ReportParser._bucket_sort_key('0-30s') == 0
    assert ReportParser._bucket_sort_key('60-90s') == 60
    assert ReportParser._bucket_sort_key('invalid') == 0

    log_file = tmp_path / 'sample.log'
    log_file.write_text('a\nb\n', encoding='utf-8')
    parser = ReportParser()
    with pytest.raises(ValueError, match='tail_lines'):
        parser.read_log(str(log_file), tail_lines=True)


@pytest.mark.asyncio
async def test_sse_parser_drains_compressed_stream_without_oversized_frame():
    payload = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    compressed = zlib.compress(payload)

    class FakeResp:
        headers = {'content-encoding': 'deflate'}

        async def aiter_raw(self):
            yield compressed

    stop_event = asyncio.Event()
    lines = []
    async for line in sse_parser._iter_bounded_sse_lines(FakeResp(), get_timeout=lambda: 5.0, stop_event=stop_event):
        lines.append(line)
    assert any('hi' in ln for ln in lines)


@pytest.mark.asyncio
async def test_run_guard_handles_unicode_superscript_digit_elapsed(tmp_path):
    jtl = tmp_path / 'result.jtl'
    jtl.write_text('timeStamp,elapsed,success\n1700000000000,²,true\n', encoding='utf-8')

    seen_samples = []

    class FakeWindow:
        def __init__(self, *_a, **_kw):
            self.samples = []
            self.first_ms = None

        def rebase(self, _shift):
            pass

        def add(self, ts, ok, elapsed_ms):
            self.samples.append((ts, ok, elapsed_ms))
            seen_samples.append((ts, ok, elapsed_ms))

        def trim(self, _now):
            pass

    calls = 0

    async def fake_sleep(_sec):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise asyncio.CancelledError()

    orig_sleep = asyncio.sleep
    orig_window = run_guard.Window
    try:
        run_guard.Window = FakeWindow
        asyncio.sleep = fake_sleep
        with pytest.raises(asyncio.CancelledError):
            await run_guard.watch(str(jtl), lambda _reason: orig_sleep(0), check_seconds=0.01)
    finally:
        run_guard.Window = orig_window
        asyncio.sleep = orig_sleep

    assert seen_samples == [(1700000000000, True, 0)]


@pytest.mark.asyncio
async def test_distributed_executor_rejects_oversized_explicit_remote_engines(monkeypatch):
    monkeypatch.setattr(settings, 'JMETER_DISTRIBUTED_MAX_ENGINES', 2)
    captured = {}

    class FakeExecutor:
        async def execute(self, jmx_path, execution_id, progress_callback=None, remote_engines=None):
            captured['remote_engines'] = remote_engines
            return {'ok': True}

    dist = DistributedExecutor(executor=FakeExecutor())
    with pytest.raises(ValueError, match='Too many remote engines'):
        await dist.execute('/tmp/plan.jmx', 'exec-1', remote_engines=[' 10.0.0.1 ', '', '10.0.0.2', '10.0.0.3'])
    assert 'remote_engines' not in captured

    await dist.execute('/tmp/plan.jmx', 'exec-2', remote_engines=[' 10.0.0.1 ', '', '10.0.0.2'])
    assert captured['remote_engines'] == ['10.0.0.1', '10.0.0.2']


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX unlink-while-open semantics')
@pytest.mark.asyncio
async def test_read_test_log_reads_opened_descriptor_across_unlink_and_replace(tmp_path, monkeypatch):
    monkeypatch.setattr('app.core.config.safe_path', lambda p: p)
    log_file = tmp_path / 'run.log'
    log_file.write_text('original-line-1\noriginal-line-2\n', encoding='utf-8', newline='\n')

    orig_to_thread = asyncio.to_thread

    async def replacing_to_thread(fn, *args, **kwargs):
        log_file.unlink()
        log_file.write_text('replacement-line\n', encoding='utf-8', newline='\n')
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(jmeter_tools.asyncio, 'to_thread', replacing_to_thread)
    res = await jmeter_tools.read_test_log(str(log_file), lines=2)
    assert res == {'log': 'original-line-1\noriginal-line-2\n', 'line_count': 2}


@pytest.mark.skipif(sys.platform == 'win32' or not hasattr(os, 'mkfifo'), reason='POSIX FIFO required')
@pytest.mark.asyncio
async def test_read_test_log_rejects_fifo_without_blocking(tmp_path, monkeypatch):
    monkeypatch.setattr('app.core.config.safe_path', lambda p: p)
    fifo_path = tmp_path / 'pipe.log'
    os.mkfifo(fifo_path)
    res = await asyncio.wait_for(jmeter_tools.read_test_log(str(fifo_path), lines=5), timeout=1.0)
    assert 'error' in res
    assert res['log'] == ''


@pytest.mark.asyncio
async def test_read_test_log_rejects_non_log_jmx_file(tmp_path, monkeypatch):
    monkeypatch.setattr('app.core.config.safe_path', lambda p: p)
    jmx_file = tmp_path / 'plan.jmx'
    jmx_file.write_text('<jmeterTestPlan/>', encoding='utf-8')
    res = await jmeter_tools.read_test_log(str(jmx_file), lines=10)
    assert 'error' in res
    assert res['log'] == ''
