"""Keep a finished report inside what the run actually measured.

The model writes the prose. These checks drop claims that contradict the plan and the JTL:
a planned request that succeeded is not an illegal or undefined path, and a public demo
host is not a system the operator can monitor or scale from the inside.
"""
import re
import xml.etree.ElementTree as ET
from typing import Optional

from app.models.schemas import ReportAnalysis

# Hosts the operator does not own. Advice about them belongs on this plan's load.
PUBLIC_DEMO_HOSTS = frozenset({
    'reqres.in',
    'httpbin.org',
    'jsonplaceholder.typicode.com',
})

_PATH_DOUBT = re.compile(
    r'(?i)非法|未定义语义|未定义的?(?:路径|接口)|(?:路径|接口)未定义|(?:路径|接口)不存在|'
    r'不存在的(?:路径|接口)|配错|illegal|undefined\s+(?:path|endpoint|semantics)|'
    r'(?:path|endpoint)\s+(?:is\s+)?(?:undefined|illegal)|does not exist|misconfigured|'
    r'却返回\s*2|不应返回|不该返回|不应该返回')
_SERVER_OWNERSHIP = re.compile(
    r'(?i)服务端监控|部署.{0,12}监控|prometheus|连接池|垃圾回收|(?<![A-Za-z])GC(?![A-Za-z])|'
    r'慢查询|server[- ]side|connection pool|garbage collection|slow quer|'
    r'(?<![A-Za-z])jvm(?![A-Za-z])|hikari|被测系统内部')
_RAISE_LOAD = re.compile(
    r'(?i)(?:提高|提升|增加|加大|调高|调到|raise|increas(?:e|ing))[^。\n]{0,24}'
    r'(?:并发|线程数|线程|用户数|concurrency|threads?|users?)'
    r'|(?:并发|线程数|线程|用户数|concurrency|threads?)[^。\n]{0,8}'
    r'(?:提高|提升|增加|加大|调高|调到|raise|increas(?:e|ing))')
_DECLINES = re.compile(r'(?i)不要|不应|不宜|避免|do not|don\'t|never')
_CLAUSE_BREAK = re.compile(r'[;；。\n]+')
# Doubt is tied to the request in the same clause. Chinese 但 stays inside the clause
# (「路径存在但未定义语义」); English but and commas separate two requests.
_DOUBT_SPLIT = re.compile(r'(?i)[;；。\n，,]+|\bbut\b|但是')
_METHOD_WORD = re.compile(r'(?i)(?<![A-Za-z])(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)(?![A-Za-z])')
_HTTP_SAMPLERS = frozenset({'HTTPSamplerProxy', 'HTTPSampler'})

_LIST_FIELDS = (
    'key_findings', 'specific_issues', 'resource_bottlenecks', 'performance_bottlenecks',
    'error_analysis', 'recommendations', 'improvement_plan', 'risk_areas', 'limitations',
)
_ADVICE_FIELDS = (
    'recommendations', 'improvement_plan', 'resource_bottlenecks', 'performance_bottlenecks', 'risk_areas',
)
_PROSE_FIELDS = ('overall_assessment', 'timeline_analysis', 'conclusion')

_PATH_FALLBACK = {
    'en': 'Successful requests in this run are planned samplers; judge them by the measured error rate.',
    'zh-CN': '这次成功的请求是计划里的采样器，以实测错误率为准。',
}


def host_name(value: str) -> str:
    text = str(value or '').strip().lower()
    if '://' in text:
        text = text.split('://', 1)[1]
    text = text.split('/', 1)[0].split('@')[-1]
    if text.startswith('www.'):
        text = text[4:]
    if text.count(':') == 1:
        text = text.split(':', 1)[0]
    return text


def is_public_demo(hosts) -> bool:
    """True only when every named host is a public demo. A mixed run still has an owned target."""
    names = [host_name(host) for host in hosts or []]
    names = [name for name in names if name]
    return bool(names) and all(name in PUBLIC_DEMO_HOSTS for name in names)


