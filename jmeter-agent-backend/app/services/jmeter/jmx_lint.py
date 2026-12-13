"""Checks a plan must pass before anyone runs it.

Each rule here comes from a plan that looked fine and was not: it failed to load in
JMeter, failed every request, or passed requests that were wrong. ``load_check``
then asks JMeter itself, because only JMeter knows what it can load.
"""
import logging
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from typing import Optional
from app.core.text import tr

logger = logging.getLogger(__name__)

LOAD_CHECK_TIMEOUT_SECONDS = 90
_THREAD_GROUPS = ('ThreadGroup', 'SetupThreadGroup', 'PostThreadGroup')
_VARIABLE = re.compile(r'\$\{([A-Za-z_][\w.-]*)\}')
_PLACEHOLDER = re.compile(r'(?<!\$)\{[^{}/]+\}')
_SCRIPTED = ('JSR223', 'BeanShell', 'BSF')
_LOGIN = re.compile(r'login|signin|sign-in|token|auth', re.IGNORECASE)
_DEFINING_PROPS = {'JSONPostProcessor': 'JSONPostProcessor.referenceNames', 'RegexExtractor': 'RegexExtractor.refname',
                   'BoundaryExtractor': 'BoundaryExtractor.refname', 'XPath2Extractor': ('XPathExtractor2.refname', 'XPath2Extractor.refname'),
                   'XPathExtractor': 'XPathExtractor.refname', 'CSVDataSet': 'variableNames',
                   'RandomVariableConfig': 'variableName', 'CounterConfig': 'CounterConfig.name'}


def _issue(severity: str, code: str, message: str) -> dict:
    return {'severity': severity, 'code': code, 'message': message}


def _prop(element, name: str) -> str:
    for child in element:
        if child.get('name') == name:
            return (child.text or '').strip()
    return ''


def _pairs(tree):
    """(element, its hashTree) for each entry of a hashTree."""
    children = list(tree)
    for index in range(0, len(children) - 1, 2):
        yield children[index], children[index + 1]


def _names_in(element) -> set[str]:
    """Variable names an element defines."""
    tag = element.tag
    if tag in _DEFINING_PROPS:
        props = _DEFINING_PROPS[tag]
        prop_names = props if isinstance(props, tuple) else (props,)
        return {
            name.strip()
            for prop_name in prop_names
            for name in re.split(r'[,;]', _prop(element, prop_name))
            if name.strip()
        }
    if tag == 'Arguments' or element.get('testclass') == 'Arguments':
        return {item.get('name') for item in element.iter('elementProp') if item.get('name')}
    if tag == 'TestPlan':
        return {item.get('name') for item in element.iter('elementProp')
                if item.get('name') and item.get('elementType') == 'Argument'}
    return set()


def _used_in(element) -> set[str]:
    return {name for node in element.iter() for name in _VARIABLE.findall(node.text or '')}


def _check_pairing(tree, issues: list):
    children = list(tree)
    for first, second in zip(children[::2], children[1::2]):
        if first.tag == 'hashTree' or second.tag != 'hashTree':
            issues.append(_issue('error', 'broken_tree', tr(
                f'{first.tag}「{first.get("testname", "")}」后面缺少 hashTree，JMeter 无法加载这个计划。',
                f'{first.tag} "{first.get("testname", "")}" is not followed by a hashTree; JMeter cannot load this plan.')))
            return
        _check_pairing(second, issues)
    if len(children) % 2:
        issues.append(_issue('error', 'broken_tree', tr(
            f'{children[-1].tag} 后面缺少 hashTree，JMeter 无法加载这个计划。',
            f'{children[-1].tag} is not followed by a hashTree; JMeter cannot load this plan.')))


