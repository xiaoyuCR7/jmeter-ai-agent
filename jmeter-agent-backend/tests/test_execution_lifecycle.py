"""Lifecycle regressions. All files/SQLite state live under pytest temporary paths."""
import asyncio
import hashlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.models import db
from app.models.schemas import TestConfig as Config, TestExecutionInfo as Execution, TestExecutionStatus as Status
from app.services.db_store import DBStore
from app.services.storage import store


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services.jmeter import executor as executor_module
    import app.services.execution_lifecycle as lifecycle_module
    def forbid_real_executor(*args, **kwargs):
        raise AssertionError('Tests must supply a fake executor; real JMeter is forbidden')
    monkeypatch.setattr(executor_module, 'get_executor', forbid_real_executor)
    monkeypatch.setattr(executor_module.JMeterExecutor, '_start_process', forbid_real_executor)
    monkeypatch.setattr(executor_module.subprocess, 'Popen', forbid_real_executor)
    monkeypatch.setattr(lifecycle_module, 'get_executor', forbid_real_executor)
    # The sample keeps a JSR223 script to prove byte-for-byte snapshots; the script gate has its own tests.
    monkeypatch.setattr(lifecycle_module, 'scan_scripts', lambda content, base_dir=None: [])
    engine = create_async_engine('sqlite+aiosqlite:///' + str(tmp_path / 'state.db'))
    monkeypatch.setattr(db, '_engine', engine)
    monkeypatch.setattr(db, '_async_session_factory', async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, 'TEST_PLANS_DIR_DEFAULT', str(tmp_path / 'plans'))
    monkeypatch.setattr(settings, 'REPORTS_DIR_DEFAULT', str(tmp_path / 'reports'))
    monkeypatch.setattr('app.core.config.load_paths_config', lambda: {})
    for attr in ('_projects', '_test_plans', '_executions'):
        monkeypatch.setattr(store, attr, {})
    await db.init_db()
    path = tmp_path / 'plans' / 'sample.jmx'
    path.parent.mkdir()
    path.write_bytes(b'<?xml version="1.0"?><jmeterTestPlan><hashTree><JSR223Sampler><stringProp name="script"><![CDATA[println("keep me")]]></stringProp></JSR223Sampler><hashTree/></hashTree></jmeterTestPlan>')
    yield SimpleNamespace(path=path, root=tmp_path, db=DBStore())
    await engine.dispose()


def service():
    import app.services.execution_lifecycle as module
    return module.ExecutionLifecycle(), module


@pytest.mark.asyncio
async def test_execution_lifecycle_can_restart_after_clean_shutdown(env):
    lifecycle, _ = service()
    await lifecycle.shutdown()

    lifecycle.start()
    prepared = await lifecycle.prepare(str(env.path), 'after-restart')

    assert prepared.status == Status.PENDING
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_revoked_execution_still_records_owned_process_termination(env, monkeypatch):
    from fastapi import HTTPException
    lifecycle, module = service()
    prepared = await lifecycle.prepare(str(env.path), 'revoked-finish')
    persist = module.persist_execution
    async def revoked_after_process(execution, **kwargs):
        if execution.status == Status.COMPLETED:
            raise HTTPException(403, 'User revoked after process termination')
        await persist(execution, **kwargs)
    monkeypatch.setattr(module, 'persist_execution', revoked_after_process)
    executor = SimpleNamespace(execute=AsyncMock(return_value=Execution(
        id=prepared.id, test_plan_id=prepared.test_plan_id, status=Status.COMPLETED,
        jmx_path=prepared.jmx_path, end_time=datetime.now())))
    with pytest.raises(HTTPException):
        await lifecycle.run(prepared.id, executor=executor)
    row = await env.db.get_execution(prepared.id)
    assert row['status'] == 'completed' and row['end_time']
    assert row['ai_analysis_data'] is None
    assert row['summary_data'] is None
    assert not lifecycle._tasks
    with pytest.raises(RuntimeError, match='not owned'):
        await lifecycle._persist_owned_state(prepared)


@pytest.mark.asyncio
async def test_submitted_task_failing_before_launch_does_not_remain_pending(env, monkeypatch):
    lifecycle, module = service()
    def unavailable():
        raise RuntimeError('JMeter unavailable')
    monkeypatch.setattr(module, 'get_executor', unavailable)
    prepared = await lifecycle.submit(str(env.path), 'failed-before-run')
    task = lifecycle._tasks[prepared.id]
    await asyncio.gather(task, return_exceptions=True)
    assert (await env.db.get_execution(prepared.id))['status'] == 'failed'
    assert not lifecycle._prepared and not lifecycle._tasks


