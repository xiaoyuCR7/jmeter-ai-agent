"""API boundary regressions using temporary files, without HTTP or external services."""
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile


@pytest.mark.asyncio
async def test_system_resource_sampling_does_not_block_event_loop(monkeypatch):
    import threading
    from app.api import system_routes
    from app.services.jmeter.resource_monitor import get_resource_monitor
    caller = threading.get_ident()
    threads = []
    def sample():
        threads.append(threading.get_ident())
        return SimpleNamespace(to_dict=lambda: {'cpu_percent': 0})
    monkeypatch.setattr(get_resource_monitor(), 'snapshot', sample)
    assert await system_routes.get_system_resources() == {'cpu_percent': 0}
    assert threads and threads[0] != caller


@pytest.mark.asyncio
async def test_resource_fallback_uses_configured_readiness_thresholds(monkeypatch):
    import psutil
    from app.api import shared, system_routes
    from app.services.jmeter.resource_monitor import get_resource_monitor
    def failed():
        raise OSError('fixture unavailable disk')
    monkeypatch.setattr(get_resource_monitor(), 'snapshot', failed)
    monkeypatch.setattr(shared.settings, 'RESOURCE_CPU_THRESHOLD', 50)
    monkeypatch.setattr(shared.settings, 'RESOURCE_MEMORY_THRESHOLD', 70)
    monkeypatch.setattr(psutil, 'cpu_percent', lambda **kwargs: 60)
    monkeypatch.setattr(psutil, 'virtual_memory', lambda: SimpleNamespace(percent=60, used=1024, total=2048))
    assert (await system_routes.get_system_resources())['is_healthy'] is False


@pytest.mark.asyncio
async def test_invalid_analysis_is_recorded_on_the_analysis_not_the_report(monkeypatch, tmp_path):
    from app.services import post_run
    from app.models.schemas import TestExecutionStatus
    from app.models.schemas import ReportAnalysis
    analysis = ReportAnalysis(analysis_status='invalid', overall_assessment='Invalid model response', conclusion='Unknown')
    monkeypatch.setattr(post_run, 'TestAnalyzer', lambda **kwargs: SimpleNamespace(analyze=AsyncMock(return_value=analysis)))
    execution = SimpleNamespace(id='fixture', status=TestExecutionStatus.COMPLETED,
        summary=SimpleNamespace(model_dump=lambda: {'total_requests': 10}), test_plan_id='fixture',
        report_dir=str(tmp_path), error_message=None, log_path=None, report_status='running', report_error=None, context_snapshot={})
    await post_run.finish_run(execution)
    assert execution.status == TestExecutionStatus.COMPLETED
    # The parsed report is still good; the lifecycle restores its status after postprocessing.
    assert execution.report_status == 'running' and execution.report_error is None
    assert execution.ai_analysis.analysis_status == 'invalid'
    assert '尚未逐项事实核验' in (tmp_path / 'ai_analysis.md').read_text(encoding='utf-8')


@pytest.mark.asyncio
async def test_failed_execution_without_report_directory_is_readable(monkeypatch):
    from app.api import execution_routes, plan_routes
    from app.models.schemas import TestExecutionInfo

    execution = TestExecutionInfo(id='failed-no-report', test_plan_id='unknown', status='failed',
                                 start_time=datetime.now(), jmx_path='missing.jmx', report_dir=None)
    monkeypatch.setitem(plan_routes.store.executions, execution.id, execution)
    report = await execution_routes.get_report(execution.id)
    assert report.status == 'failed'
    assert report.raw_data_path is None
    assert report.html_report_path is None
    assert report.summary.total_requests == 0