def _check_assertion(element, issues: list):
    label = element.get('testname', '')
    if element.find("collectionProp[@name='Assertion.test_strings']") is not None:
        issues.append(_issue('error', 'dead_assertion', tr(
            f'响应断言「{label}」用了 Assertion.test_strings。JMeter 只认 Asserion.test_strings，这条断言不会检查任何内容。',
            f'Response assertion "{label}" uses Assertion.test_strings. JMeter reads only Asserion.test_strings, '
            'so this assertion checks nothing.')))
    elif element.find("collectionProp[@name='Asserion.test_strings']/stringProp") is None:
        issues.append(_issue('error', 'dead_assertion', tr(
            f'响应断言「{label}」没有期望值，不会检查任何内容。',
            f'Response assertion "{label}" has no expected value and checks nothing.')))


def _walk(tree, known: set, state: dict, issues: list, once: bool = False):
    for element, children in _pairs(tree):
        if element.get('enabled') == 'false':
            continue
        known |= _names_in(element)
        tag = element.tag
        if any(tag.startswith(prefix) for prefix in _SCRIPTED):
            state['scripted'] = True
        if tag == 'ResponseAssertion':
            _check_assertion(element, issues)
        if tag == 'HTTPSamplerProxy':
            label = element.get('testname', '')
            path = _prop(element, 'HTTPSampler.path')
            if '$${' in path:
                issues.append(_issue('error', 'stray_dollar', tr(
                    f'请求「{label}」的路径 {path} 多了一个 $，实际 URL 是错的。',
                    f'The path {path} of request "{label}" has a stray $; the URL it sends is wrong.')))
            for placeholder in _PLACEHOLDER.findall(path):
                issues.append(_issue('error', 'unresolved_path', tr(
                    f'请求「{label}」的路径 {path} 还有占位符 {placeholder}，需要绑定变量或给出实际值。',
                    f'The path {path} of request "{label}" still has the placeholder {placeholder}; '
                    'bind it to a variable or give it a value.')))
            for item in element.iter('elementProp'):
                if item.get('elementType') == 'Argument' and item.get('name') != 'HTTPsampler.Arguments':
                    issues.append(_issue('error', 'wrong_argument', tr(
                        f'请求「{label}」的参数要用 HTTPArgument，用 Argument 时每个请求都会失败。',
                        f'The parameters of request "{label}" must be HTTPArgument elements; '
                        'with Argument every request fails.')))
                    break
            subtree = list(children)
            if not any(child.tag in ('ResponseAssertion', 'JSONPathAssertion') for child in subtree):
                state['unasserted'].append(label)
            if not once and _LOGIN.search(f'{label} {path}') and any(child.tag in _DEFINING_PROPS for child in subtree):
                state['repeated_login'].append(label)
            state['samplers'] += 1
            for name in sorted(_used_in(element) | {n for c in subtree if c.tag == 'HeaderManager' for n in _used_in(c)}):
                state['used'].append((label, name, set(known)))
        if tag == 'ConfigTestElement':
            for item in element.iter('elementProp'):
                if item.get('elementType') == 'Argument' and element.get('guiclass') == 'HttpDefaultsGui':
                    issues.append(_issue('error', 'wrong_argument', tr(
                        'HTTP 默认值里的参数要用 HTTPArgument，用 Argument 时每个请求都会失败。',
                        'The parameters in HTTP Request Defaults must be HTTPArgument elements; '
                        'with Argument every request fails.')))
                    break
            if _prop(element, 'HTTPSampler.response_timeout'):
                state['timeout'] = True
        _walk(children, known, state, issues, once or tag == 'OnceOnlyController')
        # Extractors sit under their sampler, and what they define is for the requests after it.
        known |= {name for child in children for name in _names_in(child)}


