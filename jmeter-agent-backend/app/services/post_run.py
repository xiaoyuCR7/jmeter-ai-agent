"""What every finished run gets, whatever started it: a report, its archive and a place in the history.

The lifecycle calls ``finish_run`` for runs from the Web, agents, the scheduler and imports alike,
so a run's history does not depend on the button that started it.
"""
import asyncio
import anyio
import contextvars
import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from app.core.config import settings
from app.core.text import tr
from app.models.schemas import ReportAnalysis, TestExecutionInfo, TestExecutionStatus
from app.services.ai import usage
from app.services.ai.analyzer import TestAnalyzer, check_numbers

_DEFAULT_TEST_ANALYZER = TestAnalyzer
from app.services.execution_lifecycle import execution_lifecycle
from app.services.storage import store

logger = logging.getLogger(__name__)


MARKDOWN = {
    'zh-CN': {
        'title': 'AI 性能测试分析报告', 'id': '执行ID', 'time': '生成时间', 'status': '分析状态', 'none': '无',
        'overall_assessment': '整体评估', 'key_findings': '关键发现', 'limitations': '分析限制',
        'specific_issues': '具体问题定位', 'timeline_analysis': '性能时间线分析', 'resource_bottlenecks': '资源瓶颈推断',
        'performance_bottlenecks': '性能瓶颈点', 'error_analysis': '错误根因分析', 'recommendations': '优化建议',
        'improvement_plan': '分步改进计划', 'risk_areas': '风险区域', 'conclusion': '最终结论', 'follow_ups': '追问',
        'corrected': '初稿有 {n} 处数字不符，已让模型改写。',
        'mismatch': '有数字与实测不符，请以原始指标为准：{wrong}。', 'mismatch_item': '{metric} 写的是 {claimed}，实测 {actual}',
        'joiner': '；',
        'verified': '已核对文中 {n} 处指标数字，均与实测相符；解释性内容仍是推测，不等于已验证根因。',
        'unverified': 'AI文本尚未逐项事实核验，请结合原始指标；推测不等于已验证根因。'},
    'en': {
        'title': 'AI Performance Test Analysis', 'id': 'Execution ID', 'time': 'Generated', 'status': 'Analysis status',
        'none': 'None', 'overall_assessment': 'Overall assessment', 'key_findings': 'Key findings',
        'limitations': 'Limitations', 'specific_issues': 'Specific issues', 'timeline_analysis': 'Timeline',
        'resource_bottlenecks': 'Resource bottlenecks (inferred)', 'performance_bottlenecks': 'Performance bottlenecks',
        'error_analysis': 'Errors', 'recommendations': 'Recommendations', 'improvement_plan': 'Step-by-step plan',
        'risk_areas': 'Risks', 'conclusion': 'Conclusion', 'follow_ups': 'Follow-up questions',
        'corrected': 'The first draft had {n} numbers that did not match; the model rewrote it. ',
        'mismatch': 'Some numbers do not match the measurements; trust the raw metrics: {wrong}.',
        'mismatch_item': '{metric} written as {claimed}, measured {actual}', 'joiner': '; ',
        'verified': ('All {n} metric numbers in the text match the measurements; explanations are still '
                     'hypotheses, not verified causes.'),
        'unverified': ('The text has not been fact-checked number by number; read it with the raw metrics. '
                       'Hypotheses are not verified causes.')},
}
MARKDOWN_SECTIONS = ('key_findings', 'limitations', 'specific_issues', 'timeline_analysis', 'resource_bottlenecks',
                     'performance_bottlenecks', 'error_analysis', 'recommendations', 'improvement_plan', 'risk_areas')
ALWAYS_SHOWN = {'key_findings', 'performance_bottlenecks', 'error_analysis', 'recommendations'}


def _words(analysis: dict) -> dict:
    return MARKDOWN['en' if analysis.get('language') == 'en' else 'zh-CN']


def _fact_check_note(analysis: dict) -> str:
    check, words = analysis.get('fact_check') or {}, _words(analysis)
    fixed = words['corrected'].format(n=check['corrected_from']) if check.get('corrected_from') else ''
    return fixed + _fact_check_status(analysis, check)