@pytest.mark.asyncio
async def test_snapshot_registered_before_launch_and_round_trips(env, monkeypatch):
    lifecycle, module = service()
    original = env.path.read_bytes()
    calls = []
    async def execute(path, execution_id, progress_callback=None, **kwargs):
        record = await env.db.get_execution(execution_id)
        assert record['status'] == 'running'
        assert store.get_execution(execution_id).status == Status.RUNNING
        assert record['source_sha256'] == hashlib.sha256(original).hexdigest()
        assert Path(path).read_bytes() == original
        assert kwargs['working_directory'] == str(env.path.parent.resolve())
        assert await env.db.get_test_plan(record['test_plan_id'])
        env.path.write_text('changed later')
        calls.append(path)
        return Execution(id=execution_id, test_plan_id='', status=Status.FAILED,
                         jmx_path=path, end_time=datetime.now(), error_message='process failed',
                         resource_snapshot_pre={'cpu': 2}, resource_snapshot_post={'cpu': 4})
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    result = await lifecycle.execute(str(env.path), 'run-one')
    row = await env.db.get_execution('run-one')
    assert row['status'] == 'failed' and row['error_message'] == 'process failed'
    # The lifecycle samples the machine itself; what an executor claims is not used.
    assert row['end_time'] and row['resource_snapshot_post']['cpu_percent'] == 5.0
    assert Path(calls[0]).read_bytes() == original
    assert result.test_plan_id


@pytest.mark.asyncio
async def test_execution_context_is_captured_once_and_persisted(env):
    lifecycle, _ = service()
    prepared = await lifecycle.prepare(str(env.path), 'context-run')
    row = await env.db.get_execution(prepared.id)
    assert row['context_snapshot']['project_id'] == prepared.project_id
    assert len(row['context_snapshot']['environment_fingerprint']) == 64
    assert row['context_snapshot']['test_config']['concurrent_users'] >= 1
    before = row['context_snapshot']
    store.get_project(prepared.project_id).environment.base_url = 'http://different.invalid'
    assert (await env.db.get_execution(prepared.id))['context_snapshot'] == before
    store.executions.clear()
    await store.sync_from_dbstore()
    assert store.get_execution(prepared.id).context_snapshot == before


@pytest.mark.asyncio
async def test_failed_termination_is_not_persisted_as_terminal(env, monkeypatch):
    lifecycle, module = service()
    stuck = set()
    fake = SimpleNamespace(owns=stuck.__contains__, cleanup_failed=stuck.__contains__)
    async def execute(path, execution_id, **kwargs):
        stuck.add(execution_id)
        return Execution(id=execution_id, test_plan_id='', jmx_path=path, status=Status.FAILED,
                         error_message='termination failed')
    fake.execute = execute
    result = await lifecycle.execute(str(env.path), 'owned-after-timeout', executor=fake)
    assert result.status == Status.RUNNING and result.end_time is None
    row = await env.db.get_execution(result.id)
    assert row['status'] == 'running' and row['error_message']


@pytest.mark.asyncio
async def test_prepare_refuses_existing_run_and_unsafe_identifiers(env):
    lifecycle, _ = service()
    for identifier in ('../escape', 'CON', 'nul.txt', 'x:stream', 'bad/name', 'tail.', 'bad\\name'):
        with pytest.raises(ValueError):
            await lifecycle.prepare(str(env.path), identifier)
    first = await lifecycle.prepare(str(env.path), 'unique')
    with pytest.raises((ValueError, FileExistsError)):
        await lifecycle.prepare(str(env.path), 'unique')
    store.executions.clear()
    with pytest.raises((ValueError, FileExistsError)):
        await lifecycle.prepare(str(env.path), 'unique')
    assert Path(first.jmx_path).read_bytes() == env.path.read_bytes()


@pytest.mark.asyncio
async def test_path_outside_allowed_roots_is_rejected(env):
    lifecycle, _ = service()
    outside = env.root / 'secret.jmx'
    outside.write_text('<jmeterTestPlan/>')
    with pytest.raises(ValueError):
        await lifecycle.prepare(str(outside), 'outside')