def lint(content) -> list[dict]:
    """Problems with a plan. Errors mean it must not run; warnings mean it may mislead."""
    try:
        root = ET.fromstring(content)
    except (ET.ParseError, TypeError) as error:
        return [_issue('error', 'invalid_xml', tr(f'计划不是有效的 XML：{error}', f'The plan is not valid XML: {error}'))]
    outer = root.find('hashTree')
    if root.tag != 'jmeterTestPlan' or outer is None:
        return [_issue('error', 'invalid_plan', tr('计划缺少 jmeterTestPlan 根结构。', 'The plan has no jmeterTestPlan root.'))]
    issues: list[dict] = []
    _check_pairing(outer, issues)
    if issues:
        return issues

    state = {'samplers': 0, 'scripted': False, 'timeout': False, 'used': [], 'unasserted': [], 'repeated_login': []}
    groups = 0
    for plan, plan_tree in _pairs(outer):
        shared = _names_in(plan)
        entries = list(_pairs(plan_tree))
        for element, _ in entries:
            shared |= _names_in(element)
        config_only = ET.Element('hashTree')
        for element, children in entries:
            if element.tag in _THREAD_GROUPS:
                if element.get('enabled') != 'false':
                    groups += 1
                    _walk(children, set(shared), state, issues)
            else:
                config_only.extend([element, children])
        _walk(config_only, set(shared), state, issues)

    if not groups:
        issues.append(_issue('error', 'no_thread_group', tr('计划没有启用的线程组。', 'The plan has no enabled thread group.')))
    if groups and not state['samplers'] and 'HTTPSamplerProxy' in str(content):
        issues.append(_issue('error', 'no_sampler', tr('计划没有启用的请求。', 'The plan has no enabled request.')))
    if not state['scripted']:
        for label, name in sorted({(label, name) for label, name, known in state['used'] if name not in known}):
            issues.append(_issue('error', 'undefined_variable', tr(
                f'请求「{label}」用到 ${{{name}}}，但在它之前没有地方定义这个变量。',
                f'Request "{label}" uses ${{{name}}}, which nothing before it defines.')))
    for label in sorted(set(state['unasserted'])):
        issues.append(_issue('warning', 'no_assertion', tr(
            f'请求「{label}」没有断言，失败也不会被发现。',
            f'Request "{label}" has no assertion, so a failure would go unnoticed.')))
    for label in sorted(set(state['repeated_login'])):
        issues.append(_issue('warning', 'repeated_login', tr(
            f'请求「{label}」像登录，却每轮都执行，会把登录压力混进结果。每个用户登录一次时用 phase=once_per_user。',
            f'Request "{label}" looks like a login but runs on every iteration, which mixes login load into the '
            'results. Use phase=once_per_user for one login per user.')))
    if state['samplers'] and not state['timeout']:
        issues.append(_issue('warning', 'no_timeout', tr(
            '计划没有设置响应超时，服务挂住时线程会一直等待。',
            'The plan sets no response timeout; threads wait forever if the service hangs.')))
    # JMeter evaluates a sampler's name per request: one request then reports as many labels.
    for label in sorted({element.get('testname') or '' for element in root.iter('HTTPSamplerProxy')
                         if element.get('enabled') != 'false' and '${' in (element.get('testname') or '')}):
        issues.append(_issue('warning', 'dynamic_label', tr(
            f'请求名称「{label}」里有变量或函数，JMeter 每次请求都会重新求值，'
            '报告会把它拆成很多行，需求和历史对比也匹配不上；名称里不要写 ${…}。',
            f'The request name "{label}" holds a variable or function. JMeter evaluates it for every request, so '
            'the report splits it into many rows that match neither requirements nor earlier runs; keep ${…} '
            'out of names.')))
    return issues


def _number(element, name: str) -> int:
    text = _prop(element, name)
    body = text[1:] if text.startswith('-') else text
    return int(text) if body.isascii() and body.isdigit() else 0


def _literal_int(element, name: str) -> Optional[int]:
    """A plain integer property, or ``None`` when it is missing or not a literal (``${users}``)."""
    text = _prop(element, name)
    return int(text) if text.isdecimal() else None


