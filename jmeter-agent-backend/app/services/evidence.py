"""Deterministic evidence for one execution, shared by reports, the analysis agent and MCP.

Everything here is computed, never generated: requirement verdicts, the
comparison with the active baseline and server-side metrics for the run's time
window. The analysis model receives the same numbers the report page shows.
"""
import json
import asyncio
import logging
import math
from typing import Any, Optional

from pydantic import BaseModel

from app.models.schemas import DetailedTestSummary
from app.services import baseline_compare
from app.services import requirements as requirement_service
from app.services import run_diagnostics
from app.services import server_metrics
from app.services.jmeter import jmx_lint

logger = logging.getLogger(__name__)


class ExecutionEvidence(BaseModel):
    execution_id: str
    project_id: str
    test_plan_id: Optional[str] = None
    requirements: requirement_service.RequirementEvaluation
    baseline: Optional[dict[str, Any]] = None
    server_metrics: Optional[dict[str, Any]] = None
    run: Optional[dict[str, Any]] = None
    plan_issues: list[dict[str, Any]] = []
    planned_load: list[dict[str, Any]] = []
    configured_load: Optional[dict[str, Any]] = None
    # Plan record from before the file was edited, present only when it disagrees with the JMX that ran.
    recorded_load: Optional[dict[str, Any]] = None
    load_note: Optional[str] = None
    load_generator: Optional[dict[str, Any]] = None
    # Requests of the plan that produced no sample: a report must not call the others "the only ones tested".
    unrun_requests: list[str] = []
    throughput_cap: Optional[float] = None  # requests/s the plan's throughput timers allow
    git_context: Optional[dict[str, Any]] = None
    streaming_metrics: Optional[dict[str, Any]] = None
    # Hosts the JMX called, and each measured sampler with whether it succeeded.
    target_hosts: list[str] = []
    request_outcomes: list[dict[str, Any]] = []


CONFIGURED_LOAD_FIELDS = ('test_type', 'concurrent_users', 'ramp_up_seconds', 'duration_seconds', 'target_rps',
                          'think_time_ms', 'iterations')

_LOAD_LABELS = {
    'concurrent_users': '并发用户',
    'ramp_up_seconds': '爬坡秒数',
    'duration_seconds': '持续时间(秒)',
    'iterations': '循环次数',
    'think_time_ms': '思考时间(ms)',
}


def _load_text(value, key: str, *, open_loop: bool = False) -> str:
    if key == 'iterations' and value is None:
        return '无限' if open_loop else '未知'
    return '未登记' if value is None else str(value)


def _load_disagreement(recorded: dict, executed: dict) -> str:
    """The plan record and the JMX that ran disagree. The run followed the JMX."""
    diffs = []
    for key, label in _LOAD_LABELS.items():
        if key not in executed:
            continue
        was, got = recorded.get(key), executed[key]
        if key == 'iterations' and got is None and was in (None, -1):
            continue
        if was == got:
            continue
        diffs.append(f'{label}：登记 {_load_text(was, key)}，这次运行的 JMX '
                     f'{_load_text(got, key, open_loop=bool(executed.get("open_loop")))}')
    if not diffs:
        return ''
    return ('## 负载以这次运行的 JMX 为准\n' + '；'.join(diffs)
            + '\n登记值是创建或导入计划时写下的，JMX 在运行前被改过。这不是执行失败，也不是没跑到登记负载。'
            '判断这次的实际负载只看 planned_load 和配置负载里的 JMX 值，不要把二者的差异写成主要问题或失败。')


def configured_load_view(merged: dict) -> dict:
    """Load fields for the report, including whether a single group was confirmed to loop until its timer stops."""
    view = {key: merged.get(key) for key in CONFIGURED_LOAD_FIELDS}
    if merged.get('open_loop'):
        view['open_loop'] = True
    return view