@pytest.mark.asyncio
async def test_database_failure_does_not_launch_or_publish_execution(env, monkeypatch):
    lifecycle, module = service()
    fake = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(module, 'get_executor', lambda: fake)
    monkeypatch.setattr(module.db_store, 'create_execution', AsyncMock(side_effect=RuntimeError('DB unavailable')))
    with pytest.raises(RuntimeError, match='DB unavailable'):
        await lifecycle.execute(str(env.path), 'db-down')
    fake.execute.assert_not_awaited()
    assert store.get_execution('db-down') is None


@pytest.mark.asyncio
async def test_reporting_failure_does_not_rewrite_process_outcome(env, monkeypatch):
    lifecycle, module = service()
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.COMPLETED,
                         jmx_path=path, end_time=datetime.now())
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    hook = AsyncMock(side_effect=ValueError('analysis unavailable'))
    result = await lifecycle.execute(str(env.path), 'report-failed', postprocess=hook)
    assert result.status == Status.COMPLETED
    assert result.report_status == 'failed' and 'analysis unavailable' in result.report_error
    assert (await env.db.get_execution(result.id))['report_status'] == 'failed'
    hook.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_queued_and_running_awaits_cleanup(env, monkeypatch):
    lifecycle, module = service()
    started, cleaned = asyncio.Event(), asyncio.Event()
    async def execute(path, execution_id, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    queued = await lifecycle.prepare(str(env.path), 'queued')
    assert await lifecycle.cancel(queued.id)
    assert (await env.db.get_execution(queued.id))['status'] == 'cancelled'
    running = await lifecycle.submit(str(env.path), 'running')
    await started.wait()
    assert await lifecycle.cancel(running.id)
    assert cleaned.is_set()
    assert (await env.db.get_execution(running.id))['status'] == 'cancelled'
    assert not lifecycle._tasks


@pytest.mark.asyncio
async def test_shutdown_cancels_owned_tasks(env, monkeypatch):
    lifecycle, module = service()
    started = asyncio.Event()
    async def execute(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    result = await lifecycle.submit(str(env.path), 'shutdown')
    await started.wait()
    await lifecycle.shutdown()
    assert (await env.db.get_execution(result.id))['status'] == 'cancelled'
    assert not lifecycle._tasks


@pytest.mark.asyncio
async def test_restart_restores_full_plan_environment_and_execution_fields(env):
    from app.models.schemas import ProjectInfo, ProjectEnvironments, EnvironmentConfig, TestPlanInfo
    from app.services.execution_lifecycle import persist_project, persist_execution
    lifecycle, _ = service()
    project = ProjectInfo(id='multi-env', name='Environments', environments=ProjectEnvironments(
        environments=[EnvironmentConfig(id='staging', name='Staging', base_url='https://invalid.test')], active_id='staging'))
    await persist_project(project)
    await lifecycle.register_plan(TestPlanInfo(id='iterations', project_id=project.id, name='Loop',
        jmx_path=str(env.path), created_at=datetime.now(), endpoints_count=1,
        test_config=Config(test_type='stress', iterations=9, step_users=7, stability_hours=2.5)))
    execution = await lifecycle.prepare(str(env.path), 'restore', test_plan_id='iterations')
    execution.status, execution.report_status = Status.FAILED, 'failed'
    execution.error_message, execution.report_error = 'process', 'report'
    execution.end_time = datetime.now()
    execution.resource_snapshot_post = {'cpu': 1}
    await persist_execution(execution)
    store.projects.clear(); store.test_plans.clear(); store.executions.clear()
    await store.sync_from_dbstore()
    assert store.get_project(project.id).environments.active_id == 'staging'
    assert store.get_test_plan('iterations').test_config.iterations == 9
    assert store.get_test_plan('iterations').test_config.step_users == 7
    restored = store.get_execution('restore')
    assert restored.source_sha256 == execution.source_sha256
    assert restored.report_error == 'report' and restored.error_message == 'process'
    assert restored.resource_snapshot_post == {'cpu': 1}


@pytest.mark.asyncio
async def test_cancel_does_not_claim_success_when_process_termination_fails(env, monkeypatch):
    lifecycle, module = service()
    execution = await lifecycle.prepare(str(env.path), 'kill-fails')
    from app.services.execution_lifecycle import persist_execution
    execution.status = Status.RUNNING
    await persist_execution(execution)
    fake = SimpleNamespace(owns=lambda execution_id: execution_id == execution.id,
                           cancel=AsyncMock(return_value=False))
    monkeypatch.setattr(module, 'get_executor', lambda: fake)
    assert await lifecycle.cancel(execution.id) is False
    assert (await env.db.get_execution(execution.id))['status'] == 'running'


@pytest.mark.asyncio
async def test_agent_created_plan_is_immediately_registered(env):
    from app.services.ai.agent.tools.jmx import create_jmx
    result = await create_jmx('Agent-created', [{'name': 'Ping', 'method': 'GET', 'path': '/'}],
                              'https://invalid.test')
    assert result.get('test_plan_id')
    assert store.get_test_plan(result['test_plan_id'])
    assert await env.db.get_test_plan(result['test_plan_id'])


@pytest.mark.asyncio
async def test_http_and_agent_use_same_lifecycle(env, monkeypatch):
    from app.api import execution_routes
    from app.services.ai.agent.tools import jmeter
    from fastapi import BackgroundTasks
    lifecycle, module = service()
    plan = await lifecycle.register_path(str(env.path))
    marker = Execution(id='shared', test_plan_id=plan.id, status=Status.COMPLETED,
                       jmx_path=str(env.path))
    fake = SimpleNamespace(submit=AsyncMock(return_value=marker), execute=AsyncMock(return_value=marker))
    monkeypatch.setattr(module, 'execution_lifecycle', fake)
    # Module imports may hold the singleton too.
    monkeypatch.setattr(execution_routes, 'execution_lifecycle', fake, raising=False)
    monkeypatch.setattr(jmeter, 'execution_lifecycle', fake, raising=False)
    response = await execution_routes.execute_test_plan(plan.id, BackgroundTasks(), ai_model=None)
    assert response.id == 'shared'
    fake.submit.assert_awaited_once()
    response = await jmeter.start_test(str(env.path), skip_resource_check=True)
    assert response['execution_id'] == 'shared'
    assert fake.submit.await_count == 2


@pytest.mark.asyncio
async def test_common_report_parse_failure_is_persisted_without_fake_process_failure(env, monkeypatch):
    lifecycle, module = service()
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.COMPLETED, jmx_path=path)
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    result = await lifecycle.execute(str(env.path), 'no-jtl')
    assert result.status == Status.COMPLETED
    assert result.report_status == 'failed' and result.report_error
    assert (await env.db.get_execution(result.id))['report_status'] == 'failed'


@pytest.mark.asyncio
async def test_imported_plans_register_without_overwriting(env):
    from app.services.ai.agent.tools.jmx import import_jmx
    await service()[0].register_path(str(env.path))
    imported = await import_jmx(str(env.path), target_name='Imported')
    assert imported.get('test_plan_id')
    assert await env.db.get_test_plan(imported['test_plan_id'])
    target = Path(imported['jmx_path'])
    original = target.read_bytes()
    again = await import_jmx(str(env.path), target_name='Imported')
    assert again.get('error')
    assert target.read_bytes() == original


@pytest.mark.asyncio
async def test_resource_wait_is_registered_and_cancellable(env, monkeypatch):
    lifecycle, module = service()
    waiting = asyncio.Event()
    async def hold():
        waiting.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'get_scheduler', lambda: SimpleNamespace(hold_until_ready=hold,
                                                                         note_run_finished=lambda: None))
    fake = SimpleNamespace(execute=AsyncMock())
    execution = await lifecycle.submit(str(env.path), 'resource-wait', executor=fake, wait_for_resources=True)
    await waiting.wait()
    assert await env.db.get_execution(execution.id)
    assert await lifecycle.cancel('resource-wait')
    assert (await env.db.get_execution('resource-wait'))['status'] == 'cancelled'
    fake.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_machine_too_busy_cancels_an_unattended_run_and_says_why(env, monkeypatch):
    lifecycle, module = service()
    async def hold():
        return 'System overloaded: CPU critically high: 99.0%'
    monkeypatch.setattr(module, 'get_scheduler', lambda: SimpleNamespace(hold_until_ready=hold,
                                                                         note_run_finished=lambda: None))
    fake = SimpleNamespace(execute=AsyncMock())
    result = await lifecycle.execute(str(env.path), 'too-busy', executor=fake, wait_for_resources=True)
    assert result.status == Status.CANCELLED and 'overloaded' in result.error_message
    fake.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_the_user_started_is_never_held(env, monkeypatch):
    lifecycle, module = service()
    monkeypatch.setattr(module, 'get_scheduler', lambda: SimpleNamespace(
        hold_until_ready=lambda: pytest.fail('must not wait'), note_run_finished=lambda: None))
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.FAILED, jmx_path=path)
    result = await lifecycle.execute(str(env.path), 'by-hand', executor=SimpleNamespace(execute=execute))
    assert result.status == Status.FAILED
    # Recorded for the report all the same.
    assert result.resource_snapshot_pre['cpu_percent'] == 5.0