def _loop_count(group) -> Optional[int]:
    """Finite loop count, or ``None`` when the group loops until its scheduler stops it.

    A loop count that is not a literal (``${__P(loops,2)}``) is unknown: this returns ``None`` and
    ``executed_load`` records that separately, so unknown is not reported as an infinite loop.
    """
    state, count = _loop_state(group)
    return count if state == 'count' else None


def _loop_state(group) -> tuple[str, Optional[int]]:
    """``missing``, ``infinite``, ``count``, or ``unknown``."""
    controller = next((child for child in group.iter('elementProp')
                       if child.get('name') == 'ThreadGroup.main_controller'), None)
    if controller is None:
        return 'missing', None
    loops = _prop(controller, 'LoopController.loops')
    if _prop(controller, 'LoopController.continue_forever').lower() == 'true' or loops == '-1':
        return 'infinite', None
    if loops.isdecimal() and int(loops) > 0:
        return 'count', int(loops)
    if loops:
        return 'unknown', None
    return 'missing', None


def _parse_plan(content):
    """Parse plan XML from text or bytes, including a BOM and a declared encoding."""
    if isinstance(content, str):
        payload = content.encode('utf-8')
    elif isinstance(content, bytes):
        payload = content
    else:
        raise TypeError(type(content).__name__)
    return ET.fromstring(payload)


def _is_think_timer(element) -> bool:
    return (element.tag in ('ConstantTimer', 'UniformRandomTimer') and element.get('enabled') != 'false')


def _nominal_ms(element) -> Optional[int]:
    """Pause this timer adds, or ``None`` when the delay is not a finite number."""
    try:
        delay = float(_prop(element, 'ConstantTimer.delay'))
        if element.tag == 'UniformRandomTimer':
            delay += float(_prop(element, 'RandomTimer.range') or '0') / 2
    except (TypeError, ValueError):
        return None
    if delay != delay or delay in (float('inf'), float('-inf')) or delay < 0:
        return None
    try:
        return int(round(delay))
    except OverflowError:
        return None


def _direct_timers(tree) -> tuple[list, bool]:
    """Enabled think timers that are direct children, and whether any other timer is there too."""
    timers, other = [], False
    children = list(tree)
    for index in range(0, len(children) - 1, 2):
        element = children[index]
        if not element.tag.endswith('Timer') or element.tag == 'ConstantThroughputTimer' or element.get('enabled') == 'false':
            continue
        if _is_think_timer(element):
            timers.append(element)
        else:
            other = True
    return timers, other


def _think_time_ms(root) -> Optional[int]:
    """Pause before each request, or 0 when the plan has no think timer.

    Timers under one sampler add. A timer on the thread group adds to every sampler in that group.
    ``None`` when the pause is not one number: an unreadable delay, a timer this reader does not
    know, or samplers that do not share the same total.
    """
    outer = root.find('hashTree')
    if outer is None:
        return 0
    totals: list[int] = []

    def each_sampler(tree, inherited: list) -> Optional[bool]:
        own, other = _direct_timers(tree)
        if other:
            return None
        here = []
        for timer in own:
            pause = _nominal_ms(timer)
            if pause is None:
                return None
            here.append(pause)
        scope = [*inherited, *here]
        saw = False
        for element, child in _pairs(tree):
            if element.get('enabled') == 'false':
                continue
            if element.tag.endswith(('Sampler', 'SamplerProxy')):
                saw = True
                under, under_other = _direct_timers(child)
                if under_other:
                    return None
                extra = []
                for timer in under:
                    pause = _nominal_ms(timer)
                    if pause is None:
                        return None
                    extra.append(pause)
                nested = any(node.tag.endswith(('Sampler', 'SamplerProxy', 'Controller')) and node.get('enabled') != 'false'
                             for node, _sub in _pairs(child))
                if nested:
                    if each_sampler(child, scope) is None:
                        return None
                else:
                    totals.append(sum([*scope, *extra]))
            elif element.tag.endswith('Controller'):
                saw = True
                if each_sampler(child, scope) is None:
                    return None
        if not saw and scope:
            totals.append(sum(scope))
        return True

    def groups_under(tree) -> Optional[bool]:
        for element, children in _pairs(tree):
            if element.tag == 'ThreadGroup' and element.get('enabled') != 'false':
                if each_sampler(children, []) is None:
                    return None
            elif groups_under(children) is None:
                return None
        return True

    if groups_under(outer) is None:
        return None
    if not totals:
        return 0
    if len(set(totals)) != 1:
        return None
    return totals[0]


