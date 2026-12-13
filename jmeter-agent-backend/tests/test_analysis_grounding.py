"""Report prose stays inside the plan and the JTL, including on a public demo host."""
from app.models.schemas import ReportAnalysis
from app.services import analysis_grounding as ground
from app.services import evidence
from app.services import requirements as req

JMX = '''<jmeterTestPlan><hashTree>
  <HTTPSamplerProxy enabled="true" testname="List resources">
    <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
    <stringProp name="HTTPSampler.method">GET</stringProp>
  </HTTPSamplerProxy>
  <HTTPSamplerProxy enabled="false" testname="Hidden">
    <stringProp name="HTTPSampler.path">/skip</stringProp>
  </HTTPSamplerProxy>
</hashTree></jmeterTestPlan>'''

LOAD = {'concurrent_users': 1, 'iterations': 1, 'duration_seconds': 0, 'think_time_ms': 0}


def outcomes(error_rate=0):
    summary = {'per_label': {'List resources': {'count': 1, 'error_rate': error_rate}}}
    return ground.request_outcomes(summary, JMX)


def report(**fields):
    return ReportAnalysis(**{'overall_assessment': '整体正常。', 'conclusion': '请求都成功了。', **fields})


def test_a_successful_planned_path_is_not_called_illegal():
    found = outcomes()
    assert found[0]['path'] == '/api/unknown' and found[0]['succeeded']
    doubt = 'GET /api/unknown 路径存在但未定义语义，若为非法路径却返回2xx'
    text = report(
        risk_areas=[doubt, '样本只有 1 个，分位数没有统计意义'],
        limitations=['缺少部分状态码明细', 'GET /api/unknown 若为非法路径却返回 2xx，语义未定义'],
        key_findings=['P95 为 326.4ms。', doubt],
    )
    grounded = ground.ground_report(text, outcomes=found, hosts=['https://reqres.in'], load=LOAD)
    assert doubt not in grounded.risk_areas
    assert grounded.risk_areas == ['样本只有 1 个，分位数没有统计意义']
    assert grounded.limitations == ['缺少部分状态码明细']
    assert grounded.key_findings == ['P95 为 326.4ms。']
    assert '326.4' in grounded.key_findings[0]


def test_a_failed_request_can_still_be_discussed():
    doubt = 'GET /api/unknown 返回非 2xx，路径可能配错'
    text = report(risk_areas=[doubt])
    grounded = ground.ground_report(text, outcomes=outcomes(error_rate=100), hosts=['api.internal'], load=LOAD)
    assert grounded.risk_areas == [doubt]