@pytest.mark.asyncio
async def test_every_run_records_the_load_generator_during_the_run(env, monkeypatch):
    from app.services.jmeter import load_generator
    lifecycle, module = service()
    readings = iter([10.0, 95.0, 96.0, 97.0])
    monkeypatch.setattr(load_generator, 'read', lambda: {
        'cpu_percent': next(readings, 97.0), 'memory_percent': 40.0, 'memory_used_gb': 1, 'memory_total_gb': 8,
        'timestamp': 0.0})
    real = load_generator.Sampler
    monkeypatch.setattr(module.load_generator, 'Sampler', lambda: real(interval=0.01))
    async def execute(path, execution_id, **kwargs):
        await asyncio.sleep(0.3)
        return Execution(id=execution_id, test_plan_id='', status=Status.FAILED, jmx_path=path)
    result = await lifecycle.execute(str(env.path), 'sampled', executor=SimpleNamespace(execute=execute))
    assert result.resource_snapshot_pre['cpu_percent'] == 10.0
    during = result.resource_snapshot_post['during']
    assert during['cpu_peak'] == 97.0 and during['samples'] >= 3 and during['saturated'] is True
    stored = await env.db.get_execution('sampled')
    assert stored['resource_snapshot_post']['during']['saturated'] is True


@pytest.mark.asyncio
async def test_legacy_database_migration_is_idempotent_and_preserves_rows(env):
    lifecycle, _ = service()
    execution = await lifecycle.prepare(str(env.path), 'legacy')
    async with db.get_engine().begin() as conn:
        for name in ('summary_data', 'source_jmx_path', 'source_sha256', 'report_status', 'report_error'):
            await conn.exec_driver_sql(f'ALTER TABLE executions DROP COLUMN {name}')
        await conn.exec_driver_sql('ALTER TABLE projects DROP COLUMN environments_data')
    await db.init_db()
    await db.init_db()
    row = await env.db.get_execution(execution.id)
    assert row['id'] == execution.id and row['report_status'] == 'pending'
    assert await env.db.get_test_plan(execution.test_plan_id)