def executed_load(content) -> dict:
    """Load fields of the JMX that will actually run.

    One standard thread group reports users, ramp, duration and loop count. Several groups (a step
    or spike shape) report only the total threads and think time, so a stepped duration is not
    collapsed into one number. ``iterations`` is ``None`` when the group runs until its duration.
    Empty when the plan has no enabled standard thread group.
    """
    if not content:
        return {}
    try:
        root = _parse_plan(content)
    except (ET.ParseError, TypeError):
        return {}
    groups = [group for group in root.iter('ThreadGroup') if group.get('enabled') != 'false']
    if not groups:
        return {}
    unresolved: list[str] = []
    counts = []
    for group in groups:
        count = _literal_int(group, 'ThreadGroup.num_threads')
        text = _prop(group, 'ThreadGroup.num_threads')
        if count is None and text:
            unresolved.append('concurrent_users')
            break
        counts.append(count or 0)
    result = {}
    if 'concurrent_users' not in unresolved:
        result['concurrent_users'] = sum(counts)
    think = _think_time_ms(root)
    if think is not None:
        result['think_time_ms'] = think
    if len(groups) != 1:
        if unresolved:
            result['_unresolved'] = unresolved
        return result
    group = groups[0]
    ramp = _literal_int(group, 'ThreadGroup.ramp_time')
    if ramp is not None:
        result['ramp_up_seconds'] = ramp
    elif _prop(group, 'ThreadGroup.ramp_time'):
        unresolved.append('ramp_up_seconds')
    scheduled = _prop(group, 'ThreadGroup.scheduler').lower() == 'true'
    if not scheduled:
        result['duration_seconds'] = 0
    else:
        duration = _literal_int(group, 'ThreadGroup.duration')
        if duration is not None:
            result['duration_seconds'] = duration
        elif _prop(group, 'ThreadGroup.duration'):
            unresolved.append('duration_seconds')
    state, count = _loop_state(group)
    if state == 'count':
        result['iterations'] = count
    elif state == 'infinite':
        result['iterations'] = None
        result['open_loop'] = True
    elif state == 'unknown':
        unresolved.append('iterations')
    if unresolved:
        result['_unresolved'] = unresolved
    return result


def planned_load(content) -> list[dict]:
    """The thread groups a plan really has: the plan decides the load, whatever its config said."""
    try:
        root = ET.fromstring(content)
    except (ET.ParseError, TypeError):
        return []
    groups = []
    for tag in _THREAD_GROUPS:
        for group in root.iter(tag):
            if group.get('enabled') == 'false':
                continue
            number = lambda name: int(_prop(group, name)) if _prop(group, name).isdecimal() else 0
            groups.append({'name': group.get('testname', ''), 'kind': tag, 'threads': number('ThreadGroup.num_threads'),
                           'ramp_seconds': number('ThreadGroup.ramp_time'), 'delay_seconds': number('ThreadGroup.delay'),
                           'duration_seconds': number('ThreadGroup.duration')})
    return groups


def errors(issues: list[dict]) -> list[dict]:
    return [issue for issue in issues if issue['severity'] == 'error']


def describe(issues: list[dict]) -> str:
    return '；'.join(issue['message'] for issue in issues)


