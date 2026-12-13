"""Plans from a document must be able to meet the load the user asked for, and every requirement must name a request."""
import json

from app.services import requirements as req
from app.services.ai.agents import workflow_agent
from app.services.openapi_importer import endpoints_from_document

LOAD = {'concurrency': 30, 'ramp_up_seconds': 10, 'duration_seconds': 60, 'target_tps': 50.0}


def test_a_rate_limit_at_the_required_tps_is_raised_above_it():
    plan, notes, refusal = workflow_agent.paced({'concurrent_users': 30, 'target_rps': 50}, LOAD)
    assert refusal is None and plan['target_rps'] == 60 and '提高到 60' in notes[0]
    assert 'raised to 60' in workflow_agent.paced({'concurrent_users': 30, 'target_rps': 50}, LOAD, en=True)[1][0]
    assert workflow_agent.paced({'concurrent_users': 30, 'target_rps': 80}, LOAD)[0]['target_rps'] == 80


def test_think_time_is_left_out_when_the_user_asked_for_a_rate():
    """The baseline type's default user pace (1 s) capped 30 users near 27 TPS against a 50 TPS requirement."""
    assert workflow_agent.paced({'concurrent_users': 30}, LOAD)[0]['think_time_ms'] == 0
    assert 'think_time_ms' not in workflow_agent.paced({'concurrent_users': 30}, {'concurrency': 30})[0]


def test_a_think_time_that_cannot_reach_the_required_tps_is_refused_for_the_model_to_fix():
    _, _, refusal = workflow_agent.paced({'concurrent_users': 30, 'think_time_ms': 1000}, LOAD)
    assert '30 requests/s' in refusal and 'think_time_ms' in refusal
    assert workflow_agent.paced({'concurrent_users': 30, 'think_time_ms': 200}, LOAD)[2] is None


def test_requirements_naming_a_request_no_plan_has_are_reported():
    requirements = req.PerformanceRequirements(items=[
        req.RequirementItem(id='R1', scope='each', metric='p95', operator='lt', value=500),
        req.RequirementItem(id='R2', scope='transaction', transaction='下单接口', metric='p95', operator='lt', value=800),
        req.RequirementItem(id='R3', scope='transaction', transaction='POST /api/orders', metric='p95', operator='lt', value=800),
        req.RequirementItem(id='R4', scope='transaction', transaction='GET /api/products/{id}', metric='p95', operator='lt', value=300)])
    plans = [{'requests': ['POST /api/orders', 'GET /api/products/3'],
              'endpoints': [{'name': 'Place an order', 'method': 'POST', 'path': '/api/orders'},
                            {'name': 'Get one product', 'method': 'GET', 'path': '/api/products/3'}]}]
    assert workflow_agent.unmatched_requirements(requirements, plans) == ['R2「下单接口」']


def test_documented_responses_reach_the_model_so_it_extracts_real_fields():
    spec = {'openapi': '3.0.3', 'info': {'title': 'Shop', 'version': '1'}, 'servers': [{'url': 'http://shop.test'}],
            'components': {'schemas': {'Token': {'type': 'object', 'properties': {'token': {'type': 'string'}}}}},
            'paths': {'/login': {'post': {'summary': 'Log in', 'responses': {'200': {'description': 'ok', 'content': {
                'application/json': {'schema': {'$ref': '#/components/schemas/Token'}}}}}}},
                '/items': {'get': {'summary': 'Items', 'responses': {'200': {'description': 'ok', 'content': {
                    'application/json': {'example': {'items': [{'id': 1}], 'total': 1}}}}}}}}}
    endpoints = {item['path']: item for item in endpoints_from_document(json.dumps(spec))['endpoints']}
    assert endpoints['/login']['response'] == {'status': 200, 'json': {'token': 'string'}}
    assert endpoints['/items']['response']['json'] == {'items': [{'id': 1}], 'total': 1}