@pytest.mark.asyncio
async def test_cancelled_before_start_report_is_readable(env):
    from app.api import execution_routes
    lifecycle, _ = service()
    execution = await lifecycle.prepare(str(env.path), 'early-cancel')
    await lifecycle.cancel(execution.id)
    report = await execution_routes.get_report(execution.id)
    assert report.status == 'cancelled' and report.duration_seconds == 0


@pytest.mark.asyncio
async def test_shutdown_marks_prepared_unstarted_execution_cancelled(env):
    lifecycle, _ = service()
    execution = await lifecycle.prepare(str(env.path), 'prepared-stop')
    await lifecycle.shutdown()
    assert (await env.db.get_execution(execution.id))['status'] == 'cancelled'


@pytest.mark.asyncio
async def test_postprocess_cancel_keeps_process_status_and_marks_reporting_cancelled(env, monkeypatch):
    lifecycle, module = service()
    entered = asyncio.Event()
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.COMPLETED, jmx_path=path)
    async def hook(execution):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    execution = await lifecycle.submit(str(env.path), 'post-cancel', postprocess=hook)
    await entered.wait()
    await lifecycle.shutdown()
    row = await env.db.get_execution(execution.id)
    assert row['status'] == 'completed' and row['report_status'] == 'cancelled'


def _record_events(lifecycle):
    seen = []
    for event in ('started', 'finished'):
        async def listener(execution, event=event):
            seen.append((event, execution.status.value, execution.summary is not None))
        lifecycle.on(event, listener)
    return seen


@pytest.mark.asyncio
async def test_listeners_hear_start_and_finish_once_before_postprocessing(env, monkeypatch):
    lifecycle, module = service()
    seen = _record_events(lifecycle)
    async def broken(execution):
        raise RuntimeError('listener bug')
    lifecycle.on('finished', broken)
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.COMPLETED,
                         jmx_path=path, end_time=datetime.now())
    async def postprocess(execution):
        seen.append(('postprocess',))
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    result = await lifecycle.execute(str(env.path), 'events-ok', postprocess=postprocess)
    assert result.status == Status.COMPLETED  # a failing listener cannot fail the run
    assert seen == [('started', 'running', False), ('finished', 'completed', False), ('postprocess',)]