def _without_threads(content: str) -> str:
    root = ET.fromstring(content)
    for prop in root.iter():
        if prop.tag in ('stringProp', 'intProp', 'longProp') and prop.get('name') == 'ThreadGroup.num_threads':
            prop.text = '0'
    return ET.tostring(root, encoding='unicode')


def load_check(content: str, *, allow_risky: bool = False) -> dict:
    """Have JMeter load the plan with no threads, so nothing is sent anywhere.

    ``checked`` is False where JMeter is not installed locally, as in container mode:
    that is not a failure of the plan.
    """
    from app.services.jmeter.executor import JMeterExecutor, get_executor
    try:
        command = get_executor().jmeter_path
    except (OSError, ValueError) as error:
        return {'checked': False, 'ok': None, 'error': str(error)[:200]}
    try:
        zeroed = _without_threads(content)
    except (ET.ParseError, TypeError) as error:
        return {'checked': True, 'ok': False, 'error': str(error)[:300]}
    if not allow_risky:
        from app.services.jmeter import script_risk
        if script_risk.scan(zeroed.encode('utf-8')):
            return {
                'checked': False,
                'ok': None,
                'risk_skipped': True,
                'error': 'Skipped local JMeter load check: plan contains risky scripts, functions, or file references',
            }
    with tempfile.TemporaryDirectory(prefix='jmx-check-') as folder:
        plan, log = os.path.join(folder, 'plan.jmx'), os.path.join(folder, 'jmeter.log')
        with open(plan, 'w', encoding='utf-8') as stream:
            stream.write(zeroed)
        try:
            done = subprocess.run([command, '-n', '-t', plan, '-l', os.path.join(folder, 'out.jtl'), '-j', log],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace',
                                  timeout=LOAD_CHECK_TIMEOUT_SECONDS,
                                  env=JMeterExecutor._process_environment(),
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.SubprocessError) as error:
            return {'checked': False, 'ok': None, 'error': type(error).__name__}
        text = done.stdout or ''
        if os.path.exists(log):
            with open(log, encoding='utf-8', errors='replace') as stream:
                text += stream.read()
    problem = _load_problem(text)
    return {'checked': True, 'ok': problem is None, 'error': problem}


def _load_problem(text: str) -> Optional[str]:
    for marker in ('Problem loading XML', 'Error in NonGUIDriver', 'An error occurred'):
        if marker in text:
            at = text.index(marker)
            return text[at:at + 300]
    return None


def check(content: str, expected: tuple[str, ...] = ()) -> tuple[list[dict], list[dict]]:
    """(errors, all issues) for a plan about to be saved: the rules above, then JMeter loading it.

    Blocks while JMeter starts (several seconds); call it in a thread. JMeter is asked only when the
    rules found nothing, and a machine without JMeter skips that step. Issues whose code is in
    ``expected`` are the caller's known gaps (a token the user still has to supply): they stay in
    the issues as warnings instead of refusing the plan.
    """
    issues = [dict(issue, severity='warning') if issue['code'] in expected else issue for issue in lint(content)]
    failures = errors(issues)
    if not failures:
        loaded = load_check(content)
        if loaded['checked'] and not loaded['ok']:
            failures = [_issue('error', 'jmeter_load', tr(f"JMeter 无法加载：{loaded['error']}",
                                                               f"JMeter cannot load the plan: {loaded['error']}"))]
        elif loaded.get('risk_skipped'):
            issue = _issue(
                'warning' if 'jmeter_load_risk_skipped' in expected else 'error',
                'jmeter_load_risk_skipped',
                tr(
                    f"已跳过本地 JMeter 加载校验（计划包含高风险脚本、函数或文件引用，未验证可加载性）：{loaded['error']}",
                    f"Skipped local JMeter load check (plan contains risky scripts, functions, or file references; loadability unverified): {loaded['error']}",
                ),
            )
            issues.append(issue)
            if issue['severity'] == 'error':
                failures = [issue]
    return failures, issues
