"""Agent and MCP tools that change or list plans, and the document workflow's plan saving."""
import asyncio
import time

import pytest
import pytest_asyncio

from app.services.ai.agent.tools import jmx as jmx_tools


@pytest_asyncio.fixture(autouse=True)
async def app_data(tmp_path, monkeypatch):
    """A database and folders of the test's own."""
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.core.config import settings
    from app.models import db
    from app.services.storage import store
    engine = create_async_engine('sqlite+aiosqlite:///' + str(tmp_path / 'state.db'))
    monkeypatch.setattr(db, '_engine', engine)
    monkeypatch.setattr(db, '_async_session_factory', async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, 'TEST_PLANS_DIR_DEFAULT', str(tmp_path / 'plans'))
    monkeypatch.setattr(settings, 'REPORTS_DIR_DEFAULT', str(tmp_path / 'reports'))
    monkeypatch.setattr('app.core.config.load_paths_config', lambda: {})
    for key in ('_projects', '_test_plans', '_executions'):
        monkeypatch.setattr(store, key, {})
    await db.init_db()
    yield
    await engine.dispose()


ENDPOINT = {'name': 'List users', 'method': 'GET', 'path': '/users'}


async def _plan(name='Users'):
    created = await jmx_tools.create_jmx(name, [ENDPOINT], 'http://127.0.0.1:9', concurrent_users=5,
                                         duration_seconds=60)
    assert 'error' not in created, created
    return created


@pytest.mark.asyncio
async def test_a_changed_plan_keeps_its_saved_settings_in_step():
    from app.services.storage import store
    created = await _plan()
    result = await jmx_tools.update_jmx(created['jmx_path'], concurrent_users=40, duration_seconds=120)
    assert result['updated'] and result['applied'] == {'concurrent_users': 40, 'duration_seconds': 120}
    config = store.get_test_plan(created['test_plan_id']).test_config
    assert (config.concurrent_users, config.duration_seconds) == (40, 120)


@pytest.mark.asyncio
async def test_a_change_that_breaks_the_plan_leaves_the_file_and_record_as_they_were(monkeypatch):
    from app.services.jmeter import jmx_lint
    from app.services.storage import store
    created = await _plan()
    before = open(created['jmx_path'], encoding='utf-8').read()
    refusal = [{'severity': 'error', 'code': 'jmeter_load', 'message': 'JMeter 无法加载：fixture'}]
    monkeypatch.setattr(jmx_lint, 'check', lambda content, expected=(): (refusal, refusal))
    result = await jmx_tools.update_jmx(created['jmx_path'], concurrent_users=40)
    assert 'fixture' in result['error']
    assert open(created['jmx_path'], encoding='utf-8').read() == before
    assert store.get_test_plan(created['test_plan_id']).test_config.concurrent_users == 5


@pytest.mark.asyncio
async def test_lists_show_only_what_the_app_has_with_ids_other_tools_take(tmp_path):
    import os
    from app.core.config import settings
    from app.services.ai.agent.tools import project as project_tools
    created = await _plan()
    # A folder left on disk without a project behind it is not a project.
    os.makedirs(os.path.join(settings.TEST_PLANS_DIR, 'leftover'), exist_ok=True)
    projects = (await project_tools.list_projects())['projects']
    assert 'leftover' not in {project['id'] for project in projects}
    assert (await project_tools.get_project_info('leftover'))['error']
    plans = (await jmx_tools.list_test_plans(project_id='default'))['test_plans']
    assert {'test_plan_id': created['test_plan_id'], 'name': 'Users', 'project_id': 'default',
            'jmx_path': created['jmx_path'], 'test_type': 'baseline'} in plans
    info = await project_tools.get_project_info('default')
    assert created['test_plan_id'] in {plan['test_plan_id'] for plan in info['test_plans']}