@pytest.fixture
def csv_root(tmp_path, monkeypatch):
    from app.api import data_routes
    root = tmp_path / 'data'
    root.mkdir()
    monkeypatch.setattr(data_routes, 'TEST_DATA_DIR', str(root))
    (tmp_path / 'outside.csv').write_text('dummy\nsentinel\n')
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['preview', 'delete'])
async def test_csv_traversal_is_rejected(csv_root, operation):
    from app.api import data_routes
    path = str(csv_root / '..' / 'outside.csv')
    with pytest.raises(HTTPException) as error:
        if operation == 'preview':
            await data_routes.preview_csv(path, rows=1)
        else:
            await data_routes.delete_data_file(path)
    assert error.value.status_code == 403
    assert (csv_root.parent / 'outside.csv').exists()


@pytest.mark.asyncio
async def test_csv_upload_cannot_escape_through_project_id(csv_root):
    from app.api import data_routes
    file = UploadFile(filename='test.csv', file=BytesIO(b'name\nvalue\n'))
    with pytest.raises(HTTPException) as error:
        await data_routes.upload_csv(file, project_id='..')
    assert error.value.status_code == 403
    assert not (csv_root.parent / 'test.csv').exists()


@pytest.mark.asyncio
async def test_csv_list_cannot_escape_through_project_id(csv_root):
    from app.api import data_routes
    with pytest.raises(HTTPException) as error:
        await data_routes.list_data_files('..')
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_csv_preview_accepts_file_inside_root(csv_root):
    from app.api import data_routes
    file = csv_root / 'valid.csv'
    file.write_text('name\nvalue\n')
    assert (await data_routes.preview_csv(str(file), rows=1))['rows'] == [['value']]
def test_utc_now_naive_preserves_legacy_database_contract():
    from datetime import datetime, timezone
    from app.core.time import utc_now_naive

    before = datetime.now(timezone.utc).replace(tzinfo=None)
    value = utc_now_naive()
    after = datetime.now(timezone.utc).replace(tzinfo=None)

    assert value.tzinfo is None
    assert before <= value <= after



@pytest.mark.asyncio
async def test_saving_tree_with_new_name_persists_the_rename(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text('<jmeterTestPlan><hashTree><TestPlan testclass="TestPlan" testname="P"/><hashTree/></hashTree></jmeterTestPlan>',
                   encoding='utf-8')
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Old', jmx_path=str(jmx),
                        created_at=datetime.now(), test_config=TestConfig(test_type='baseline'), endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    persisted = []
    monkeypatch.setattr(plan_routes, '_persist_test_plan', AsyncMock(side_effect=persisted.append))
    tree = plan_routes.parse_jmx(str(jmx))
    await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree, name='New'))
    assert [p.name for p in persisted] == ['New']
    await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree))
    assert len(persisted) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ['plan.jmx']  # no .backup or .tmp left behind


@pytest.mark.asyncio
async def test_saving_an_edited_thread_group_updates_the_recorded_load(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import APIEndpoint, TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    from app.services.jmeter.jmx_generator import JMXGenerator
    content = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name='GET /api/unknown', method='GET', path='/api/unknown')],
        TestConfig(test_type='baseline', concurrent_users=10, duration_seconds=300),
        'https://reqres.in')
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text(content, encoding='utf-8')
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Imported', jmx_path=str(jmx),
                        created_at=datetime.now(),
                        test_config=TestConfig(test_type='baseline', concurrent_users=10, duration_seconds=300),
                        endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    persisted = []
    monkeypatch.setattr(plan_routes, '_persist_test_plan', AsyncMock(side_effect=persisted.append))
    tree = plan_routes.parse_jmx(str(jmx))
    group = next(child for child in tree['children'] if child.get('testclass') == 'ThreadGroup')
    group['properties']['ThreadGroup.num_threads'] = '1'
    group['properties']['loops'] = 1
    group['properties']['ThreadGroup.scheduler'] = False
    await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree))
    saved = persisted[-1].test_config
    assert saved.concurrent_users == 1 and saved.iterations == 1 and saved.duration_seconds == 0