def test_a_short_sample_note_is_not_a_path_doubt():
    note = 'List resources 的分位数未给出，因为样本少于 20'
    text = report(limitations=[note])
    grounded = ground.ground_report(text, outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert grounded.limitations == [note]


def advice():
    return report(
        recommendations=[
            '建议部署 Prometheus，观察 GC 和连接池',
            '样本只有 1 个，不能代表稳定负载',
            '建议把并发提高到 10',
        ],
        hypotheses=[{'statement': '把并发提高到 10 后 P95 会下降', 'category': 'recommendation',
                     'testable_prediction': '10 用户时 P95 更低'}],
        risk_areas=['对端没有服务端监控，无法确认连接池'],
    )


def test_public_demo_advice_stays_on_this_plans_load():
    grounded = ground.ground_report(advice(), outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert grounded.recommendations == ['样本只有 1 个，不能代表稳定负载']
    assert grounded.hypotheses == []
    assert grounded.risk_areas == []
    owned = ground.ground_report(advice(), outcomes=outcomes(), hosts=['api.shop.test'], load=LOAD)
    assert any('Prometheus' in item for item in owned.recommendations)
    assert any('并发' in item for item in owned.recommendations)


def test_public_demo_advice_is_replaced_when_nothing_about_the_plan_remains():
    text = report(recommendations=['建议在对端部署服务端监控并调大连接池'], language='en',
                  overall_assessment='Fine.', conclusion='Done.')
    grounded = ground.ground_report(
        text, outcomes=outcomes(), hosts=['httpbin.org'], load=LOAD)
    assert len(grounded.recommendations) == 1
    assert '1 user' in grounded.recommendations[0] and '1 loop' in grounded.recommendations[0]
    assert 'server monitoring' in grounded.recommendations[0]
    chinese = ground.ground_report(
        report(recommendations=['建议部署服务端监控']), outcomes=outcomes(), hosts=['www.reqres.in'], load=LOAD)
    assert '1 个用户、1 次循环' in chinese.recommendations[0]
    assert '不要' in chinese.recommendations[0] or '不是' in chinese.recommendations[0]


def test_an_owned_target_still_hears_that_server_metrics_are_missing():
    prompt = evidence.format_for_prompt(evidence.ExecutionEvidence(
        execution_id='e', project_id='p', requirements=req.RequirementEvaluation(verdict='none'),
        server_metrics={'status': 'not_configured'}, target_hosts=['api.shop.test']))
    assert '并建议需要采集的服务端指标' in prompt
    assert '公开示例接口（程序判定）' not in prompt


def test_the_evidence_names_a_successful_request_and_a_public_demo():
    prompt = evidence.format_for_prompt(evidence.ExecutionEvidence(
        execution_id='e', project_id='p', requirements=req.RequirementEvaluation(verdict='none'),
        server_metrics={'status': 'not_configured'}, target_hosts=['reqres.in'],
        configured_load=LOAD, request_outcomes=outcomes()))
    assert '/api/unknown' in prompt and '不要写它们非法' in prompt
    assert '公开示例' in prompt and '不要建议提高并发' in prompt
    assert '并建议需要采集的服务端指标' not in prompt


def test_a_different_method_or_a_longer_path_is_still_discussed():
    users = '''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="List users">
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
      </HTTPSamplerProxy>
      <HTTPSamplerProxy enabled="true" testname="Create user">
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
        <stringProp name="HTTPSampler.method">POST</stringProp>
      </HTTPSamplerProxy>
    </hashTree></jmeterTestPlan>'''
    found = ground.request_outcomes(
        {'per_label': {'List users': {'count': 1, 'error_rate': 0}, 'Create user': {'count': 1, 'error_rate': 100}}},
        users)
    post = 'POST /api/users is misconfigured'
    grounded = ground.ground_report(report(error_analysis=[post]), outcomes=found, hosts=['api.shop.test'], load=LOAD)
    assert grounded.error_analysis == [post]
    missing = '''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="List users">
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
      </HTTPSamplerProxy>
      <HTTPSamplerProxy enabled="true" testname="Missing user">
        <stringProp name="HTTPSampler.path">/api/users/missing</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
      </HTTPSamplerProxy>
    </hashTree></jmeterTestPlan>'''
    found = ground.request_outcomes(
        {'per_label': {'List users': {'count': 1, 'error_rate': 0},
                       'Missing user': {'count': 1, 'error_rate': 100}}},
        missing)
    claim = 'GET /api/users/missing is misconfigured'
    grounded = ground.ground_report(report(error_analysis=[claim]), outcomes=found, hosts=['api.shop.test'], load=LOAD)
    assert grounded.error_analysis == [claim]
    unknown = 'GET /api/unknown 路径存在但未定义语义，若为非法路径却返回2xx'
    grounded = ground.ground_report(report(risk_areas=[unknown]), outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert unknown not in grounded.risk_areas
    continued = ['GET /api/unknown，路径未定义', 'GET /api/unknown is available but is misconfigured']
    grounded = ground.ground_report(report(risk_areas=continued), outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert grounded.risk_areas == []


def test_a_mixed_run_keeps_advice_about_the_owned_host():
    owned = 'Collect server-side metrics for api.shop.test.'
    text = report(recommendations=[owned, '建议把并发提高到 10'])
    mixed = ground.ground_report(text, outcomes=outcomes(), hosts=['reqres.in', 'api.shop.test'], load=LOAD)
    assert owned in mixed.recommendations
    assert mixed.recommendations != [ground.plan_load_advice(LOAD, 'zh-CN')]
    public = ground.ground_report(advice(), outcomes=outcomes(), hosts=['reqres.in', 'httpbin.org'], load=LOAD)
    assert 'Prometheus' not in ''.join(public.recommendations)
    assert '提高到 10' not in ''.join(public.recommendations)
    assert not ground.is_public_demo(['reqres.in', 'api.shop.test'])
    assert ground.is_public_demo(['reqres.in', 'httpbin.org'])


def test_a_refusal_does_not_protect_a_later_monitoring_instruction():
    item = 'Do not increase concurrency; deploy Prometheus to inspect the connection pool.'
    grounded = ground.ground_report(
        report(recommendations=[item], language='en', overall_assessment='Fine.', conclusion='Done.'),
        outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert item not in grounded.recommendations
    assert not any('Prometheus' in line for line in grounded.recommendations)


def test_a_period_after_a_number_is_a_sentence_boundary():
    parts = ground._prose_parts('The sample count is 1. Deploy Prometheus.')
    assert [part.strip() for part in parts] == ['The sample count is 1.', 'Deploy Prometheus.']
    assert ground._prose_parts('P95 was 205.33 ms.') == ['P95 was 205.33 ms.']
    text = report(overall_assessment='The sample count is 1. Deploy Prometheus.', language='en', conclusion='Done.')
    grounded = ground.ground_report(text, outcomes=outcomes(), hosts=['httpbin.org'], load=LOAD)
    assert 'sample count is 1' in grounded.overall_assessment
    assert 'Prometheus' not in grounded.overall_assessment
    assert 'Successful requests' not in grounded.overall_assessment


def test_a_failed_request_in_the_same_item_keeps_the_diagnosis():
    users = '''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="List users">
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
      <HTTPSamplerProxy enabled="true" testname="Create user">
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
        <stringProp name="HTTPSampler.method">POST</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree></jmeterTestPlan>'''
    found = ground.request_outcomes(
        {'per_label': {'List users': {'count': 1, 'error_rate': 0}, 'Create user': {'count': 1, 'error_rate': 100}}},
        users)
    kept = [
        'GET /api/users succeeded but POST /api/users is misconfigured',
        'POST /api/users is misconfigured; GET /api/users returned 200',
        'POST /api/users 配错了，GET /api/users 成功',
    ]
    grounded = ground.ground_report(report(error_analysis=kept), outcomes=found, hosts=['api.shop.test'], load=LOAD)
    assert grounded.error_analysis == kept
    method_only = [
        'GET /api/users succeeded, POST is misconfigured',
        'GET /api/users succeeded; POST is misconfigured',
        'GET /api/users succeeded，POST 配错',
        'GET /api/users succeeded，POST 路径未定义',
    ]
    grounded = ground.ground_report(report(error_analysis=method_only), outcomes=found, hosts=['api.shop.test'], load=LOAD)
    assert grounded.error_analysis == method_only
    unknown = 'GET /api/unknown 路径存在但未定义语义，若为非法路径却返回2xx'
    grounded = ground.ground_report(report(risk_areas=[unknown]), outcomes=outcomes(), hosts=['reqres.in'], load=LOAD)
    assert unknown not in grounded.risk_areas


def test_sampler_hosts_ignore_unused_defaults_and_unresolved_names():
    explicit = '''<jmeterTestPlan><hashTree>
      <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" testname="HTTP Request Defaults" enabled="true">
        <stringProp name="HTTPSampler.domain">api.shop.test</stringProp>
      </ConfigTestElement>
      <hashTree/>
      <HTTPSamplerProxy enabled="true" testname="List resources">
        <stringProp name="HTTPSampler.domain">reqres.in</stringProp>
        <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree></jmeterTestPlan>'''
    hosts = ground.target_hosts({}, explicit)
    assert hosts == ['reqres.in'] and ground.is_public_demo(hosts)
    grounded = ground.ground_report(
        report(recommendations=['建议部署 Prometheus，观察连接池']),
        outcomes=outcomes(), hosts=hosts, load=LOAD)
    assert not any('Prometheus' in item for item in grounded.recommendations)

    inherited = '''<jmeterTestPlan><hashTree>
      <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" enabled="true" testname="HTTP Request Defaults">
        <stringProp name="HTTPSampler.domain">api.shop.test</stringProp>
      </ConfigTestElement>
      <hashTree/>
      <HTTPSamplerProxy enabled="true" testname="Inherited">
        <stringProp name="HTTPSampler.domain"></stringProp>
        <stringProp name="HTTPSampler.path">/api/users</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
      <HTTPSamplerProxy enabled="true" testname="Public">
        <stringProp name="HTTPSampler.domain">reqres.in</stringProp>
        <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree></jmeterTestPlan>'''
    mixed = ground.target_hosts({}, inherited)
    assert mixed == ['api.shop.test', 'reqres.in'] and not ground.is_public_demo(mixed)

    unresolved = '''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="Templated">
        <stringProp name="HTTPSampler.domain">${host}</stringProp>
        <stringProp name="HTTPSampler.path">/get</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
      <HTTPSamplerProxy enabled="true" testname="Public">
        <stringProp name="HTTPSampler.domain">reqres.in</stringProp>
        <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree></jmeterTestPlan>'''
    named = ground.target_hosts({'policy_source_hosts': ['reqres.in']}, unresolved)
    assert 'reqres.in' in named and any('${' in host for host in named)
    assert not ground.is_public_demo(named)


def test_thread_group_defaults_do_not_leak_into_a_sibling_group():
    plan = '''<jmeterTestPlan><hashTree>
      <TestPlan testname="P" enabled="true"/>
      <hashTree>
        <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" enabled="true" testname="Plan defaults">
          <stringProp name="HTTPSampler.domain">api.shop.test</stringProp>
        </ConfigTestElement>
        <hashTree/>
        <ThreadGroup enabled="true" testname="A"/>
        <hashTree>
          <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" enabled="true" testname="A defaults">
            <stringProp name="HTTPSampler.domain">reqres.in</stringProp>
          </ConfigTestElement>
          <hashTree/>
          <HTTPSamplerProxy enabled="true" testname="In A">
            <stringProp name="HTTPSampler.domain"></stringProp>
            <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
          </HTTPSamplerProxy>
          <hashTree/>
        </hashTree>
        <ThreadGroup enabled="true" testname="B"/>
        <hashTree>
          <HTTPSamplerProxy enabled="true" testname="In B">
            <stringProp name="HTTPSampler.domain"></stringProp>
            <stringProp name="HTTPSampler.path">/get?next=https://example.com</stringProp>
          </HTTPSamplerProxy>
          <hashTree/>
        </hashTree>
      </hashTree>
    </hashTree></jmeterTestPlan>'''
    assert ground.target_hosts({}, plan) == ['reqres.in', 'api.shop.test']
    later = '''<jmeterTestPlan><hashTree>
      <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" enabled="true" testname="Outer">
        <stringProp name="HTTPSampler.domain">reqres.in</stringProp>
      </ConfigTestElement>
      <hashTree/>
      <ThreadGroup enabled="true" testname="A"/>
      <hashTree>
        <HTTPSamplerProxy enabled="true" testname="Early">
          <stringProp name="HTTPSampler.domain"></stringProp>
          <stringProp name="HTTPSampler.path">/api/unknown</stringProp>
        </HTTPSamplerProxy>
        <hashTree/>
        <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" enabled="true" testname="Later">
          <stringProp name="HTTPSampler.domain">api.shop.test</stringProp>
        </ConfigTestElement>
        <hashTree/>
      </hashTree>
    </hashTree></jmeterTestPlan>'''
    assert ground.target_hosts({}, later) == ['api.shop.test']
    query = '''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="Get">
        <stringProp name="HTTPSampler.domain">httpbin.org</stringProp>
        <stringProp name="HTTPSampler.path">/get?next=https://example.com</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree></jmeterTestPlan>'''
    assert ground.target_hosts({}, query) == ['httpbin.org']


def test_executed_jmx_hosts_win_over_hosts_recorded_before_the_environment_rewrite():
    executed = b'''<jmeterTestPlan><hashTree>
      <HTTPSamplerProxy enabled="true" testname="Get">
        <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
        <stringProp name="HTTPSampler.path">/get</stringProp>
      </HTTPSamplerProxy>
    </hashTree></jmeterTestPlan>'''
    assert ground.target_hosts({'policy_source_hosts': ['httpbin.org']}, executed) == ['staging.example.com']
    assert ground.target_hosts({'policy_source_hosts': ['httpbin.org']}, b'') == ['httpbin.org']
    assert ground.target_hosts({'policy_source_hosts': ['httpbin.org']}, b'<not-xml') == ['httpbin.org']
    assert ground.is_public_demo(['https://www.reqres.in/api'])
    assert not ground.is_public_demo(['api.shop.test'])