@pytest.mark.asyncio
async def test_save_plans_checks_plans_side_by_side_and_answers_in_order(monkeypatch):
    from app.services.ai.agents import workflow_agent
    from app.services.ai.agent.tools import project as project_tools
    running, peak = 0, 0

    async def create_jmx(test_name, **_):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.2)  # Stands in for JMeter loading the plan.
        running -= 1
        if test_name == 'bad':
            return {'error': 'refused'}
        return {'test_plan_id': f'id-{test_name}', 'test_name': test_name}

    async def create_project(**fields):
        return {'project_id': 'p1'}

    monkeypatch.setattr(jmx_tools, 'create_jmx', create_jmx)
    monkeypatch.setattr(project_tools, 'create_project', create_project)
    draft = workflow_agent._Draft()
    tool = workflow_agent.save_plans_tool(draft)
    plans = [{'test_name': name, 'endpoints': [ENDPOINT]} for name in ('a', 'bad', 'c', 'd', 'e', 'f')]
    started = time.monotonic()
    reply = await tool.handler(plans=plans, project={'name': 'Shop', 'base_url': 'http://127.0.0.1:9'})
    elapsed = time.monotonic() - started
    assert peak == workflow_agent.PARALLEL_PLAN_CHECKS
    assert elapsed < 6 * 0.2
    assert [result['test_name'] for result in reply['results']] == ['a', 'bad', 'c', 'd', 'e', 'f']
    assert [plan['test_plan_id'] for plan in draft.plans] == ['id-a', 'id-c', 'id-d', 'id-e', 'id-f']
    assert '1 of 6' in reply['error']


@pytest.mark.asyncio
async def test_one_plan_crashing_does_not_lose_the_plans_saved_beside_it(monkeypatch):
    from app.services.ai.agents import workflow_agent
    from app.services.ai.agent.tools import project as project_tools

    async def create_jmx(test_name, **_):
        if test_name == 'crash':
            raise OSError('disk went away')
        await asyncio.sleep(0.05)
        return {'test_plan_id': f'id-{test_name}', 'test_name': test_name}

    async def create_project(**fields):
        return {'project_id': 'p1'}

    monkeypatch.setattr(jmx_tools, 'create_jmx', create_jmx)
    monkeypatch.setattr(project_tools, 'create_project', create_project)
    draft = workflow_agent._Draft()
    reply = await workflow_agent.save_plans_tool(draft).handler(
        plans=[{'test_name': 'crash', 'endpoints': []}, {'test_name': 'ok', 'endpoints': []}],
        project={'name': 'Shop', 'base_url': 'http://127.0.0.1:9'})
    assert [plan['test_plan_id'] for plan in draft.plans] == ['id-ok']
    assert 'disk went away' in reply['results'][0]['error']


@pytest.mark.asyncio
async def test_think_time_set_to_zero_leaves_no_random_pause():
    """A plan's 750-1250 ms timer kept a 500 ms range when think time was set to 0: 0-500 ms, not 0."""
    import re as regex
    created = await _plan()
    before = open(created['jmx_path'], encoding='utf-8').read()
    assert 'RandomTimer.range">500.0' in before
    assert (await jmx_tools.update_jmx(created['jmx_path'], think_time_ms=0))['applied'] == {'think_time_ms': 0}
    after = open(created['jmx_path'], encoding='utf-8').read()
    assert set(regex.findall(r'RandomTimer.range">([^<]*)<', after)) == {'0.0'}
    assert set(regex.findall(r'ConstantTimer.delay">([^<]*)<', after)) == {'0'}
    await jmx_tools.update_jmx(created['jmx_path'], think_time_ms=2000)
    again = open(created['jmx_path'], encoding='utf-8').read()
    assert 'ConstantTimer.delay">1500<' in again and 'RandomTimer.range">1000.0<' in again
    assert 'Think Time: 1500-2500ms' in again


LOGIN = {'name': 'Log in', 'method': 'POST', 'path': '/login', 'body': {'u': 'demo'}, 'phase': 'once_per_user',
         'extractions': [{'ref_name': 'token', 'extract_type': 'boundary', 'expression': 'left=token":"|right="'}]}