def _dedupe(hosts: list[str]) -> list[str]:
    seen: list[str] = []
    for host in hosts:
        if host and host not in seen:
            seen.append(host)
    return seen


def _enabled(element: ET.Element) -> bool:
    return (element.get('enabled') or '').strip().lower() != 'false'


def _is_http_defaults(element: ET.Element) -> bool:
    from app.services.policy import _local_tag
    if _local_tag(element.tag) != 'ConfigTestElement':
        return False
    gui = (element.get('guiclass') or '')
    return gui == 'HttpDefaultsGui' or element.get('testclass') == 'ConfigTestElement'


def _absolute_url(path: str) -> bool:
    """JMeter uses the path as the URL only when the path itself starts with http:// or https://."""
    lowered = (path or '').lstrip().lower()
    return lowered.startswith('http://') or lowered.startswith('https://')


def _sampler_hosts(content) -> tuple[list[str], bool]:
    """Hosts each enabled sampler calls, and whether any of those hosts is unresolved.

    A defaults host counts only when a sampler leaves its domain empty and inherits it.
    Every defaults element in one scope is collected before samplers in that scope are
    resolved, so a later defaults element still covers an earlier sampler. A nested scope
    starts from its parent defaults and does not leak its own defaults to a sibling.
    An explicit sampler domain replaces the defaults. ``${host}`` is unresolved.
    A disabled element and the hashTree that follows it are skipped, matching JMeter.
    """
    from app.services.policy import _local_tag, _normalize_host, _prop_text
    payload = content if isinstance(content, bytes) else str(content).encode()
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return [], False
    found: list[str] = []
    unresolved = False

    def note(chosen: str) -> None:
        nonlocal unresolved
        if not chosen:
            return
        normalized = _normalize_host(chosen)
        if normalized:
            found.append(normalized)
        else:
            unresolved = True
            found.append(chosen)

    def _pairs(element: ET.Element):
        children = list(element)
        index = 0
        while index < len(children):
            child = children[index]
            followed = index + 1 < len(children) and _local_tag(children[index + 1].tag) == 'hashTree'
            if not _enabled(child):
                index += 2 if followed else 1
                continue
            tree = children[index + 1] if followed else None
            yield child, tree
            index += 2 if followed else 1

    def scope_domain(element: ET.Element, inherited: str) -> str:
        """Last HTTP defaults domain in this scope. Nested scopes are not included."""
        domain = inherited
        for child, _tree in _pairs(element):
            if _local_tag(child.tag) == 'hashTree':
                continue
            if _is_http_defaults(child):
                stated = _prop_text(child, 'HTTPSampler.domain')
                if stated:
                    domain = stated
        return domain

    def scan(element: ET.Element, inherited: str) -> None:
        # JMeter applies every defaults element in a scope, including one that
        # follows a sampler, before those samplers run.
        domain = scope_domain(element, inherited)
        for child, tree in _pairs(element):
            tag = _local_tag(child.tag)
            if tag == 'hashTree':
                scan(child, domain)
                continue
            if tag in _HTTP_SAMPLERS:
                path = _prop_text(child, 'HTTPSampler.path')
                own = _prop_text(child, 'HTTPSampler.domain')
                chosen = path if _absolute_url(path) else (own or domain)
                note(chosen)
            if tree is not None:
                scan(tree, domain)

    scan(root, '')
    return found, unresolved


def target_hosts(snapshot: Optional[dict], jmx_content) -> list[str]:
    """Hosts the run actually called.

    The JMX that ran wins. ``policy_source_hosts`` is the plan before an environment
    rewrite, and is used only when that file names no sampler host. An unresolved
    sampler host is kept so the run is not treated as public-only.
    """
    parsed: list[str] = []
    unresolved = False
    if jmx_content:
        parsed, unresolved = _sampler_hosts(jmx_content)
    if parsed or unresolved:
        return _dedupe(parsed)
    recorded = (snapshot or {}).get('policy_source_hosts')
    if isinstance(recorded, list):
        return _dedupe([str(item) for item in recorded if item])
    return []