def test_a_stated_loop_stops_the_plan_instead_of_an_open_30_second_run():
    goal = 'cover the 3 ReqRes GET endpoints, 1 concurrent user, 1 loop or a very short duration, assert 200'
    stated = workflow_agent.stated_load(goal, {'concurrency': 1, 'duration_seconds': 30, 'quote': 'duration=30s'})
    assert stated['concurrent_users'] == 1 and stated['iterations'] == 1 and 'duration_seconds' not in stated
    plan, notes = workflow_agent.shape_plan(
        {'test_type': 'baseline', 'concurrent_users': 1, 'duration_seconds': 30, 'think_time_ms': 0}, stated)
    assert plan['iterations'] == 1 and plan['duration_seconds'] == 0 and plan['ramp_up_seconds'] == 0
    assert plan['think_time_ms'] == 0 and notes


def test_an_unstated_load_is_one_user_and_one_loop():
    plan, notes = workflow_agent.shape_plan(
        {'test_type': 'baseline', 'concurrent_users': 10, 'duration_seconds': 30, 'think_time_ms': 0},
        workflow_agent.stated_load('请覆盖这三个 GET'))
    assert plan['concurrent_users'] == 1 and plan['iterations'] == 1 and plan['duration_seconds'] == 0
    assert '连通试跑' in notes[0]


def test_a_timed_baseline_keeps_think_time_and_a_heavy_plan_is_left_alone():
    timed, notes = workflow_agent.shape_plan(
        {'test_type': 'baseline', 'concurrent_users': 5, 'duration_seconds': 30, 'think_time_ms': 0},
        workflow_agent.stated_load('5 并发 1 分钟'))
    assert timed['concurrent_users'] == 5 and timed['duration_seconds'] == 60 and timed['think_time_ms'] == 1000
    assert 'iterations' not in timed and notes
    heavy, _ = workflow_agent.shape_plan(
        {'test_type': 'stress', 'concurrent_users': 200, 'duration_seconds': 120, 'think_time_ms': 0},
        workflow_agent.stated_load('高并发压力测试'))
    assert heavy['concurrent_users'] == 200 and heavy['duration_seconds'] == 120 and 'iterations' not in heavy


def test_a_response_time_in_seconds_is_not_the_run_length():
    stated = workflow_agent.stated_load('5 users for 1 minute, response time below 2 seconds')
    assert stated['duration_seconds'] == 60 and stated['concurrent_users'] == 5
    assert workflow_agent.stated_load('1 minute 30 seconds')['duration_seconds'] == 90
    assert workflow_agent.stated_load('5 并发 1 分钟')['duration_seconds'] == 60
    assert 'duration_seconds' not in workflow_agent.stated_load('目标响应时间小于 2 秒')