def _fact_check_status(analysis: dict, check: dict) -> str:
    words = _words(analysis)
    if analysis.get('evidence_status') == 'mismatch':
        wrong = words['joiner'].join(words['mismatch_item'].format(**m) for m in check.get('mismatches', []))
        return words['mismatch'].format(wrong=wrong)
    if analysis.get('evidence_status') == 'verified':
        return words['verified'].format(n=check.get('checked', 0))
    return words['unverified']


def _remove_analysis_markdown(execution: TestExecutionInfo) -> bytes | None:
    """Remove the on-disk report and return its bytes so a failed start can put it back.

    A missing file is a successful cleanup. Any other error stops the reanalysis before it is saved.
    """
    report_dir = execution.report_dir
    if not report_dir:
        return None
    path = os.path.join(report_dir, 'ai_analysis.md')
    try:
        data = Path(path).read_bytes()
        os.remove(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise RuntimeError(tr(
            '无法删除旧的分析报告', 'Could not remove the previous analysis report')) from error
    return data


def _atomic_write_bytes(directory: str, filename: str, data: bytes) -> str:
    """Write ``data`` to a temp file in ``directory`` and atomically replace ``filename``."""
    target = os.path.join(directory, filename)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=f'.{filename}.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return target
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _restore_analysis_markdown(execution: TestExecutionInfo, data: bytes | None) -> None:
    if not data or not execution.report_dir:
        return
    try:
        _atomic_write_bytes(execution.report_dir, 'ai_analysis.md', data)
    except OSError as error:
        logger.warning("Could not restore the previous analysis for %s: %s", execution.id, error)


def save_analysis_markdown(report_dir: str, execution_id: str, analysis) -> str:
    """Save AI analysis as a readable Markdown file in the report directory, in the analysis' language.

    Returns the file path, or empty string on failure.
    """
    if not report_dir or not os.path.isdir(report_dir):
        return ""
    try:
        ad = analysis.model_dump() if hasattr(analysis, 'model_dump') else analysis
        w = _words(ad)
        separator = ' ' if ad.get('language') == 'en' else '。'
        md = (f"# {w['title']}\n\n**{w['id']}**: {execution_id}\n"
              f"**{w['time']}**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
              f"**{w['status']}**: {ad.get('analysis_status', 'completed')}{separator}{_fact_check_note(ad)}\n\n---\n\n"
              f"## {w['overall_assessment']}\n\n{ad.get('overall_assessment') or w['none']}\n")
        for key in MARKDOWN_SECTIONS:
            value = ad.get(key)
            if not value and key not in ALWAYS_SHOWN:
                continue
            md += f"\n## {w[key]}\n\n"
            if isinstance(value, str):
                md += value + "\n"
            elif key == 'improvement_plan':
                md += ''.join(f"{i}. {item}\n" for i, item in enumerate(value, 1))
            else:
                md += ''.join(f"- {item}\n" for item in value or [])
        md += f"\n## {w['conclusion']}\n\n{ad.get('conclusion') or w['none']}\n"
        if ad.get('follow_ups'):
            md += f"\n## {w['follow_ups']}\n"
            for item in ad['follow_ups']:
                md += f"\n**{item.get('question')}**\n\n{item.get('answer')}\n"

        return _atomic_write_bytes(report_dir, "ai_analysis.md", md.encode("utf-8"))
    except Exception:
        return ""


async def _analysis_evidence_bundle(execution):
    """Return (evidence_text, verdict, comparison_numbers, recalled_experience_ids)."""
    from app.services.evidence import build_evidence, comparison_values, format_for_prompt
    try:
        evidence = await build_evidence(execution, execution.summary)
    except Exception as error:
        logger.warning("Evidence unavailable for analysis of %s: %s", execution.id, error)
        return "", None, [], []
    req = evidence.requirements
    verdict = {"verdict": req.verdict, "passed": req.passed, "failed": req.failed, "missing": req.missing}
    from app.services.ai.analysis_context import recall
    remembered = await recall(execution)
    return (
        format_for_prompt(evidence) + remembered.text,
        verdict,
        [*comparison_values(evidence), *remembered.numbers],
        list(remembered.experience_ids or []),
    )


async def analysis_evidence(execution):
    """The same requirement verdicts, baseline comparison and server metrics the report shows."""
    text, verdict, numbers, _ = await _analysis_evidence_bundle(execution)
    return text, verdict, numbers


def _cite_referenced_experiences(analysis: ReportAnalysis, experience_ids: list[str]) -> None:
    """Increment cited_count only for recalled lessons actually referenced in a completed report."""
    if not experience_ids or getattr(analysis, 'analysis_status', '') != 'completed':
        return
    from app.services.ai.memory import experience
    parts = [
        analysis.overall_assessment or '',
        analysis.timeline_analysis or '',
        analysis.conclusion or '',
        *(analysis.key_findings or []),
        *(analysis.performance_bottlenecks or []),
        *(analysis.error_analysis or []),
        *(analysis.recommendations or []),
        *(analysis.risk_areas or []),
        *(getattr(analysis, 'improvement_plan', None) or []),
        *(getattr(analysis, 'specific_issues', None) or []),
        *(getattr(analysis, 'resource_bottlenecks', None) or []),
    ]
    report_text = '\n'.join(str(p) for p in parts).lower()
    if not report_text.strip():
        return
    matched = []
    for doc_id in experience_ids:
        doc = experience.lesson_store.get(doc_id)
        if doc is None:
            continue
        if doc.title.lower() in report_text or doc.id[:8].lower() in report_text:
            matched.append(doc)
    if matched:
        experience.cite(matched)


HYPOTHESIS_MAX_AGE_DAYS = 30


async def record_facts(execution: TestExecutionInfo):
    """Give later analyses a measured history, and check the project's hypotheses waiting for a run like this."""
    from app.services.ai.analysis_context import run_context
    from app.services.ai.memory import fact_ledger, hypothesis_ledger
    from app.services.ai.memory.provenance import load_execution_scope
    jtl_path = os.path.join(execution.report_dir or '', 'result.jtl')
    scope = await load_execution_scope(execution.id)
    if not scope or not os.path.isfile(jtl_path):
        return
    snapshot = execution.context_snapshot or {}
    config = snapshot.get('test_config') or {}
    git_info = snapshot.get('git') or snapshot.get('git_context') or {}
    git_sha = (
        str(git_info.get('git_sha') or git_info.get('head_sha') or git_info.get('sha') or '').strip()
        if isinstance(git_info, dict) else ''
    ) or 'unknown'
    fact = await asyncio.to_thread(
        fact_ledger.compute_from_summary, summary=execution.summary, execution_id=execution.id, jtl_path=jtl_path,
        module=execution.test_plan_id, version=git_sha, test_type=config.get('test_type', ''))
    fact.context_scope = scope
    for key, value in run_context(execution).items():
        setattr(fact, key, value)
    if await fact_ledger.save(fact):
        if fact.project_id:
            await hypothesis_ledger.evaluate_project_hypotheses(fact.project_id, execution.id)
            await hypothesis_ledger.expire(fact.project_id, HYPOTHESIS_MAX_AGE_DAYS)
        await record_hypotheses(execution, fact)


async def record_hypotheses(execution: TestExecutionInfo, fact):
    """Report explanations join the ledger as untested, so a later run can settle them."""
    if not getattr(execution, 'ai_analysis', None):
        return
    from app.models.schemas import Hypothesis, HypothesisCategory, HypothesisStatus
    from app.services.ai.memory import hypothesis_ledger, prediction
    from app.services.ai.memory.hypothesis_ledger import REF_LENGTH, HypothesisUpdateConflict
    labels = set(fact.per_label or {})
    # Reports of a plan run again and again restate the same claim; the newest wording replaces the open one,
    # found by the number the report quotes or, failing that, by making the same prediction.
    open_hypotheses = [hyp for hyp in await hypothesis_ledger.list_for_project(
        fact.project_id, status=HypothesisStatus.UNTESTED, limit=200) if hyp.source_execution_id != execution.id]
    by_ref = {hyp.hypothesis_id[:REF_LENGTH]: hyp for hyp in open_hypotheses}
    open_claims = {}
    for hyp in open_hypotheses:
        if hyp.module == fact.module and hyp.prediction:
            open_claims.setdefault((hyp.category, prediction.signature(hyp.prediction)), []).append(hyp)
    replaced = set()
    # A re-analysis rewrites this run's report: what its earlier report proposed and no run has settled
    # gives way to the new one, or the ledger keeps two reports' claims about one run.
    earlier_own = {hyp.hypothesis_id: hyp for hyp in await hypothesis_ledger.list_for_project(
        fact.project_id, status=HypothesisStatus.UNTESTED, limit=200) if hyp.source_execution_id == execution.id}

    def hypothesis_id_for(statement: str) -> str:
        return hashlib.sha256(json.dumps([execution.id, statement], ensure_ascii=False).encode()).hexdigest()

    # Grounding can hide a hypothesis the model wrote again. That is not the model withdrawing it.
    from app.services.analysis_grounding import hypotheses_hidden_by_grounding
    for item in hypotheses_hidden_by_grounding(execution.ai_analysis):
        statement = str(item.get('statement') or '').strip()
        if statement:
            earlier_own.pop(hypothesis_id_for(statement), None)
    for item in (execution.ai_analysis.hypotheses if execution.ai_analysis else []):
        statement = str(item.get('statement') or '').strip()
        if not statement:
            continue
        try:
            category = HypothesisCategory(item.get('category'))
        except ValueError:
            category = HypothesisCategory.BOTTLENECK
        # Without a checkable prediction it waits for a person to decide it on the report page.
        expected = prediction.normalize(item.get('prediction'), labels)
        hypothesis_id = hypothesis_id_for(statement)
        earlier_own.pop(hypothesis_id, None)  # Said again in the same words: it stays.
        await hypothesis_ledger.add(Hypothesis(
            hypothesis_id=hypothesis_id,
            source_execution_id=execution.id, module=fact.module, version=fact.version, test_type=fact.test_type,
            category=category, statement=statement, confidence=0.5, status=HypothesisStatus.UNTESTED,
            testable_prediction=str(item.get('testable_prediction') or '') or None,
            prediction=expected, project_id=fact.project_id), if_absent=True)
        same = open_claims.pop((category, prediction.signature(expected)), []) if expected else []
        quoted = by_ref.get(str(item.get('replaces') or '').strip()[:REF_LENGTH])
        for old in ([quoted] if quoted else []) + same:
            if old.hypothesis_id in replaced:
                continue
            replaced.add(old.hypothesis_id)
            why = (tr('更新了这条假设', 'updates this hypothesis') if old is quoted
                   else tr('提出了同样的预测', 'makes the same prediction'))
            try:
                await hypothesis_ledger.update_status(
                    old.hypothesis_id, HypothesisStatus.DEPRECATED,
                    notes=tr(f'运行 {execution.id[:8]} 的报告{why}，以新的为准',
                             f'The report of run {execution.id[:8]} {why}; the newer one stands'),
                    expected_status=HypothesisStatus.UNTESTED)
            except HypothesisUpdateConflict:
                pass  # A run or a person settled it meanwhile; that answer stands.
    for old in earlier_own.values():
        try:
            await hypothesis_ledger.update_status(
                old.hypothesis_id, HypothesisStatus.DEPRECATED,
                notes=tr('这次运行的报告重新生成了，以新报告为准',
                         "This run's report was written again; the new report stands"),
                expected_status=HypothesisStatus.UNTESTED)
        except HypothesisUpdateConflict:
            pass


_defer_analysis_event: contextvars.ContextVar[bool] = contextvars.ContextVar('_defer_analysis_event', default=False)
_reanalysis_owner: contextvars.ContextVar[tuple | None] = contextvars.ContextVar('_reanalysis_owner', default=None)


class _ReanalysisSuperseded(Exception):
    pass


async def _write_analysis(execution: TestExecutionInfo, ai_model, lang=None) -> bool:
    """An analysis that fails is recorded on the analysis; the report stays usable.

    Returns True when analysis was produced, or False when skipped cleanly in Zero-LLM-Key mode.
    """
    if TestAnalyzer is _DEFAULT_TEST_ANALYZER and not _has_usable_llm_config(ai_model):
        logger.info(
            "Zero-LLM-Key mode skipped backend post-run LLM analysis for %s; external MCP client handles analysis.",
            execution.id,
        )
        return False
    execution.ai_analysis = await analysis_for(execution, ai_model, lang)
    if not _defer_analysis_event.get():
        await asyncio.to_thread(save_analysis_markdown, execution.report_dir, execution.id, execution.ai_analysis)
        await execution_lifecycle.emit('analysis_completed', execution)
    return True


async def analysis_for(execution: TestExecutionInfo, ai_model=None, lang=None) -> ReportAnalysis:
    """The report's analysis of a finished run, with its numbers checked and its token use; saves nothing."""
    from app.core.lang_utils import report_lang
    with usage.metered() as used:
        analysis = await _analyse(execution, ai_model, report_lang(lang))
    if used['calls']:
        analysis.usage = used
        logger.info("Analysis of %s used %s", execution.id, used)
    return analysis


async def _analyse(execution: TestExecutionInfo, ai_model, lang: str) -> ReportAnalysis:
    # Runs that finish together queue here instead of all calling the model at once.
    from app.services.ai.agent.base import agent_slot
    async with agent_slot(wait_seconds=None, background=True):
        owner = _reanalysis_owner.get()
        if owner is not None and owner[0] == execution.id:
            live = store.peek_execution(execution.id) if hasattr(store, 'peek_execution') else await store.get_execution_full(execution.id)
            if (
                live is None
                or live.project_id != owner[1]
                or live.test_plan_id != owner[2]
                or live.start_time != owner[3]
            ):
                raise _ReanalysisSuperseded()
        return await _analyse_now(execution, ai_model, lang)


def _ground_analysis(analysis: ReportAnalysis, execution: TestExecutionInfo, jmx_bytes: bytes,
                     test_config: dict) -> ReportAnalysis:
    """Drop claims that contradict succeeded planned requests or a public demo target."""
    from app.services.analysis_grounding import ground_report, request_outcomes, target_hosts
    try:
        snapshot = execution.context_snapshot if isinstance(execution.context_snapshot, dict) else None
        return ground_report(
            analysis, outcomes=request_outcomes(execution.summary, jmx_bytes),
            hosts=target_hosts(snapshot, jmx_bytes), load=test_config)
    except Exception as error:
        logger.warning("Analysis grounding skipped for %s: %s", execution.id, type(error).__name__)
        return analysis


_MAX_JMX_READ_BYTES = 10 * 1024 * 1024


def _read_jmx_bytes_bounded(jmx_path: str, max_bytes: int = _MAX_JMX_READ_BYTES) -> bytes:
    try:
        with open(jmx_path, 'rb') as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            logger.warning("JMX file %s exceeds %d bytes; skipping JMX read for analysis", jmx_path, max_bytes)
            return b''
        return data
    except OSError:
        return b''


async def _analyse_now(execution: TestExecutionInfo, ai_model, lang: str) -> ReportAnalysis:
    from app.services.evidence import resolve_run_load
    snapshot_config = (execution.context_snapshot or {}).get('test_config') or {}
    jmx_path = execution.get('jmx_path') if isinstance(execution, dict) else getattr(execution, 'jmx_path', None)
    jmx_bytes = await asyncio.to_thread(_read_jmx_bytes_bounded, jmx_path) if jmx_path else b''
    test_config, _load_note = resolve_run_load(jmx_bytes, snapshot_config)
    try:
        analyzer = TestAnalyzer(model_type=ai_model)  # None: the factory picks the default model
        evidence_text, verdict, comparison_numbers, recalled_exp_ids = await _analysis_evidence_bundle(execution)
        analysis = await analyzer.analyze(
            summary_data=execution.summary.model_dump(), test_config=test_config,
            test_type=test_config.get("test_type", "unknown"), evidence_text=evidence_text, lang=lang)
        analysis.requirements_verdict = verdict
        analysis = _ground_analysis(analysis, execution, jmx_bytes, test_config)
        analysis = check_numbers(analysis, execution.summary, execution.id, comparison_numbers)
        if analysis.evidence_status == 'mismatch':
            # One rewrite with the wrong numbers named; kept only if it gets more of them right.
            wrong = (analysis.fact_check or {}).get('mismatches') or []
            rewritten = await analyzer.correct_numbers(wrong)
            if rewritten is not None:
                rewritten.requirements_verdict = verdict
                rewritten = _ground_analysis(rewritten, execution, jmx_bytes, test_config)
                rewritten = check_numbers(rewritten, execution.summary, execution.id, comparison_numbers)
                if len((rewritten.fact_check or {}).get('mismatches', [])) < len(wrong):
                    if rewritten.fact_check is None:
                        rewritten.fact_check = {}
                    rewritten.fact_check['corrected_from'] = len(wrong)
                    analysis = rewritten
        if recalled_exp_ids:
            try:
                await asyncio.to_thread(_cite_referenced_experiences, analysis, recalled_exp_ids)
            except Exception as cite_err:
                logger.warning("Failed to record cited experiences for %s: %s", execution.id, cite_err)
        return analysis
    except Exception as error:
        logger.warning("AI analysis failed for %s: %s", execution.id, error)
        return ReportAnalysis(
            analysis_status='failed', overall_assessment=f"AI analysis failed: {error}",
            conclusion="AI analysis did not finish" if lang == 'en' else "AI 分析未完成", language=lang)


_reanalyses: dict[str, asyncio.Task] = {}
_starting_reanalyses: set[str] = set()


def interrupted() -> str:
    return tr('后端重启时分析被中断', 'The analysis was interrupted when the backend restarted')




async def _reanalyze(execution: TestExecutionInfo, ai_model, lang=None):
    persisted = False
    should_emit = False
    produced = None
    def _same_execution(candidate) -> bool:
        return (
            candidate is not None
            and candidate.project_id == execution.project_id
            and candidate.test_plan_id == execution.test_plan_id
            and candidate.start_time == execution.start_time
        )

    try:
        owner_token = _reanalysis_owner.set((execution.id, execution.project_id, execution.test_plan_id, execution.start_time))
        token = _defer_analysis_event.set(True)
        try:
            produced = await _write_analysis(execution, ai_model, lang)
        except _ReanalysisSuperseded:
            logger.info("Reanalysis aborted before model call because execution %s was deleted or replaced", execution.id)
            return
        finally:
            _defer_analysis_event.reset(token)
            _reanalysis_owner.reset(owner_token)
        if produced is False:
            execution.report_status = 'skipped'
            execution.report_error = tr('未配置可用 AI 模型凭据，已跳过分析', 'No usable AI model credentials configured; analysis skipped')
        else:
            execution.report_status = 'completed'
        current = await store.get_execution_full(execution.id)
        same_execution = _same_execution(current)
        if same_execution:
            execution.storage_version = current.storage_version
            from app.services.execution_lifecycle import persist_execution
            await persist_execution(execution)
            persisted = True
            if produced is not False and execution.ai_analysis is not None:
                await asyncio.to_thread(save_analysis_markdown, execution.report_dir, execution.id, execution.ai_analysis)
            # Deprecate omitted hypotheses only after the replacement report is stored.
            if same_execution and produced is not False and _same_execution(await store.get_execution_full(execution.id)):
                try:
                    from app.services.ai.memory import fact_ledger
                    fact = await fact_ledger.load(execution.id)
                    if (
                        fact
                        and fact.project_id == execution.project_id
                        and fact.module == execution.test_plan_id
                        and _same_execution(await store.get_execution_full(execution.id))
                    ):
                        await record_hypotheses(execution, fact)
                except Exception as error:
                    logger.warning("Hypothesis recording failed during reanalysis for %s: %s", execution.id, error)
        elif current is not None:
            # Execution ID was reused by a replacement run after deletion; do not overwrite its report dir or DB row.
            persisted = True
        should_emit = (
            (produced is not False)
            and (execution.ai_analysis is not None)
            and same_execution
            and persisted
            and _same_execution(await store.get_execution_full(execution.id))
        )
    except asyncio.CancelledError:
        execution.report_status, execution.report_error = 'failed', interrupted()
        raise
    except Exception as error:
        logger.warning("Re-analysis failed for %s: %s", execution.id, error)
        execution.report_status, execution.report_error = 'failed', str(error)
    finally:
        if _reanalyses.get(execution.id) is asyncio.current_task():
            _reanalyses.pop(execution.id, None)
        if not persisted:
            # Read the version again: follow-up questions are not allowed meanwhile, but a delete is.
            with anyio.CancelScope(shield=True):
                current = await store.get_execution_full(execution.id)
                if _same_execution(current):
                    execution.storage_version = current.storage_version
                    from app.services.execution_lifecycle import persist_execution
                    try:
                        await persist_execution(execution)
                        if produced is True and execution.ai_analysis is not None:
                            await asyncio.to_thread(save_analysis_markdown, execution.report_dir, execution.id, execution.ai_analysis)
                    except Exception as error:
                        logger.warning("Re-analysis result not saved for %s: %s", execution.id, error)
    if should_emit:
        await execution_lifecycle.emit('analysis_completed', execution)


async def start_reanalysis(
    execution_id: str,
    ai_model=None,
    lang=None,
    *,
    expected_project_id: str | None = None,
    expected_test_plan_id: str | None = None,
) -> TestExecutionInfo:
    """Write the run's AI analysis again in the background; the report page polls report_status."""
    from app.services.execution_lifecycle import persist_execution
    current = await store.get_execution_full(execution_id)
    if current is None:
        raise LookupError(execution_id)
    if (
        (expected_project_id is not None and current.project_id != expected_project_id)
        or (expected_test_plan_id is not None and current.test_plan_id != expected_test_plan_id)
    ):
        raise LookupError(execution_id)
    if current.status != TestExecutionStatus.COMPLETED or not current.summary:
        raise ValueError(tr('只有成功完成并有结果的运行才能分析',
                            'Only a run that completed and has results can be analysed'))
    if current.report_status == 'running' or execution_id in _reanalyses or execution_id in _starting_reanalyses:
        raise RuntimeError(tr('这次运行的分析还在进行', 'This run is still being analysed'))
    _starting_reanalyses.add(execution_id)
    try:
        execution = current.model_copy(deep=True)
        execution.report_status, execution.report_error = 'running', None
        # A previous failed or invalid analysis must not stay visible while the new one runs.
        clearing_failed = (
            execution.ai_analysis is not None and execution.ai_analysis.analysis_status in ('failed', 'invalid')
        )
        previous_markdown = await asyncio.to_thread(_remove_analysis_markdown, execution) if clearing_failed else None
        if clearing_failed:
            execution.ai_analysis = None
        try:
            await persist_execution(execution)
        except BaseException:
            if clearing_failed:
                latest = await store.get_execution_full(execution_id)
                if (
                    latest is not None
                    and latest.project_id == execution.project_id
                    and latest.test_plan_id == execution.test_plan_id
                    and latest.start_time == execution.start_time
                ):
                    await asyncio.to_thread(_restore_analysis_markdown, execution, previous_markdown)
            raise
        _reanalyses[execution_id] = asyncio.create_task(_reanalyze(execution, ai_model, lang))
        return execution
    finally:
        _starting_reanalyses.discard(execution_id)


async def stop_reanalyses():
    tasks = list(_reanalyses.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def recover_interrupted():
    """A restart ends any analysis in flight; without this the report would say it is still running."""
    from app.services.execution_lifecycle import TERMINAL, persist_execution
    for execution in list(store.executions.values()):
        if execution.report_status == 'running' and execution.status in TERMINAL:
            try:
                execution = ((await store.get_execution_full(execution.id)) or execution).model_copy(deep=True)  # Whole, to be saved.
                execution.report_status, execution.report_error = 'failed', interrupted()
                await persist_execution(execution)
            except Exception as error:
                logger.warning("Could not mark %s as interrupted: %s", execution.id, error)


def is_capacity_step(execution) -> bool:
    purpose = (getattr(execution, 'context_snapshot', None) or {}).get('purpose') or {}
    return purpose.get('kind') == 'capacity'


def _has_usable_llm_config(ai_model=None) -> bool:
    """Return True when a configured, enabled AI model has the credentials it needs."""
    from app.core.config import get_all_model_configs, resolve_api_key
    from app.services.ai.providers import AZURE_OPENAI, needs_key

    configs = get_all_model_configs()
    if not isinstance(configs, list):
        return False
    config_map = {c["id"]: c for c in configs if isinstance(c, dict) and c.get("id")}
    model = ai_model or settings.DEFAULT_AI_MODEL
    cfg = config_map.get(model)
    if not cfg and not ai_model:
        cfg = next((c for c in configs if isinstance(c, dict) and c.get("enabled", True)), None)
    if not cfg or not cfg.get("enabled", True):
        return False
    api_key = resolve_api_key(cfg.get("api_key"))
    try:
        if not api_key and needs_key(cfg):
            return False
    except ValueError:
        return False
    if cfg.get("adapter_type") == AZURE_OPENAI and not cfg.get("api_base"):
        return False
    return True


async def finish_run(execution: TestExecutionInfo, ai_model=None):
    """AUTO_ANALYSIS_ENABLED saves the model calls; the measured history is kept either way.

    A capacity step gets no report of its own: the search writes one when it ends, on the step that decided it.
    In headless Zero-LLM-Key deployments, post-run LLM analysis is skipped cleanly without marking
    report_status as failed, while deterministic fact recording still runs.
    """
    if execution.status != TestExecutionStatus.COMPLETED or not execution.summary:
        return
    analysis_written = False
    if settings.AUTO_ANALYSIS_ENABLED and not is_capacity_step(execution):
        if settings.DEPLOY_MODE == 'headless' and not _has_usable_llm_config(ai_model):
            logger.info(
                "Zero-LLM-Key mode skipped backend post-run LLM analysis for %s; external MCP client handles analysis.",
                execution.id,
            )
        else:
            prev_analysis = getattr(execution, 'ai_analysis', None)
            token = _defer_analysis_event.set(True)
            try:
                await _write_analysis(execution, ai_model)
            finally:
                _defer_analysis_event.reset(token)
            analysis_written = getattr(execution, 'ai_analysis', None) is not None and (
                getattr(execution, 'ai_analysis', None) is not prev_analysis
            )
            persisted_ok = True
            if analysis_written:
                try:
                    current = await store.get_execution_full(execution.id)
                except Exception as error:
                    current = await asyncio.to_thread(store.get_execution, execution.id)
                    if current is None and execution.id in store.executions:
                        persisted_ok = False
                    logger.warning("Post-run analysis lookup skipped for %s: %s", execution.id, error)
                if current is not None:
                    if hasattr(execution, 'storage_version') and hasattr(current, 'storage_version'):
                        execution.storage_version = current.storage_version
                    from app.services.execution_lifecycle import persist_execution
                    try:
                        await persist_execution(execution)
                    except Exception as error:
                        persisted_ok = False
                        logger.warning("Post-run analysis persist skipped for %s: %s", execution.id, error)
                elif execution.id in store.executions:
                    persisted_ok = False
            analysis_written = analysis_written and persisted_ok
            if analysis_written:
                await asyncio.to_thread(save_analysis_markdown, execution.report_dir, execution.id, execution.ai_analysis)
    try:
        await record_facts(execution)
    except Exception as error:
        logger.warning("Fact recording skipped for %s: %s", execution.id, error)
    if analysis_written:
        await execution_lifecycle.emit('analysis_completed', execution)


async def backfill_memory():
    """Runs recorded before facts carried a project and load get them, so they join project history."""
    from app.services.ai.analysis_context import run_context
    from app.services.ai.memory import fact_ledger, hypothesis_ledger
    if not store.executions:
        return
    # Only the runs still waiting for it: every run's plan used to be read again at every start.
    waiting = await fact_ledger.without_project() | await hypothesis_ledger.without_project()
    updated = 0
    for execution in list(store.executions.values()) if waiting else []:
        if (execution.id not in waiting or execution.status != TestExecutionStatus.COMPLETED
                or not execution.context_snapshot):
            continue
        try:
            context = await asyncio.to_thread(run_context, execution)
            if not context['project_id']:
                continue
            if await fact_ledger.annotate(execution.id, only_missing=True, **context):
                updated += 1
            await hypothesis_ledger.assign_project(execution.id, context['project_id'])
        except Exception as error:
            logger.warning('Memory backfill skipped %s: %s', execution.id, error)
    if updated:
        logger.info('Added project and load to %d earlier runs', updated)