def resolve_run_load(content, snapshot_config: Optional[dict]) -> tuple[dict, str]:
    """Load the analysis should quote: the JMX that ran, with a note when the stored plan record differs.

    A field the JMX names but does not give as a literal (``${users}``) is unknown. The recorded
    number is not copied in as if the file had said it.
    """
    recorded = dict(snapshot_config or {})
    executed = jmx_lint.executed_load(content or '')
    unresolved = set(executed.pop('_unresolved', ()) or ())
    note = _load_disagreement(recorded, executed)
    merged = dict(recorded)
    for key, value in executed.items():
        merged[key] = value
    for key in unresolved:
        merged[key] = None
    return merged, note


def _rate_limit_note(run: Optional[dict], load: Optional[dict], server: Optional[dict]) -> str:
    """429s mean the target refused the send rate. Without server metrics the next step is this plan."""
    errors = (run or {}).get('errors') or []
    if not any('429' in str(item.get('error_type') or '') for item in errors):
        return ''
    loops = None if not load else load.get('iterations')
    open_loop = bool(load and load.get('open_loop'))
    if isinstance(server, dict) and server.get('status') == 'ok':
        action = '服务端指标在后面。限流是否来自被测系统只能引用那些指标，不要另编组件。'
    else:
        action = ('本次没有可用的服务端指标。下一步只能改这份计划：降低并发、改为有限次循环，'
                  '或在按时间运行时加上思考时间。不要建议修改被测系统内部的限流设施。')
    return ('## HTTP 429（程序判定）\n'
            '错误类型里有 HTTP 429：对端拒绝了当前的请求速率。'
            f'这次 JMX 的并发={None if not load else load.get("concurrent_users")}，'
            f'循环={_load_text(loops, "iterations", open_loop=open_loop)}，'
            f'思考时间={None if not load else load.get("think_time_ms")} ms，'
            f'持续时间={None if not load else load.get("duration_seconds")} 秒。'
            + action
            + '结果里的每个请求名和计划里的每个采样器都是这次要测的接口，'
            '不要因为路径里的单词（例如 unknown）说它是非法路径、配错的路径或不存在的接口。')


def _read(jmx_path: Optional[str]) -> bytes:
    """Plan bytes, so a UTF-16 JMX keeps the encoding its XML declaration names."""
    try:
        with open(jmx_path or '', 'rb') as stream:
            return stream.read()
    except OSError:
        return b''


def _is_jmx_path(path: Optional[str]) -> bool:
    return bool(path and str(path).lower().endswith('.jmx'))


def _unrun_requests(content, summary: DetailedTestSummary) -> list[str]:
    """Enabled samplers of the plan with no result in this run."""
    import xml.etree.ElementTree as ET
    if not content:
        return []
    payload = content if isinstance(content, bytes) else content.encode('utf-8')
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []
    ran = set(summary.per_label or {})
    labels = [element.get('testname') or '' for element in root.iter()
              if element.tag.endswith(('Sampler', 'SamplerProxy')) and element.get('enabled') != 'false']
    return [label for label in dict.fromkeys(labels) if label and label not in ran][:40]


def _plan_issues(jmx_path: Optional[str]) -> list[dict]:
    """What is wrong with the plan that ran. Older plans are never rewritten, so a report has to say it."""
    if not _is_jmx_path(jmx_path):
        return []
    content = _read(jmx_path)
    if not content:
        return []
    return jmx_lint.lint(content)