@pytest.mark.asyncio
async def test_runs_cancelled_before_launch_or_failing_still_finish(env, monkeypatch):
    lifecycle, module = service()
    seen = _record_events(lifecycle)
    async def not_ready(execution):
        execution.status = Status.CANCELLED
    await lifecycle.execute(str(env.path), 'events-cancelled', before_execute=not_ready)
    async def crash(path, execution_id, **kwargs):
        raise RuntimeError('JMeter crashed')
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=crash))
    with pytest.raises(RuntimeError):
        await lifecycle.execute(str(env.path), 'events-failed')
    assert seen == [('finished', 'cancelled', False), ('started', 'running', False), ('finished', 'failed', False)]


@pytest.mark.asyncio
async def test_cancelling_during_postprocessing_does_not_finish_twice(env, monkeypatch):
    lifecycle, module = service()
    seen = _record_events(lifecycle)
    entered = asyncio.Event()
    async def execute(path, execution_id, **kwargs):
        return Execution(id=execution_id, test_plan_id='', status=Status.COMPLETED, jmx_path=path)
    async def hook(execution):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    await lifecycle.submit(str(env.path), 'events-post-cancel', postprocess=hook)
    await entered.wait()
    await lifecycle.shutdown()
    assert [e for e in seen if e[0] == 'finished'] == [('finished', 'completed', False)]


@pytest.mark.asyncio
async def test_cancel_endpoint_path_emits_cancelled(env, monkeypatch):
    lifecycle, module = service()
    seen = _record_events(lifecycle)
    started = asyncio.Event()
    async def execute(path, execution_id, **kwargs):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'get_executor', lambda: SimpleNamespace(execute=execute))
    execution = await lifecycle.submit(str(env.path), 'events-user-cancel')
    await started.wait()
    assert await lifecycle.cancel(execution.id)
    assert seen == [('started', 'running', False), ('finished', 'cancelled', False)]


@pytest.mark.asyncio
async def test_local_runs_with_scripts_need_explicit_approval(env, monkeypatch):
    from app.core.config import settings
    from app.services.jmeter import script_risk
    lifecycle, module = service()
    monkeypatch.setattr(module, 'scan_scripts', script_risk.scan)
    monkeypatch.setattr(settings, 'JMETER_EXECUTION_MODE', 'local')
    with pytest.raises(script_risk.ScriptApprovalRequired) as refused:
        await lifecycle.prepare(str(env.path), 'scripts-refused')
    assert refused.value.findings == [{'name': 'JSR223Sampler', 'kind': 'JSR223Sampler'}]
    assert store.get_execution('scripts-refused') is None
    assert not (env.root / 'reports' / 'scripts-refused').exists()  # nothing created before approval
    # The approval covers these bytes only: an edited plan is asked about again.
    with pytest.raises(script_risk.ScriptApprovalRequired):
        await lifecycle.prepare(str(env.path), 'scripts-stale', approved_sha256='0' * 64)
    assert (await lifecycle.prepare(str(env.path), 'scripts-approved',
                                    approved_sha256=refused.value.sha256)).status == Status.PENDING
    monkeypatch.setattr(settings, 'JMETER_EXECUTION_MODE', 'container')
    assert (await lifecycle.prepare(str(env.path), 'scripts-in-container')).status == Status.PENDING
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_every_finished_run_reaches_the_shared_post_run_step(env):
    lifecycle, _ = service()
    from app.models.schemas import ReportAnalysis
    seen = []
    async def finish(execution, ai_model):
        seen.append((execution.id, ai_model))
        execution.ai_analysis = ReportAnalysis(overall_assessment='written here', conclusion='done')
    lifecycle.set_post_run(finish)
    prepared = await lifecycle.prepare(str(env.path), 'post-run')
    executor = SimpleNamespace(execute=AsyncMock(return_value=Execution(
        id=prepared.id, test_plan_id=prepared.test_plan_id, status=Status.COMPLETED,
        jmx_path=prepared.jmx_path, end_time=datetime.now())))
    await lifecycle.run(prepared.id, executor=executor, ai_model='chosen-model')
    assert seen == [('post-run', 'chosen-model')]
    row = await env.db.get_execution('post-run')
    assert row['ai_analysis_data']['overall_assessment'] == 'written here'