@pytest.mark.asyncio
async def test_an_open_loop_clears_the_stored_iteration_limit(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import APIEndpoint, TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    from app.services.jmeter.jmx_generator import JMXGenerator
    content = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name='GET /api/unknown', method='GET', path='/api/unknown')],
        TestConfig(test_type='baseline', concurrent_users=1, ramp_up_seconds=0, duration_seconds=0, iterations=1),
        'https://reqres.in')
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text(content, encoding='utf-8')
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Once', jmx_path=str(jmx),
                        created_at=datetime.now(),
                        test_config=TestConfig(test_type='baseline', concurrent_users=1, duration_seconds=0, iterations=1),
                        endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    persisted = []
    monkeypatch.setattr(plan_routes, '_persist_test_plan', AsyncMock(side_effect=persisted.append))
    tree = plan_routes.parse_jmx(str(jmx))
    group = next(child for child in tree['children'] if child.get('testclass') == 'ThreadGroup')
    group['properties']['loops'] = -1
    group['properties']['ThreadGroup.scheduler'] = True
    group['properties']['ThreadGroup.duration'] = '300'
    await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree))
    assert persisted[-1].test_config.iterations is None
    assert persisted[-1].test_config.duration_seconds == 300


@pytest.mark.asyncio
async def test_a_failed_publish_restores_the_stored_load(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import APIEndpoint, TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    from app.services.jmeter.jmx_generator import JMXGenerator
    content = JMXGenerator().generate_basic_jmx(
        [APIEndpoint(name='GET /api/unknown', method='GET', path='/api/unknown')],
        TestConfig(test_type='baseline', concurrent_users=10, duration_seconds=300),
        'https://reqres.in')
    jmx = tmp_path / 'plan.jmx'
    jmx.write_bytes(content.encode('utf-8'))
    original = jmx.read_bytes()
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Imported', jmx_path=str(jmx),
                        created_at=datetime.now(),
                        test_config=TestConfig(test_type='baseline', concurrent_users=10, duration_seconds=300),
                        endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    saved = []

    async def persist(updated):
        plan_routes.store.test_plans[updated.id] = updated
        saved.append(updated)

    def fail_replace(src, dst):
        raise OSError('disk full')

    monkeypatch.setattr(plan_routes, '_persist_test_plan', persist)
    monkeypatch.setattr(plan_routes.os, 'replace', fail_replace)
    tree = plan_routes.parse_jmx(str(jmx))
    group = next(child for child in tree['children'] if child.get('testclass') == 'ThreadGroup')
    group['properties']['ThreadGroup.num_threads'] = '1'
    group['properties']['loops'] = 1
    group['properties']['ThreadGroup.scheduler'] = False
    with pytest.raises(HTTPException):
        await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree))
    assert [item.test_config.concurrent_users for item in saved] == [1, 10]
    assert jmx.read_bytes() == original
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.asyncio
async def test_a_failed_save_does_not_restore_over_a_newer_file(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text('<jmeterTestPlan><hashTree><TestPlan testclass="TestPlan" testname="P"/><hashTree/></hashTree></jmeterTestPlan>',
                   encoding='utf-8')
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Old', jmx_path=str(jmx),
                        created_at=datetime.now(), test_config=TestConfig(test_type='baseline'), endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    newer = b'<jmeterTestPlan><hashTree><TestPlan testclass="TestPlan" testname="Newer"/><hashTree/></hashTree></jmeterTestPlan>'

    async def lose_the_race(_plan):
        jmx.write_bytes(newer)
        raise RuntimeError('version conflict')

    monkeypatch.setattr(plan_routes, '_persist_test_plan', lose_the_race)
    tree = plan_routes.parse_jmx(str(jmx))
    with pytest.raises(HTTPException):
        await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=tree, name='Renamed'))
    assert jmx.read_bytes() == newer