async def build_evidence(execution, summary: DetailedTestSummary, *, force_refresh_server_metrics: bool = False) -> ExecutionEvidence:
    """``execution`` is a TestExecutionInfo or its dict form."""
    get = execution.get if isinstance(execution, dict) else lambda key, default=None: getattr(execution, key, default)
    project_id = get('project_id') or 'default'
    try:
        stored = await requirement_service.get_requirements(project_id)
    except Exception as error:
        logger.warning('Requirements unavailable for %s: %s', project_id, error)
        stored = None
    try:
        if force_refresh_server_metrics:
            server = await server_metrics.evidence_for(execution, summary, force_refresh=True)
        else:
            server = await server_metrics.evidence_for(execution, summary)
    except Exception as error:
        logger.warning('Server metrics unavailable for %s: %s', get('id'), error)
        server = {'status': 'error', 'error': type(error).__name__}
    try:
        history = await baseline_compare.evidence_for(execution, summary)
    except Exception as error:
        logger.warning('Baseline comparison unavailable for %s: %s', get('id'), error)
        history = None
    try:
        run = run_diagnostics.build(summary)
    except Exception as error:
        logger.warning('Run diagnostics unavailable for %s: %s', get('id'), error)
        run = None
    snapshot = get('context_snapshot') or {}
    config = snapshot.get('test_config') or {}
    git_meta = dict(snapshot.get('git') or {}) if isinstance(snapshot.get('git'), dict) else None
    if git_meta and git_meta.get('git_sha') and isinstance(history, dict):
        bl = history.get('baseline')
        bl_exec_id = bl.get('execution_id') if isinstance(bl, dict) else None
        if isinstance(bl_exec_id, str) and bl_exec_id and not git_meta.get('base_sha'):
            from app.services.storage import store as _store
            bl_exec = _store.get_execution(bl_exec_id) or await _store.get_execution_full(bl_exec_id)
            if bl_exec is not None and isinstance(bl_exec.context_snapshot, dict):
                bl_git = bl_exec.context_snapshot.get('git') or {}
                if isinstance(bl_git, dict) and bl_git.get('git_sha') and bl_git.get('git_sha') != git_meta.get('git_sha'):
                    git_meta['base_sha'] = str(bl_git['git_sha'])
        if git_meta.get('base_sha') and git_meta.get('base_sha') != git_meta.get('git_sha') and not git_meta.get('diff_stat'):
            try:
                from app.services import git_context as git_context_service
                inspected = await asyncio.to_thread(
                    git_context_service.inspect_git_changes,
                    head_sha=str(git_meta['git_sha']),
                    base_sha=str(git_meta['base_sha']),
                )
                if inspected.changed_files and not git_meta.get('changed_files'):
                    git_meta['changed_files'] = inspected.changed_files
                if inspected.diff_stat:
                    git_meta['diff_stat'] = inspected.diff_stat
            except Exception:
                pass
    plan_path = get('jmx_path')
    is_jmx = _is_jmx_path(plan_path)
    sm_dict = summary.streaming_metrics.model_dump() if summary.streaming_metrics is not None else None
    from app.services.analysis_grounding import request_outcomes, target_hosts

    def _analyze_plan_and_requirements():
        content = _read(plan_path) if is_jmx else ''
        merged_load, load_note = resolve_run_load(content, config if isinstance(config, dict) else None)
        configured = configured_load_view(merged_load) if config or merged_load else None
        recorded = {key: config.get(key) for key in CONFIGURED_LOAD_FIELDS} if config and load_note else None
        hosts = target_hosts(snapshot if isinstance(snapshot, dict) else None, content if is_jmx else b'')
        outcomes = request_outcomes(summary, content if is_jmx else b'')
        unrun = _unrun_requests(content, summary) if (is_jmx and summary.total_requests) else []
        tcap = requirement_service.throughput_cap(plan_path) if is_jmx else None
        issues = _plan_issues(plan_path)
        planned = jmx_lint.planned_load(content) if is_jmx else []
        req_eval = requirement_service.evaluate_run(stored, summary, plan_path if is_jmx else None)
        return configured, recorded, load_note, hosts, outcomes, unrun, tcap, issues, planned, req_eval

    (
        configured, recorded, load_note, hosts, outcomes,
        unrun, tcap, issues, planned, req_eval,
    ) = await asyncio.to_thread(_analyze_plan_and_requirements)
    return ExecutionEvidence(
        unrun_requests=unrun,
        throughput_cap=tcap,
        execution_id=get('id'), project_id=project_id, test_plan_id=get('test_plan_id'), run=run,
        plan_issues=issues, planned_load=planned,
        configured_load=configured, recorded_load=recorded, load_note=load_note or None,
        load_generator=_load_generator(get('resource_snapshot_pre'), get('resource_snapshot_post')),
        requirements=req_eval,
        baseline=history, server_metrics=server, git_context=git_meta, streaming_metrics=sm_dict,
        target_hosts=hosts, request_outcomes=outcomes)