def planned_requests(content) -> list[dict]:
    """Enabled HTTP samplers: label, method, and path without the query."""
    from app.services.policy import _local_tag
    if not content:
        return []
    payload = content if isinstance(content, bytes) else str(content).encode()
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []
    found: list[dict] = []

    def _scan(element: ET.Element) -> None:
        children = list(element)
        index = 0
        while index < len(children):
            child = children[index]
            followed = index + 1 < len(children) and _local_tag(children[index + 1].tag) == 'hashTree'
            if not _enabled(child):
                index += 2 if followed else 1
                continue
            tree = children[index + 1] if followed else None
            tag = _local_tag(child.tag)
            if tag == 'hashTree':
                _scan(child)
            else:
                if tag in _HTTP_SAMPLERS:
                    path, method = '', 'GET'
                    for prop in list(child):
                        name = prop.get('name')
                        if name == 'HTTPSampler.path':
                            path = (prop.text or '').split('?', 1)[0]
                        elif name == 'HTTPSampler.method':
                            method = (prop.text or 'GET').upper()
                    found.append({'label': child.get('testname') or '', 'method': method, 'path': path})
                if tree is not None:
                    _scan(tree)
            index += 2 if followed else 1

    _scan(root)
    return found


def request_outcomes(summary, content) -> list[dict]:
    """Each measured label, and whether every sample of it succeeded."""
    per = getattr(summary, 'per_label', None)
    if per is None and isinstance(summary, dict):
        per = summary.get('per_label')
    catalog = {item['label']: item for item in planned_requests(content)}
    outcomes = []
    for label, stats in (per or {}).items():
        if not isinstance(stats, dict):
            continue
        plan = catalog.get(label, {})
        rate = stats.get('error_rate')
        succeeded = isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate == 0
        outcomes.append({
            'label': str(label),
            'path': plan.get('path') or '',
            'method': plan.get('method') or '',
            'error_rate': rate,
            'succeeded': succeeded,
        })
    return outcomes


def _label_mentioned(text: str, label: str) -> bool:
    if len(label) < 2:
        return False
    path = re.search(r'/[A-Za-z0-9_{}.~%-]+(?:/[A-Za-z0-9_{}.~%-]+)*', label)
    if path:
        if not _path_mentioned(text, path.group()):
            return False
        method = _METHOD_WORD.search(label)
        if not method:
            return True
        return re.search(
            re.escape(method.group()) + r'\s+' + re.escape(path.group()) + r'(?!/|[A-Za-z0-9_{}.~%-])',
            text, re.IGNORECASE) is not None
    if len(label) >= 8 or ' ' in label:
        return label.lower() in text.lower()
    return re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', text, re.IGNORECASE) is not None


def _path_mentioned(text: str, path: str) -> bool:
    """Exact path. ``/api/users`` does not mention ``/api/users/missing``."""
    if len(path) <= 1:
        return False
    return re.search(re.escape(path) + r'(?!/|[A-Za-z0-9_{}.~%-])', text, re.IGNORECASE) is not None


def _mentions(text: str, outcome: dict) -> bool:
    """The sampler label, or the same method and path. A different method on the same path is another request."""
    label = (outcome.get('label') or '').strip()
    if label and _label_mentioned(text, label):
        return True
    path = (outcome.get('path') or '').split('?', 1)[0]
    if not _path_mentioned(text, path):
        return False
    named = {item.upper() for item in _METHOD_WORD.findall(text)}
    method = (outcome.get('method') or '').upper()
    if not named:
        return True
    return bool(method) and method in named


def _doubt_clauses(text: str) -> list[str]:
    parts = [part.strip() for part in _DOUBT_SPLIT.split(text) if part and part.strip()]
    return parts or [text]


