"""Every finished run gets the same report and history, and a report can be questioned afterwards."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import settings
from app.models.schemas import (
    DetailedTestSummary, FactSheet, ReportAnalysis, TestExecutionInfo as Execution, TestExecutionStatus as Status,
)
from app.services import post_run, run_diagnostics
from app.services.ai import analysis_context
from app.services.ai.agent.types import AgentResult
from app.services.evidence import _load_generator, _format_load_generator


def summary():
    return DetailedTestSummary(total_requests=10, avg_response_time=100, min_response_time=1, max_response_time=200,
                               error_rate=0, throughput=5, received_bytes_per_sec=1, sent_bytes_per_sec=1)


def completed(tmp_path, **overrides):
    values = dict(id='run', project_id='p', status=Status.COMPLETED, summary=summary(), test_plan_id='plan',
                  report_dir=str(tmp_path), context_snapshot={'test_config': {'test_type': 'baseline'}})
    return SimpleNamespace(**values | overrides)


@pytest.fixture
def steps(monkeypatch):
    """Records which post-run steps ran."""
    ran = []
    async def analyze(execution, ai_model, lang=None):
        ran.append(('analysis', ai_model))
    async def record(execution):
        ran.append('facts')
    monkeypatch.setattr(post_run, '_write_analysis', analyze)
    monkeypatch.setattr(post_run, 'record_facts', record)
    return ran


@pytest.mark.asyncio
async def test_a_finished_run_gets_its_analysis_and_history(steps, tmp_path):
    await post_run.finish_run(completed(tmp_path), 'model-a')
    assert steps == [('analysis', 'model-a'), 'facts']


@pytest.mark.asyncio
async def test_turning_analysis_off_keeps_the_measured_history(steps, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_ANALYSIS_ENABLED', False)
    await post_run.finish_run(completed(tmp_path))
    assert steps == ['facts']


@pytest.mark.asyncio
async def test_a_capacity_step_waits_for_the_search_report(steps, tmp_path):
    snapshot = {'test_config': {}, 'purpose': {'kind': 'capacity', 'search_id': 's', 'step': 2}}
    await post_run.finish_run(completed(tmp_path, context_snapshot=snapshot))
    assert steps == ['facts']


@pytest.mark.asyncio
@pytest.mark.parametrize('overrides', [{'status': Status.FAILED}, {'status': Status.CANCELLED}, {'summary': None}])
async def test_a_run_without_results_gets_no_post_run_work(steps, tmp_path, overrides):
    await post_run.finish_run(completed(tmp_path, **overrides))
    assert steps == []


def test_the_analysis_is_told_how_busy_the_load_generator_was():
    machine = _load_generator({'cpu_percent': 91, 'memory_percent': 70, 'disk_percent': 5}, None)
    assert machine == {'before': {'cpu_percent': 91, 'memory_percent': 70}, 'after': None}
    assert '压测机' in _format_load_generator(machine) and '91' in _format_load_generator(machine)
    assert _load_generator(None, None) is None and _format_load_generator(None) == ''


def test_the_analysis_is_told_when_the_load_generator_was_the_limit():
    during = {'samples': 24, 'interval_seconds': 5, 'cpu_avg': 93.0, 'cpu_peak': 100.0, 'memory_avg': 60.0,
              'memory_peak': 61.0, 'saturated_share': 0.75, 'saturated': True}
    machine = _load_generator({'cpu_percent': 12, 'memory_percent': 50},
                              {'cpu_percent': 30, 'memory_percent': 55, 'during': during})
    assert machine['saturated'] is True and machine['during']['cpu_peak'] == 100.0
    text = _format_load_generator(machine)
    assert '压测机饱和' in text and '75%' in text and '不能当作被测系统的性能' in text
    quiet = _load_generator(None, {'cpu_percent': 30, 'memory_percent': 55, 'during': {**during, 'saturated': False}})
    assert quiet['saturated'] is False and '压测机饱和' not in _format_load_generator(quiet)


def fact(execution_id='old-run-1', **overrides):
    return FactSheet(**dict(execution_id=execution_id, module='plan', version='unknown', test_type='baseline',
                            total_requests=10, throughput=12.5, avg_response_time=321.0, error_rate=1.5,
                            percentiles={'p95': 654.0, 'p99': 987.0}) | overrides)


@pytest.mark.asyncio
async def test_history_stays_within_the_plans_configuration_and_leaves_this_run_out(monkeypatch):
    found = AsyncMock(return_value=[fact('run'), fact('older')])
    monkeypatch.setattr(analysis_context.fact_ledger, 'get_facts_for_module_version', found)
    facts = await analysis_context.recent_facts('plan', 'unknown', 'scope-1', 'run')
    assert [item.execution_id for item in facts] == ['older']
    assert found.call_args.kwargs['context_scope'] == 'scope-1'
    assert await analysis_context.recent_facts('plan', 'unknown', '', 'run') == []


def test_recent_runs_can_be_quoted_without_counting_as_wrong_about_this_one():
    text = analysis_context.format_recent_facts([fact()])
    assert '321.0' in text and '987.0' in text and '12.5' in text
    assert {321.0, 654.0, 987.0, 12.5, 1.5} <= set(analysis_context.fact_values([fact()]))
    assert analysis_context.format_recent_facts([]) == ''


@pytest.mark.parametrize('error, log, code', [
    ('Test timed out after 3600s', '', 'timed_out'),
    ('System overloaded: CPU critically high', '', 'load_generator_busy'),
    (None, 'ERROR o.a.j.JMeter: java.lang.OutOfMemoryError: Java heap space', 'out_of_memory'),
    (None, 'CannotResolveClassException: kg.apc.jmeter.threads.UltimateThreadGroup', 'missing_plugin'),
    (None, 'java.io.FileNotFoundException: users.csv (No such file or directory)', 'missing_file'),
    (None, 'java.net.BindException: Address already in use', 'port_in_use'),
    (None, 'Error in NonGUIDriver java.lang.IllegalArgumentException', 'plan_unreadable'),
    (None, 'INFO all fine\nERROR something odd happened', 'unknown'),
])
def test_a_failed_run_says_what_stopped_it(error, log, code):
    assert run_diagnostics.diagnose_failure(error, log)['code'] == code


def test_a_failure_diagnosis_shows_the_line_it_read():
    diagnosis = run_diagnostics.diagnose_failure(None, 'INFO ok\nERROR java.lang.OutOfMemoryError: heap\nINFO end')
    assert 'OutOfMemoryError' in diagnosis['line']
    assert run_diagnostics.diagnose_failure(None, '') == {'code': 'unknown', 'line': ''}


@pytest.fixture
def run_with_report(monkeypatch, tmp_path):
    from app.api import execution_routes, model_routes, routes, shared
    execution = Execution(id='run', test_plan_id='plan', status=Status.COMPLETED, jmx_path='a.jmx',
                          report_dir=str(tmp_path), start_time=datetime.now(), ai_analysis=ReportAnalysis(
                              overall_assessment='还行', conclusion='结束'))
    monkeypatch.setattr(shared.store, 'get_execution', lambda execution_id: execution)
    saved = []
    async def persist(updated):
        saved.append(updated)
    monkeypatch.setattr(execution_routes, 'persist_execution', persist)
    monkeypatch.setattr(model_routes.AIAdapterFactory, 'create', lambda model: SimpleNamespace())
    ask = AsyncMock(return_value=AgentResult(True, 'q', output='慢在建连', analysis={
        'validation': {'mismatches': [{'metric': 'p95', 'claimed': 1, 'actual': 2}]}}))
    from app.services.ai.agent.base import BaseAgent

    class Agent(BaseAgent):
        resolve_execution = staticmethod(AsyncMock(return_value={'execution_id': 'run'}))

        def __init__(self, adapter):
            super().__init__('questions', adapter)

        async def run_analysis(self, *args, **kwargs):
            return await ask(*args, **kwargs)
    monkeypatch.setattr(execution_routes, 'AnalysisAgent', Agent)
    app = FastAPI()
    app.include_router(routes.router)
    return SimpleNamespace(app=app, ask=ask, saved=saved, execution=execution)


async def post_question(app, question='为什么慢？'):
    """The status, and for a started answer its last event: the saved answer or the error."""
    import json
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        response = await client.post('/executions/run/questions/stream', json={'question': question})
    if response.status_code != 200:
        return response.status_code, None
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    return 200, events[-1]


@pytest.mark.asyncio
async def test_a_question_is_answered_and_kept_with_the_analysis(run_with_report, tmp_path):
    status, last = await post_question(run_with_report.app)
    assert status == 200 and last['step'] == 'answer' and last['answer']['answer'] == '慢在建连'
    assert last['answer']['mismatches'][0]['metric'] == 'p95'
    assert '还行' in run_with_report.ask.call_args.kwargs['context']
    stored = run_with_report.saved[0].ai_analysis.follow_ups
    assert stored[0]['question'] == '为什么慢？'
    assert '慢在建连' in (tmp_path / 'ai_analysis.md').read_text(encoding='utf-8')


@pytest.mark.asyncio
async def test_a_failed_answer_keeps_nothing(run_with_report):
    run_with_report.ask.return_value = AgentResult(False, 'q', error='model down')
    status, last = await post_question(run_with_report.app)
    assert last['step'] == 'error' and 'model down' in last['message'] and not run_with_report.saved


@pytest.mark.asyncio
async def test_a_run_without_an_analysis_cannot_be_questioned(run_with_report):
    run_with_report.execution.ai_analysis = None
    assert (await post_question(run_with_report.app))[0] == 409
    run_with_report.ask.assert_not_awaited()


def test_questions_are_bounded():
    from app.models.schemas import RunQuestion
    with pytest.raises(ValueError):
        RunQuestion(question='')
    with pytest.raises(ValueError):
        RunQuestion(question='x' * 2001)


@pytest.mark.asyncio
async def test_a_run_deleted_while_answering_keeps_nothing(run_with_report, monkeypatch):
    from app.api import shared
    reads = iter([run_with_report.execution, None])
    monkeypatch.setattr(shared.store, 'get_execution', lambda execution_id: next(reads))
    assert (await post_question(run_with_report.app))[1]['step'] == 'error'
    assert not run_with_report.saved


@pytest.mark.asyncio
async def test_a_run_cannot_be_questioned_while_its_analysis_is_written(run_with_report):
    run_with_report.execution.report_status = 'running'
    assert (await post_question(run_with_report.app))[0] == 409
    run_with_report.ask.assert_not_awaited()


@pytest.mark.asyncio
async def test_questions_asked_together_are_both_kept(run_with_report, monkeypatch):
    import asyncio
    from app.api import execution_routes, shared
    latest = {'run': run_with_report.execution}
    monkeypatch.setattr(shared.store, 'get_execution', lambda execution_id: latest['run'])
    async def persist(updated):
        await asyncio.sleep(0)  # A database write gives the other request its turn.
        latest['run'] = updated
    monkeypatch.setattr(execution_routes, 'persist_execution', persist)
    responses = await asyncio.gather(post_question(run_with_report.app, '一'), post_question(run_with_report.app, '二'))
    assert [last['step'] for _, last in responses] == ['answer', 'answer']
    assert sorted(item['question'] for item in latest['run'].ai_analysis.follow_ups) == ['一', '二']


@pytest.fixture
def stored_run(monkeypatch, tmp_path):
    """One run in the store; persisting replaces it, as the real store does."""
    from app.services import execution_lifecycle
    run = Execution(id='run', test_plan_id='plan', status=Status.COMPLETED, jmx_path='a.jmx',
                    report_dir=str(tmp_path), summary=summary(), report_status='completed')
    held = {'run': run}
    saved = []
    async def persist(updated):
        saved.append(updated.model_copy(deep=True))
        held['run'] = updated.model_copy(deep=True)
    monkeypatch.setattr(execution_lifecycle, 'persist_execution', persist)
    monkeypatch.setattr(post_run.store, 'get_execution', lambda execution_id: held.get(execution_id))
    monkeypatch.setattr(type(post_run.store), 'executions', property(lambda self: dict(held)))
    from app.services.ai.memory import fact_ledger
    monkeypatch.setattr(fact_ledger, 'load', AsyncMock(return_value=None))
    return SimpleNamespace(held=held, saved=saved)


@pytest.mark.asyncio
async def test_reanalysis_drops_a_stale_failed_analysis(stored_run, monkeypatch, tmp_path):
    stored_run.held['run'].ai_analysis = ReportAnalysis(
        analysis_status='failed', overall_assessment='AI analysis failed: quota', conclusion='AI analysis did not finish')
    stored_run.held['run'].report_dir = str(tmp_path)
    (tmp_path / 'ai_analysis.md').write_text('**Analysis status**: failed\n', encoding='utf-8')

    async def analyze(execution, ai_model, lang=None):
        assert execution.ai_analysis is None
        execution.ai_analysis = ReportAnalysis(overall_assessment='new', conclusion='done')
    monkeypatch.setattr(post_run, '_write_analysis', analyze)
    started = await post_run.start_reanalysis('run', 'model-b')
    assert started.report_status == 'running'
    assert started.ai_analysis is None
    assert stored_run.saved[0].ai_analysis is None
    assert not (tmp_path / 'ai_analysis.md').exists()
    await post_run._reanalyses['run']
    final = stored_run.held['run']
    assert final.report_status == 'completed'
    assert final.ai_analysis.analysis_status == 'completed'
    assert final.ai_analysis.overall_assessment == 'new'


@pytest.mark.asyncio
async def test_reanalysis_keeps_the_old_report_when_it_cannot_be_removed(stored_run, monkeypatch, tmp_path):
    stored_run.held['run'].ai_analysis = ReportAnalysis(
        analysis_status='failed', overall_assessment='AI analysis failed: quota', conclusion='no')
    stored_run.held['run'].report_dir = str(tmp_path)
    report = tmp_path / 'ai_analysis.md'
    report.write_text('failed report\n', encoding='utf-8')

    def remove(path):
        raise PermissionError(path)
    monkeypatch.setattr(post_run.os, 'remove', remove)
    with pytest.raises(RuntimeError, match='分析报告|previous analysis'):
        await post_run.start_reanalysis('run')
    assert not stored_run.saved
    assert report.read_text(encoding='utf-8') == 'failed report\n'
    assert stored_run.held['run'].ai_analysis.analysis_status == 'failed'
    assert 'run' not in post_run._reanalyses


@pytest.mark.asyncio
async def test_a_failed_reanalysis_save_puts_the_old_report_back(stored_run, monkeypatch, tmp_path):
    from app.services import execution_lifecycle
    stored_run.held['run'].ai_analysis = ReportAnalysis(
        analysis_status='invalid', overall_assessment='bad', conclusion='no')
    stored_run.held['run'].report_dir = str(tmp_path)
    report = tmp_path / 'ai_analysis.md'
    report.write_text('invalid report\n', encoding='utf-8')

    async def persist(updated):
        raise RuntimeError('db down')
    monkeypatch.setattr(execution_lifecycle, 'persist_execution', persist)
    with pytest.raises(RuntimeError, match='db down'):
        await post_run.start_reanalysis('run')
    assert report.read_text(encoding='utf-8') == 'invalid report\n'
    assert stored_run.held['run'].ai_analysis.analysis_status == 'invalid'
    assert 'run' not in post_run._reanalyses


@pytest.mark.asyncio
async def test_an_analysis_can_be_written_again(stored_run, monkeypatch):
    async def analyze(execution, ai_model, lang=None):
        execution.ai_analysis = ReportAnalysis(overall_assessment=f'by {ai_model}', conclusion='done')
    monkeypatch.setattr(post_run, '_write_analysis', analyze)
    started = await post_run.start_reanalysis('run', 'model-b')
    assert started.report_status == 'running' and stored_run.saved[0].report_status == 'running'
    await post_run._reanalyses['run']
    final = stored_run.held['run']
    assert final.report_status == 'completed' and final.ai_analysis.overall_assessment == 'by model-b'
    assert 'run' not in post_run._reanalyses


@pytest.mark.asyncio
async def test_a_failed_reanalysis_says_why(stored_run, monkeypatch):
    monkeypatch.setattr(post_run, '_write_analysis', AsyncMock(side_effect=RuntimeError('model down')))
    await post_run.start_reanalysis('run')
    await post_run._reanalyses['run']
    assert stored_run.held['run'].report_status == 'failed' and stored_run.held['run'].report_error == 'model down'


@pytest.mark.asyncio
@pytest.mark.parametrize('change, error', [
    ({'status': Status.FAILED}, ValueError), ({'summary': None}, ValueError), ({'report_status': 'running'}, RuntimeError)])
async def test_only_a_finished_idle_run_can_be_analysed_again(stored_run, change, error):
    for key, value in change.items():
        setattr(stored_run.held['run'], key, value)
    with pytest.raises(error):
        await post_run.start_reanalysis('run')
    assert not stored_run.saved


@pytest.mark.asyncio
async def test_a_restart_ends_analyses_that_were_running(stored_run):
    stored_run.held['run'].report_status = 'running'
    await post_run.recover_interrupted()
    assert stored_run.held['run'].report_status == 'failed'
    assert stored_run.held['run'].report_error == post_run.interrupted()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure, status', [(LookupError('run'), 404), (ValueError('no'), 409), (RuntimeError('busy'), 409)])
async def test_the_analysis_endpoint_reports_why_it_cannot_start(monkeypatch, failure, status):
    from app.api import execution_routes, routes
    monkeypatch.setattr(execution_routes.post_run, 'start_reanalysis', AsyncMock(side_effect=failure))
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        assert (await client.post('/executions/run/analysis')).status_code == status