def _load_generator(before: Optional[dict], after: Optional[dict]) -> Optional[dict]:
    """CPU and memory of the machine running JMeter: before, after and, sampled every few seconds, during the run.

    ``saturated`` means the machine spent a fifth of the run or more at its limit, so the run measured
    the load generator as much as the target (see jmeter/load_generator.py).
    """
    def usage(snapshot):
        return {key: snapshot.get(key) for key in ('cpu_percent', 'memory_percent')} if snapshot else None
    if not before and not after:
        return None
    machine = {'before': usage(before), 'after': usage(after)}
    during = (after or {}).get('during')
    if during:
        machine['during'] = during
        machine['saturated'] = bool(during.get('saturated'))
    return machine


def load_generator_saturated(execution) -> bool:
    """Whether the run's own machine was at its limit for much of the run."""
    get = execution.get if isinstance(execution, dict) else lambda key, default=None: getattr(execution, key, default)
    return bool(((get('resource_snapshot_post') or {}).get('during') or {}).get('saturated'))


def _format_load_generator(machine: Optional[dict]) -> str:
    if not machine:
        return ''
    during = machine.get('during')
    if not during:
        return (f'## 压测机资源（运行前后各一次）\n{json.dumps(machine, ensure_ascii=False)}'
                '\n这只是起止两个时刻，不代表运行期间的峰值。运行前已经很高时，要考虑压测机本身限制了负载。')
    text = (f'## 压测机资源（运行期间每 {float(during.get("interval_seconds") or 5):g} 秒采样一次，共 {during.get("samples")} 次）\n'
            f'{json.dumps(machine, ensure_ascii=False)}')
    if machine.get('saturated'):
        share = float(during.get('saturated_share') or 0) * 100
        return (text + f'\n**压测机饱和**：运行期间有 {share:.0f}% 的时间 CPU 或内存达到上限'
                f'（CPU 峰值 {during.get("cpu_peak")}%）。这次测到的响应时间和吞吐量受压测机自身限制，'
                '不能当作被测系统的性能；必须在整体评估和分析限制里写明，并建议降低单机负载或改用分布式后重测。'
                '不要据此提出服务端瓶颈的假设。')
    return text + '\n压测机在运行期间没有达到上限，结果可以按被测系统的表现解读。'


def format_for_prompt(evidence: ExecutionEvidence) -> str:
    from app.services.analysis_grounding import is_public_demo, public_demo_note, succeeded_request_note
    load = evidence.configured_load
    owns_target = not is_public_demo(evidence.target_hosts)
    return '\n\n'.join(filter(None, [
        f'## 配置负载（这次运行的 JMX；登记值不同时以这里为准）\n{json.dumps(load, ensure_ascii=False)}' if load else '',
        evidence.load_note or '',
        _rate_limit_note(evidence.run, load, evidence.server_metrics),
        succeeded_request_note(evidence.request_outcomes),
        public_demo_note(evidence.target_hosts, load),
        _format_planned_load(evidence.planned_load),
        _format_pacing(evidence.throughput_cap),
        _format_unrun(evidence.unrun_requests),
        _format_plan_issues(evidence.plan_issues),
        _format_load_generator(evidence.load_generator),
        requirement_service.format_for_prompt(evidence.requirements),
        run_diagnostics.format_for_prompt(evidence.run),
        _format_streaming_metrics(evidence.streaming_metrics),
        baseline_compare.format_for_prompt(evidence.baseline),
        server_metrics.format_for_prompt(evidence.server_metrics, operator_owns_target=owns_target),
        _format_git(evidence.git_context),
    ]))