def doubts_successful_request(text: str, outcomes: list[dict]) -> bool:
    """Drop only when the illegal/undefined/misconfigured wording is about a request that succeeded.

    A clause that names no request and no method continues the request named just before it
    (``GET /api/unknown，路径未定义``). A different method does not inherit that request
    (``GET /api/users succeeded, POST is misconfigured``). A failed request keeps the item.
    """
    if not text or not _PATH_DOUBT.search(text):
        return False
    about_success = False
    about_failure = False
    subject: list[dict] = []
    for clause in _doubt_clauses(text):
        named = [item for item in outcomes if _mentions(clause, item)]
        methods = list(dict.fromkeys(item.upper() for item in _METHOD_WORD.findall(clause)))
        if named:
            subject = named
        elif methods:
            # A different method does not continue the previous request.
            # Bind it to the path already named, or keep the diagnosis unresolved.
            previous_methods = {(item.get('method') or '').upper() for item in subject}
            if subject and previous_methods and set(methods).issubset(previous_methods):
                pass
            else:
                paths = []
                for item in subject:
                    path = (item.get('path') or '').split('?', 1)[0]
                    if path and path not in paths:
                        paths.append(path)
                resolved = []
                for method in methods:
                    matched = False
                    for path in paths:
                        hits = [item for item in outcomes
                                if (item.get('method') or '').upper() == method
                                and (item.get('path') or '').split('?', 1)[0] == path]
                        resolved.extend(hits)
                        matched = matched or bool(hits)
                    if not matched:
                        resolved.append({'method': method, 'path': '', 'succeeded': False})
                subject = resolved
        if not _PATH_DOUBT.search(clause):
            continue
        if any(not item.get('succeeded') for item in subject):
            about_failure = True
        elif any(item.get('succeeded') for item in subject):
            about_success = True
    if about_failure:
        return False
    return about_success


def _clause_is_ownership(clause: str) -> bool:
    """One clause. A refusal in this clause does not cover a later clause."""
    if not clause or _DECLINES.search(clause):
        return False
    return bool(_SERVER_OWNERSHIP.search(clause) or _RAISE_LOAD.search(clause))


def ownership_advice(text: str) -> bool:
    """Advice that assumes the operator can change or instrument the target.

    ``Do not increase concurrency; deploy Prometheus`` is still ownership advice:
    the refusal covers only the clause it is in.
    """
    if not text:
        return False
    clauses = [part.strip() for part in _CLAUSE_BREAK.split(text) if part.strip()]
    return any(_clause_is_ownership(clause) for clause in clauses or [text])


def plan_load_advice(load: Optional[dict], lang: str) -> str:
    """What to say instead of server-side advice: the load this plan already ran."""
    load = load or {}
    users = load.get('concurrent_users')
    iterations = load.get('iterations')
    duration = load.get('duration_seconds') or 0
    en = lang == 'en'
    if iterations:
        shape = (f'{users} user(s) and {iterations} loop(s)' if en
                 else f'{users} 个用户、{iterations} 次循环')
    elif duration:
        shape = (f'{users} user(s) for {int(duration)} seconds' if en
                 else f'{users} 个用户、持续 {int(duration)} 秒')
    elif users is not None:
        shape = f'{users} user(s)' if en else f'{users} 个用户'
    else:
        shape = 'the saved load' if en else '当前这份负载'
    if en:
        return (f'This run used {shape}. Read the client timings and error rate for that load. '
                'The target is a public demo API, so the next step is not server monitoring or a higher concurrency.')
    return (f'这次按{shape}运行。建议只根据这份负载解读客户端耗时和错误率。'
            '目标是公开示例接口，下一步不是在对端部署监控，也不是提高并发。')


def _is_decimal_point(text: str, index: int) -> bool:
    """A dot is a decimal point only when a digit stands on each side, as in 205.33."""
    prev_digit = index > 0 and text[index - 1].isdigit()
    next_digit = index + 1 < len(text) and text[index + 1].isdigit()
    return prev_digit and next_digit


def _prose_parts(text: str) -> list[str]:
    """Sentences. ``1. Deploy`` is two sentences; ``205.33`` is one number."""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        buf.append(ch)
        if ch in '。！？\n':
            parts.append(''.join(buf))
            buf = []
        elif ch in '.!?' and not (ch == '.' and _is_decimal_point(text, i)):
            if i + 1 == len(text) or text[i + 1].isspace():
                if i + 1 < len(text) and text[i + 1].isspace():
                    buf.append(text[i + 1])
                    i += 1
                parts.append(''.join(buf))
                buf = []
        i += 1
    if buf:
        parts.append(''.join(buf))
    return parts