@pytest.mark.asyncio
async def test_a_broken_post_run_step_does_not_fail_the_run(env):
    lifecycle, _ = service()
    lifecycle.set_post_run(AsyncMock(side_effect=OSError('disk full')))
    prepared = await lifecycle.prepare(str(env.path), 'post-run-broken')
    executor = SimpleNamespace(execute=AsyncMock(return_value=Execution(
        id=prepared.id, test_plan_id=prepared.test_plan_id, status=Status.COMPLETED,
        jmx_path=prepared.jmx_path, end_time=datetime.now())))
    result = await lifecycle.run(prepared.id, executor=executor)
    assert result.status == Status.COMPLETED and result.report_status == 'failed' and 'disk full' in result.report_error


@pytest.mark.asyncio
async def test_a_failed_postprocess_still_gets_the_post_run_step(env):
    lifecycle, _ = service()
    post_run = AsyncMock()
    lifecycle.set_post_run(post_run)
    prepared = await lifecycle.prepare(str(env.path), 'post-run-after-failure')
    executor = SimpleNamespace(execute=AsyncMock(return_value=Execution(
        id=prepared.id, test_plan_id=prepared.test_plan_id, status=Status.COMPLETED,
        jmx_path=prepared.jmx_path, end_time=datetime.now())))
    result = await lifecycle.run(prepared.id, executor=executor,
                                 postprocess=AsyncMock(side_effect=ValueError('requirements unreadable')))
    post_run.assert_awaited_once()
    assert result.report_status == 'failed' and result.report_error == 'requirements unreadable'


class BlockingExecutor:
    """Runs until cancelled, like JMeter with no end in sight."""
    def __init__(self):
        self._running_processes, self.started = {}, asyncio.Event()

    async def execute(self, jmx_path, execution_id, **kwargs):
        self._running_processes[execution_id] = {'task': asyncio.current_task()}
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            self._running_processes.pop(execution_id, None)

    def owns(self, execution_id):
        return execution_id in self._running_processes

    async def cancel(self, execution_id):
        task = self._running_processes[execution_id]['task']
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True


@pytest.mark.asyncio
async def test_a_run_stopped_by_the_guard_says_why(env):
    lifecycle, _ = service()
    executor = BlockingExecutor()
    execution = await lifecycle.submit(str(env.path), 'guarded', executor=executor)
    await executor.started.wait()
    await lifecycle._guard_stop(execution.id, '运行守护停止了这次运行')
    finished = await lifecycle.wait(execution.id)
    assert finished.status == Status.CANCELLED and finished.error_message == '运行守护停止了这次运行'
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_prepare_records_the_edited_jmx_load(env):
    from app.models.schemas import TestPlanInfo
    env.path.write_text(
        '<?xml version="1.0"?><jmeterTestPlan><hashTree>'
        '<ThreadGroup testname="g" enabled="true">'
        '<stringProp name="ThreadGroup.num_threads">1</stringProp>'
        '<stringProp name="ThreadGroup.ramp_time">0</stringProp>'
        '<boolProp name="ThreadGroup.scheduler">false</boolProp>'
        '<stringProp name="ThreadGroup.duration">300</stringProp>'
        '<elementProp name="ThreadGroup.main_controller" elementType="LoopController">'
        '<boolProp name="LoopController.continue_forever">false</boolProp>'
        '<stringProp name="LoopController.loops">1</stringProp>'
        '</elementProp></ThreadGroup><hashTree/></hashTree></jmeterTestPlan>', encoding='utf-8')
    lifecycle, _ = service()
    await lifecycle.register_plan(TestPlanInfo(
        id='editedplan', project_id='default', name='Edited', jmx_path=str(env.path),
        created_at=datetime.now(), endpoints_count=1,
        test_config=Config(test_type='baseline', concurrent_users=10, duration_seconds=300, ramp_up_seconds=60)))
    prepared = await lifecycle.prepare(str(env.path), 'edited', test_plan_id='editedplan')
    config = prepared.context_snapshot['test_config']
    assert config['concurrent_users'] == 1 and config['iterations'] == 1 and config['duration_seconds'] == 0
    assert store.get_test_plan('editedplan').test_config.concurrent_users == 10
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_run_can_use_another_thread_count_without_changing_the_plan(env):
    lifecycle, _ = service()
    env.path.write_bytes(b'<?xml version="1.0"?><jmeterTestPlan><hashTree><ThreadGroup testname="g">'
                         b'<stringProp name="ThreadGroup.num_threads">10</stringProp></ThreadGroup><hashTree/>'
                         b'</hashTree></jmeterTestPlan>')
    original = env.path.read_bytes()
    prepared = await lifecycle.prepare(str(env.path), 'scaled', threads=40, purpose={'kind': 'verification'})
    assert b'>40<' in Path(prepared.jmx_path).read_bytes() and env.path.read_bytes() == original
    assert prepared.context_snapshot['test_config']['concurrent_users'] == 40
    assert prepared.context_snapshot['purpose'] == {'kind': 'verification'}
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_run_left_running_by_a_killed_backend_is_closed_at_startup(env, monkeypatch):
    lifecycle, module = service()
    left = await lifecycle.prepare(str(env.path), 'left-running')
    left.status, left.start_time = Status.RUNNING, datetime.now()
    await module.persist_execution(left)
    done = await lifecycle.prepare(str(env.path), 'already-done')
    done.status = Status.COMPLETED
    await module.persist_execution(done)
    stopped = []
    monkeypatch.setattr(module, 'stop_recorded_process', lambda report_dir: stopped.append(report_dir) or True)

    restarted, _ = service()  # A new backend owns none of these runs.
    assert await restarted.recover_abandoned() == 1

    row = await env.db.get_execution('left-running')
    assert (row['status'], row['report_status']) == ('failed', 'skipped')
    assert row['end_time'] and 'cut off' in row['error_message'] or '中断' in row['error_message']
    assert stopped == [left.report_dir]
    assert (await env.db.get_execution('already-done'))['status'] == 'completed'
    assert await restarted.recover_abandoned() == 0