@pytest.mark.asyncio
async def test_failed_tree_save_keeps_the_old_file(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo, UpdateJMXTreeRequest
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text('<jmeterTestPlan><hashTree><TestPlan testclass="TestPlan" testname="P"/><hashTree/></hashTree></jmeterTestPlan>',
                   encoding='utf-8')
    original = jmx.read_bytes()
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='Old', jmx_path=str(jmx),
                        created_at=datetime.now(), test_config=TestConfig(test_type='baseline'), endpoints_count=1)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    def broken_replace(src, dst):
        raise OSError('disk full')
    monkeypatch.setattr(plan_routes.os, 'replace', broken_replace)
    with pytest.raises(HTTPException):
        await plan_routes.update_jmx_tree(plan.id, UpdateJMXTreeRequest(tree=plan_routes.parse_jmx(str(jmx))))
    assert jmx.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ['plan.jmx']


@pytest.mark.asyncio
async def test_post_run_analysis_sees_the_report_evidence_and_records_its_verdict(monkeypatch, tmp_path):
    from app.services import post_run
    from app.models.schemas import TestExecutionStatus
    from app.models.schemas import DetailedTestSummary, ReportAnalysis
    from app.services import evidence as evidence_service
    from app.services import requirements as requirement_service
    analyze = AsyncMock(return_value=ReportAnalysis(overall_assessment='ok', conclusion='ok'))
    monkeypatch.setattr(post_run, 'TestAnalyzer', lambda **kwargs: SimpleNamespace(analyze=analyze))
    from app.services.ai import analysis_context
    monkeypatch.setattr(analysis_context, 'recall', AsyncMock(return_value=analysis_context.Recall()))
    summary = DetailedTestSummary(total_requests=10, avg_response_time=100, min_response_time=1, max_response_time=200,
                                  error_rate=0, throughput=5, received_bytes_per_sec=1, sent_bytes_per_sec=1)
    evaluation = requirement_service.RequirementEvaluation(verdict='fail', passed=1, failed=2, missing=0)
    async def build_evidence(execution, run_summary):
        assert run_summary is summary
        return evidence_service.ExecutionEvidence(execution_id='run', project_id='p', requirements=evaluation,
                                                  baseline=None, server_metrics={'status': 'not_configured'})
    monkeypatch.setattr(evidence_service, 'build_evidence', build_evidence)
    execution = SimpleNamespace(id='run', project_id='p', status=TestExecutionStatus.COMPLETED, summary=summary,
        test_plan_id='plan', report_dir=str(tmp_path), error_message=None, log_path=None,
        report_status='running', report_error=None, context_snapshot={})
    await post_run.finish_run(execution)
    text = analyze.call_args.kwargs['evidence_text']
    assert text == evidence_service.format_for_prompt(await build_evidence(execution, summary))
    assert '服务端指标' in text and '历史对比' in text
    assert execution.ai_analysis.requirements_verdict == {'verdict': 'fail', 'passed': 1, 'failed': 2, 'missing': 0}


def test_analysis_prompt_includes_evidence_only_when_given():
    from app.services.ai.prompts.test_analyzer import build_analysis_prompt
    plain = build_analysis_prompt({'total_requests': 1}, {}, 'baseline')
    assert '不得改判' not in plain
    with_evidence = build_analysis_prompt({'total_requests': 1}, {}, 'baseline', '## 性能需求\nR1 不达标')
    assert '不得改判需求是否达标' in with_evidence and 'R1 不达标' in with_evidence


async def _workflow_events(monkeypatch, items, lang=None):
    import json
    from app.api import plan_routes, workflow_routes
    from app.models.schemas import AIWorkflowRequest
    from app.services.ai.agents import workflow_agent

    class FakeAgent:
        def __init__(self, adapter, lang='zh-CN'):
            pass

        async def stream_from_doc(self, *args, **kwargs):
            for item in items:
                yield item
    monkeypatch.setattr(workflow_agent, 'WorkflowAgent', FakeAgent)
    monkeypatch.setattr(plan_routes.AIAdapterFactory, 'get_adapter', lambda model: object())
    response = await workflow_routes.ai_workflow_stream(AIWorkflowRequest(api_documentation='doc', testing_requirements='req',
                                                                 lang=lang))
    body = ''.join([chunk if isinstance(chunk, str) else chunk.decode() async for chunk in response.body_iterator])
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith('data: ')]