@pytest.mark.asyncio
async def test_an_assistant_can_point_a_variable_at_a_json_path():
    """A boundary extractor missed '{"token": "..."}'; over MCP nothing could change it."""
    from app.services import trial_run
    users = {**ENDPOINT, 'bindings': [{'variable_name': 'token', 'target_location': 'header',
                                       'target_key': 'Authorization', 'template': 'Bearer ${token}'}]}
    created = await jmx_tools.create_jmx('Auth', [LOGIN, users], 'http://127.0.0.1:9', concurrent_users=2,
                                         duration_seconds=60)
    assert 'error' not in created, created
    # Requests are named the way reports name them.
    preview = await jmx_tools.extractor_preview({'jmx_path': created['jmx_path'], 'sampler': 'POST /login', 'variable': 'token'})
    assert preview['current']['extractor'].startswith('BoundaryExtractor')
    result = await jmx_tools.set_json_extractor(created['jmx_path'], 'POST /login', 'token', '$.token')
    assert result['updated'] and result['replaced']['kind'] == 'BoundaryExtractor'
    login = trial_run.outline(open(created['jmx_path'], 'rb').read())['samplers'][0]
    assert [(e['kind'], e['variable'], e['expression']) for e in login['extractors']] == [('json', 'token', '$.token')]
    missing = await jmx_tools.set_json_extractor(created['jmx_path'], 'Nope', 'token', '$.token')
    assert 'POST /login' in missing['error'] and 'GET /users' in missing['error']
    assert missing['available_requests'] == ['POST /login', 'GET /users']
    short = await jmx_tools.set_json_extractor(created['jmx_path'], 'login', 'token', '$.token')
    assert 'updated' not in short and 'POST /login' in short['error']
    assert 'error' in await jmx_tools.set_json_extractor(created['jmx_path'], 'POST /login', 'token', '$..token')

    many = await jmx_tools.create_jmx(
        'many-requests',
        [{'name': f'GET /items/{i}', 'method': 'GET', 'path': f'/items/{i}'} for i in range(55)],
        'https://shop.invalid',
    )
    over50 = await jmx_tools.set_json_extractor(many['jmx_path'], 'items/54', 'item_id', '$.id')
    assert 'GET /items/54' in over50['error']
    assert 'parse_jmx_tree' in over50['error']
    assert len(over50['available_requests']) == 55


@pytest.mark.asyncio
async def test_a_load_change_is_confirmed_next_to_the_current_values():
    created = await _plan()
    preview = await jmx_tools.update_preview({'jmx_path': created['jmx_path'], 'think_time_ms': 0, 'concurrent_users': 40})
    assert preview == {'current': {'concurrent_users': 5, 'think_time_ms': 1000}}


@pytest.mark.asyncio
async def test_think_time_can_be_added_to_a_plan_made_without_it():
    """Plans made for a target rate have no timer; "add 500 ms think time" was skipped yet reported updated."""
    from app.services.jmeter.jmx_lint import check
    created = await jmx_tools.create_jmx('Paced', [ENDPOINT], 'http://127.0.0.1:9', concurrent_users=5,
                                         duration_seconds=60, think_time_ms=0)
    assert 'Timer' not in open(created['jmx_path'], encoding='utf-8').read()
    preview = await jmx_tools.update_preview({'jmx_path': created['jmx_path'], 'think_time_ms': 500})
    assert preview == {'current': {'think_time_ms': 0}}
    assert (await jmx_tools.update_jmx(created['jmx_path'], think_time_ms=0))['applied'] == {'think_time_ms': 0}
    result = await jmx_tools.update_jmx(created['jmx_path'], think_time_ms=500)
    assert result['applied'] == {'think_time_ms': 500} and result['skipped'] == []
    after = open(created['jmx_path'], encoding='utf-8').read()
    assert 'UniformRandomTimer' in after and 'ConstantTimer.delay">375<' in after and 'RandomTimer.range">250.0<' in after
    assert check(after)[0] == []
    assert (await jmx_tools.update_preview({'jmx_path': created['jmx_path'], 'think_time_ms': 0}))['current'] == {'think_time_ms': 500}