def test_a_duration_after_a_response_time_goal_is_kept():
    """A Chinese comma or 并且 used to let the latency mask delete 「持续 60 秒」."""
    goal = '对 httpbin.org 做压测，目标响应时间小于 500ms，并且持续 60 秒，并发 5 用户，覆盖 /get 和 /status/200，断言 200。'
    quoted = {'concurrency': 5, 'duration_seconds': 60, 'quote': '并发 5 用户，...持续 60 秒'}
    stated = workflow_agent.stated_load(goal, quoted)
    assert stated['duration_seconds'] == 60 and stated['concurrent_users'] == 5
    assert stated.get('iterations') is None
    plan, notes = workflow_agent.shape_plan(
        {'test_type': 'baseline', 'concurrent_users': 5, 'iterations': 1, 'duration_seconds': 0, 'ramp_up_seconds': 30},
        stated)
    assert plan['duration_seconds'] == 60 and plan['concurrent_users'] == 5
    assert 'iterations' not in plan and '没写持续时间' not in ''.join(notes)
    assert workflow_agent.stated_load('持续 60 秒，目标响应时间小于 500ms，并发 5 用户')['duration_seconds'] == 60
    assert workflow_agent.stated_load('目标响应时间小于 500ms并且持续 60 秒，并发 5 用户')['duration_seconds'] == 60
    assert workflow_agent.stated_load('目标响应时间小于 500ms，持续 60 秒，并发 5 用户')['duration_seconds'] == 60
    english = workflow_agent.stated_load('response time below 500ms and hold for 60 seconds, 5 users')
    assert english['duration_seconds'] == 60 and english['concurrent_users'] == 5
    # "and" inside a latency range is not the run length. Main kept 60 here; stopping at every "and" yielded 2.
    ranged = '5 users, response time between 1 and 2 seconds. Run for 60 seconds.'
    assert workflow_agent.stated_load(ranged)['duration_seconds'] == 60
    assert workflow_agent.stated_load(
        'response time between 1 and 2 seconds and hold for 60 seconds, 5 users')['duration_seconds'] == 60
    assert workflow_agent.stated_load(
        'response time between 1 and 2 seconds, run for 60 seconds')['duration_seconds'] == 60
    assert workflow_agent.stated_load('运行 60 秒，并发 5 用户')['duration_seconds'] == 60
    assert workflow_agent.stated_load(
        '目标响应时间小于 500ms，并且运行 60 秒，并发 5 用户')['duration_seconds'] == 60
    assert workflow_agent.stated_load(
        '目标响应时间小于 500ms，运行 60 秒，并发 5 用户')['duration_seconds'] == 60
    # "运行 5 个用户" is a user count. The 10-minute gap is not the run length, so main leaves duration unset.
    paced = '响应时间小于 2 秒，运行 5 个用户，每次请求间隔 10 分钟'
    assert 'duration_seconds' not in workflow_agent.stated_load(paced)
    assert 'duration_seconds' not in workflow_agent.stated_load(
        'response time below 2 seconds, run for 5 users, with a 10 minute interval')
    assert 'duration_seconds' not in workflow_agent.stated_load(
        '响应时间小于 2 秒，持续 5 个用户，每次请求间隔 10 分钟')
    assert 'duration_seconds' not in workflow_agent.stated_load(
        'response time below 2 seconds, hold for 5 users, with a 10 minute interval')
    assert workflow_agent.stated_load('持续 60 秒')['duration_seconds'] == 60
    assert workflow_agent.stated_load('持续运行 60 秒')['duration_seconds'] == 60
    assert workflow_agent.stated_load('run for 60 seconds')['duration_seconds'] == 60
    assert workflow_agent.stated_load('response time below 2 seconds, run for 60 seconds')['duration_seconds'] == 60
    assert workflow_agent.stated_load('目标响应时间小于 500ms，并且持续 60 秒')['duration_seconds'] == 60
    assert 'duration_seconds' not in workflow_agent.stated_load('目标响应时间小于 2 秒')
    assert 'duration_seconds' not in workflow_agent.stated_load('response time for 2 seconds')
    assert workflow_agent.stated_load('for 1 minute, response time below 2 seconds')['duration_seconds'] == 60
    assert workflow_agent.stated_load('1 minute 30 seconds')['duration_seconds'] == 90
    assert workflow_agent.stated_load('运行 60 分钟')['duration_seconds'] == 3600
    # A paraphrased quote still cannot invent a duration the goal never stated.
    invented = workflow_agent.stated_load('只测连通', {'duration_seconds': 60, 'quote': '持续 60 秒'})
    assert 'duration_seconds' not in invented


def test_a_named_concurrency_test_keeps_the_model_load():
    stated = workflow_agent.stated_load('Create a concurrency test')
    assert stated['heavy']
    plan, _notes = workflow_agent.shape_plan(
        {'test_type': 'concurrency', 'concurrent_users': 50, 'duration_seconds': 120, 'think_time_ms': 0}, stated)
    assert plan['concurrent_users'] == 50 and plan['duration_seconds'] == 120 and 'iterations' not in plan


def test_an_extracted_duration_is_ignored_when_its_quote_is_not_in_the_goal():
    stated = workflow_agent.stated_load('just test it', {'duration_seconds': 30, 'concurrency': 10, 'quote': '10 users for 30 seconds'})
    assert stated['concurrent_users'] is None and 'duration_seconds' not in stated


def test_the_plan_summary_gives_short_tests_in_seconds():
    """A 30 s plan read "0.5 分钟"."""
    from unittest.mock import MagicMock
    draft = workflow_agent._Draft()
    draft.project_id, draft.project_name = 'p1', 'Shop'
    draft.plans = [{'test_name': 'A', 'test_type': 'baseline', 'concurrent_users': 10, 'duration_seconds': 30, 'endpoints_count': 4},
                   {'test_name': 'B', 'test_type': 'baseline', 'concurrent_users': 10, 'duration_seconds': 600, 'endpoints_count': 4}]
    text = workflow_agent.WorkflowAgent(MagicMock())._summary(draft, [], [])
    assert '10 并发，30 秒' in text and '10 并发，10 分钟' in text
    assert '0.5' not in text