def _scrub_prose(text: str, drop, fallback: str) -> str:
    if not text:
        return text
    kept = []
    removed = False
    for part in _prose_parts(text):
        if part.strip() and drop(part):
            removed = True
            continue
        kept.append(part)
    if not removed:
        return text
    result = ''.join(kept).strip()
    return result or fallback


def _item_text(item) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return ' '.join(str(item.get(key) or '') for key in ('statement', 'testable_prediction', 'replaces'))
    return str(item)


def ground_report(analysis: ReportAnalysis, *, outcomes: list[dict], hosts, load: Optional[dict]) -> ReportAnalysis:
    """Drop report text that contradicts succeeded planned requests or a public demo target."""
    if analysis.analysis_status != 'completed':
        return analysis
    public = is_public_demo(hosts)
    lang = 'en' if analysis.language == 'en' else 'zh-CN'
    fallback = _PATH_FALLBACK[lang]

    def drop_prose(text: str) -> bool:
        if doubts_successful_request(text, outcomes):
            return True
        return public and ownership_advice(text)

    for name in _PROSE_FIELDS:
        setattr(analysis, name, _scrub_prose(getattr(analysis, name) or '', drop_prose, fallback))
    removed_advice = False
    for name in _LIST_FIELDS:
        items = list(getattr(analysis, name) or [])
        kept = []
        for item in items:
            text = _item_text(item)
            if doubts_successful_request(text, outcomes):
                if name in _ADVICE_FIELDS:
                    removed_advice = True
                continue
            if public and name in _ADVICE_FIELDS and ownership_advice(text):
                removed_advice = True
                continue
            kept.append(item)
        setattr(analysis, name, kept)
    hypotheses = []
    hidden = []
    for item in analysis.hypotheses or []:
        if doubts_successful_request(_item_text(item), outcomes) or (public and ownership_advice(_item_text(item))):
            hidden.append(item)
            continue
        hypotheses.append(item)
    analysis.hypotheses = hypotheses
    # The model did restate these. Hiding them from the report is not a withdrawal.
    object.__setattr__(analysis, '_hypotheses_hidden_by_grounding', hidden)
    if public and removed_advice and not analysis.recommendations:
        analysis.recommendations = [plan_load_advice(load, lang)]
    return analysis


def hypotheses_hidden_by_grounding(analysis) -> list:
    """Hypotheses the model wrote and grounding then hid. Not a withdrawal."""
    hidden = getattr(analysis, '_hypotheses_hidden_by_grounding', None)
    return list(hidden or [])


def succeeded_request_note(outcomes: list[dict]) -> str:
    shown = []
    for row in outcomes:
        if not row.get('succeeded'):
            continue
        path = row.get('path') or ''
        label = row.get('label') or ''
        shown.append(f'{label} {path}'.strip())
    if not shown:
        return ''
    return ('## 已成功的请求（程序判定）\n' + '、'.join(shown)
            + '\n这些采样器在这次结果里 error_rate 为 0，是计划要测的请求。'
            '不要写它们非法、未定义语义、不存在、配错，或“若为非法路径却返回 2xx”。'
            '路径里的单词（例如 unknown）不是证据。')


def public_demo_note(hosts, load: Optional[dict]) -> str:
    if not is_public_demo(hosts):
        return ''
    names = []
    for host in hosts or []:
        name = host_name(host)
        if name in PUBLIC_DEMO_HOSTS and name not in names:
            names.append(name)
    return ('## 公开示例接口（程序判定）\n'
            f'目标主机 {"、".join(names)} 是公开示例，操作者不拥有对端。'
            '建议只谈配置负载里的并发、循环次数、持续时间和思考时间，以及客户端已经测到的耗时和错误率。'
            '不要建议在对端部署监控、Prometheus、连接池、GC 或慢查询，也不要建议提高并发。\n'
            + plan_load_advice(load, 'zh-CN'))