@pytest.mark.asyncio
async def test_workflow_stream_relays_each_stage_then_completes(monkeypatch):
    result = {'success': True, 'project_id': 'p1', 'test_plan_ids': ['plan1'], 'missing_endpoints': ['GET /x'],
              'diagnostic_summary': 'ok', 'requirements_draft': None}
    events = await _workflow_events(monkeypatch, [
        ('progress', {'step': 'drafting_requirements', 'message': '读取', 'progress': 10}),
        ('progress', {'step': 'writing_plans', 'message': '编写', 'progress': 30}),
        ('result', result),
    ])
    assert [e['step'] for e in events] == ['drafting_requirements', 'writing_plans', 'complete']
    assert events[-1]['project_id'] == 'p1' and events[-1]['missing_endpoints'] == ['GET /x']
    assert events[-1]['usage'] == {'calls': 0, 'input_tokens': 0, 'output_tokens': 0}


@pytest.mark.asyncio
async def test_workflow_failures_end_the_stream_with_an_error(monkeypatch):
    events = await _workflow_events(monkeypatch, [('result', {'success': False, 'error': 'No test plan was created'})])
    assert events[-1] == {'step': 'error', 'message': 'No test plan was created', 'progress': 100, 'error': True}
    too_large = {'success': False, 'error': 'big', 'error_code': 'document_too_large', 'tokens': 900, 'limit': 100}
    events = await _workflow_events(monkeypatch, [('result', too_large)], lang='en')
    assert events[-1]['step'] == 'error' and 'about 900 tokens' in events[-1]['message']


@pytest.mark.asyncio
async def test_analysis_crash_is_recorded_on_the_analysis_and_announced(monkeypatch, tmp_path):
    from app.services import post_run
    from app.models.schemas import TestExecutionStatus
    from app.services.execution_lifecycle import execution_lifecycle
    monkeypatch.setattr(post_run, 'TestAnalyzer', lambda **kwargs: SimpleNamespace(
        analyze=AsyncMock(side_effect=TimeoutError('model timed out'))))
    monkeypatch.setattr(post_run, 'analysis_evidence', AsyncMock(return_value=('', None, [])))
    emit = AsyncMock()
    monkeypatch.setattr(execution_lifecycle, 'emit', emit)
    execution = SimpleNamespace(id='crash', project_id='p', status=TestExecutionStatus.COMPLETED,
        summary=SimpleNamespace(model_dump=lambda: {'total_requests': 10}), test_plan_id='plan',
        report_dir=str(tmp_path), error_message=None, log_path=None, report_status='running', report_error=None, context_snapshot={})
    await post_run.finish_run(execution)
    assert execution.report_status == 'running' and execution.report_error is None
    assert execution.ai_analysis.analysis_status == 'failed'
    assert 'model timed out' in execution.ai_analysis.overall_assessment
    emit.assert_awaited_once_with('analysis_completed', execution)


@pytest.mark.asyncio
async def test_the_editor_reads_a_plan_as_a_tree(monkeypatch, tmp_path):
    from app.api import plan_routes
    from app.models.schemas import TestConfig, TestPlanInfo
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text('<jmeterTestPlan><hashTree><TestPlan testclass="TestPlan" testname="P"/><hashTree/></hashTree></jmeterTestPlan>',
                   encoding='utf-8')
    plan = TestPlanInfo(id='abcd1234', project_id='default', name='P', jmx_path=str(jmx),
                        created_at=datetime.now(), test_config=TestConfig(test_type='baseline'), endpoints_count=0)
    monkeypatch.setitem(plan_routes.store.test_plans, plan.id, plan)
    assert (await plan_routes.parse_test_plan(plan.id))['testname'] == 'P'
    with pytest.raises(HTTPException) as missing:
        await plan_routes.parse_test_plan('nope')
    assert missing.value.status_code == 404
