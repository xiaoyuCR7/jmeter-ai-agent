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
    for host in hosts or []:
        if host_name(host) in PUBLIC_DEMO_HOSTS:
            return True
    return False


def target_hosts(snapshot: Optional[dict], jmx_content) -> list[str]:
    """Hosts recorded for the run, then hosts still written in the JMX that ran."""
    hosts: list[str] = []
    recorded = (snapshot or {}).get('policy_source_hosts')
    if isinstance(recorded, list):
        hosts.extend(str(item) for item in recorded if item)
    if jmx_content:
        from app.services.execution_persistence import _policy_source_hosts
        payload = jmx_content if isinstance(jmx_content, bytes) else str(jmx_content).encode()
        parsed, _unparsed = _policy_source_hosts(payload)
        hosts.extend(parsed)
    seen: list[str] = []
    for host in hosts:
        if host not in seen:
            seen.append(host)
    return seen


def planned_requests(content) -> list[dict]:
    """Enabled HTTP samplers: label, method, and path without the query."""
    if not content:
        return []
    payload = content if isinstance(content, bytes) else str(content).encode()
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []
    found = []
    for element in root.iter():
        if not str(element.tag).endswith('HTTPSamplerProxy') or element.get('enabled') == 'false':
            continue
        path, method = '', 'GET'
        for child in list(element):
            name = child.get('name')
            if name == 'HTTPSampler.path':
                path = (child.text or '').split('?', 1)[0]
            elif name == 'HTTPSampler.method':
                method = (child.text or 'GET').upper()
        found.append({'label': element.get('testname') or '', 'method': method, 'path': path})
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


def _mentions(text: str, outcome: dict) -> bool:
    folded = text.lower()
    path = (outcome.get('path') or '').split('?', 1)[0]
    if len(path) > 1 and path.lower() in folded:
        return True
    label = (outcome.get('label') or '').strip()
    if len(label) < 2:
        return False
    if len(label) >= 8 or '/' in label or ' ' in label:
        return label.lower() in folded
    return re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', text, re.IGNORECASE) is not None


def doubts_successful_request(text: str, outcomes: list[dict]) -> bool:
    """A claim that a planned request which returned success is illegal, undefined, or misconfigured."""
    if not text or not _PATH_DOUBT.search(text):
        return False
    return any(item.get('succeeded') and _mentions(text, item) for item in outcomes)


def _declines(text: str) -> bool:
    return bool(_DECLINES.search(text or ''))


def ownership_advice(text: str) -> bool:
    """Advice that assumes the operator can change or instrument the target."""
    if not text or _declines(text):
        return False
    return bool(_SERVER_OWNERSHIP.search(text) or _RAISE_LOAD.search(text))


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


def _prose_parts(text: str) -> list[str]:
    """Sentences, keeping a decimal point inside a number such as 205.33."""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        buf.append(ch)
        if ch in '。！？\n':
            parts.append(''.join(buf))
            buf = []
        elif ch in '.!?' and (i == 0 or not text[i - 1].isdigit()):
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
    for item in analysis.hypotheses or []:
        if doubts_successful_request(_item_text(item), outcomes):
            continue
        if public and ownership_advice(_item_text(item)):
            continue
        hypotheses.append(item)
    analysis.hypotheses = hypotheses
    if public and removed_advice and not analysis.recommendations:
        analysis.recommendations = [plan_load_advice(load, lang)]
    return analysis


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