def _format_planned_load(groups: list[dict]) -> str:
    if not groups:
        return ''
    return ('## planned_load（测试计划实际的线程组，负载是否符合预期以此为准）\n'
            + json.dumps(groups, ensure_ascii=False, separators=(',', ':'))
            + '\ndelay_seconds 是开始时间，duration_seconds 是持续时间，各线程组叠加后就是预期的线程曲线。')


def _format_pacing(cap: Optional[float]) -> str:
    if not cap:
        return ''
    return (f'## 计划的吞吐上限\n计划里的吞吐定时器把总吞吐限制在约 {cap:g} 请求/秒。实测吞吐接近这个值时，'
            '是计划在限速，不能当作服务端的处理上限，也不要据此提出"服务端到顶"的假设。')


def _format_unrun(labels: list[str]) -> str:
    if not labels:
        return ''
    return ('## 计划里有、这次却没有任何结果的请求\n' + '、'.join(labels)
            + '\n它们没有被执行（常见原因：前面的请求失败后线程按计划停止，或控制器跳过了它们）。'
            '不要说其余请求是"唯一被测的接口"，也不要对这些请求的性能下结论。')


def _format_plan_issues(issues: list[dict]) -> str:
    if not issues:
        return ''
    lines = '\n'.join(f"- {issue['message']}" for issue in issues)
    return f'## 测试计划本身的问题（程序检查）\n{lines}\n解读结果时要考虑这些问题，例如断言失效时错误率可能偏低。'


def comparison_values(evidence: Optional[ExecutionEvidence]) -> list[float]:
    """Numbers the analysis may quote from other runs and from the requirements."""
    if evidence is None:
        return []
    values = [item.expected for item in evidence.requirements.items]
    for load in (evidence.configured_load, evidence.recorded_load):
        if load:
            values += [load.get(key) for key in CONFIGURED_LOAD_FIELDS]
    if evidence.throughput_cap:
        values.append(evidence.throughput_cap)  # The plan's own limit may be quoted.
    for comparison in ((evidence.baseline or {}).get('baseline'), (evidence.baseline or {}).get('previous')):
        for row in [*((comparison or {}).get('deltas') or []), *((comparison or {}).get('transactions') or [])]:
            values += [row.get('baseline'), row.get('target')]
    return [float(value) for value in values if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)]


def _format_streaming_metrics(sm: Optional[dict]) -> str:
    if not sm:
        return ''
    pct = sm.get('ttft_percentiles') or {}
    lines = [
        f"## 流式 / AI 协议指标（{sm.get('kind', 'llm_sse')}，确定性计算）",
        f"- 总流数 {sm.get('total_streams', 0)}，完成 {sm.get('completed_streams', 0)}，"
        f"中断 {sm.get('interrupted_streams', 0)}（流中断率 {sm.get('stream_interruption_rate', 0)}%）",
        (
            f"- TTFT: P50 {pct.get('p50')}ms / P95 {pct.get('p95')}ms / P99 {pct.get('p99')}ms / "
            f"平均 {sm.get('ttft_avg_ms')}ms"
            if sm.get('ttft_avg_ms') is not None
            else "- TTFT: 未测得"
        ),
    ]
    if sm.get('tpot_avg_ms') is not None:
        lines.append(f"- TPOT: 平均 {sm.get('tpot_avg_ms')}ms，P95 {sm.get('tpot_p95_ms')}ms")
    if sm.get('total_output_tokens'):
        lines.append(
            f"- Token 吞吐: {sm.get('tokens_per_sec', 0)} tok/s（总输出 {sm.get('total_output_tokens')} tokens）"
        )
    if sm.get('protocol_errors'):
        lines.append(f"- 协议错误分布: {json.dumps(sm['protocol_errors'], ensure_ascii=False)}")
    return '\n'.join(lines)


def _format_git(git_meta: Optional[dict]) -> str:
    from app.services import git_context as git_context_service
    return git_context_service.format_for_prompt(git_meta)