@pytest.mark.asyncio
async def test_a_second_run_waits_its_turn_as_pending(env, monkeypatch):
    from app.core.config import settings
    from app.services.jmeter import executor as executor_module
    monkeypatch.setattr(settings, 'RESOURCE_MAX_CONCURRENT_TESTS', 1)
    monkeypatch.setattr(executor_module, '_jmeter_slots', None)
    lifecycle, _ = service()
    release, launched = asyncio.Event(), []

    async def execute(jmx_path, execution_id, **kwargs):
        launched.append(execution_id)
        await release.wait()
        return Execution(id=execution_id, test_plan_id='', status=Status.FAILED, jmx_path=jmx_path,
                         error_message='stub', end_time=datetime.now())
    executor = SimpleNamespace(execute=execute)
    first = await lifecycle.submit(str(env.path), 'first', executor=executor)
    second = await lifecycle.submit(str(env.path), 'second', executor=executor)
    for _ in range(200):
        if launched:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert launched == ['first']
    waiting = store.get_execution('second')
    assert waiting.status == Status.PENDING and waiting.start_time is None  # In line: its clock has not started.
    release.set()
    await lifecycle.wait(first.id)
    await lifecycle.wait(second.id)
    assert launched == ['first', 'second']
    await lifecycle.shutdown()


@pytest.mark.asyncio
async def test_a_queued_run_can_be_cancelled_and_frees_nothing_it_never_held(env, monkeypatch):
    from app.core.config import settings
    from app.services.jmeter import executor as executor_module
    monkeypatch.setattr(settings, 'RESOURCE_MAX_CONCURRENT_TESTS', 1)
    monkeypatch.setattr(executor_module, '_jmeter_slots', None)
    lifecycle, _ = service()
    release, launched = asyncio.Event(), []

    async def execute(jmx_path, execution_id, **kwargs):
        launched.append(execution_id)
        await release.wait()
        return Execution(id=execution_id, test_plan_id='', status=Status.FAILED, jmx_path=jmx_path,
                         error_message='stub', end_time=datetime.now())
    executor = SimpleNamespace(execute=execute)
    await lifecycle.submit(str(env.path), 'holder', executor=executor)
    await lifecycle.submit(str(env.path), 'queued', executor=executor)
    await asyncio.sleep(0.1)
    assert await lifecycle.cancel('queued')
    assert store.get_execution('queued').status == Status.CANCELLED
    third = await lifecycle.submit(str(env.path), 'third', executor=executor)
    release.set()
    await lifecycle.wait('holder')
    await lifecycle.wait(third.id)
    assert launched == ['holder', 'third']
    await lifecycle.shutdown()
