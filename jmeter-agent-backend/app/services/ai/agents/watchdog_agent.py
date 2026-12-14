import json
import hashlib
"""Code-level read-only WatchdogAgent for proactive regression triage and Git diff attribution.

Architectural invariants:
1. ``build_watchdog_tools()`` hard-asserts every registered tool has ``risk == 'read'`` and
   ``require_confirmation == False`` — any write or execute tool raises ``RuntimeError``.
2. Deterministic-first & Zero-LLM-Key compatible: always produces a structured ``WatchdogReport``
   from computed evidence, CI gate verdicts, and Git diffs even with no LLM key configured.
3. Never triggers JMeter executions directly: only returns ``recommended_verification`` for
   human approval or external orchestration.
"""
import asyncio
import logging
import math
import os
from typing import Any, Optional

from pydantic import BaseModel, Field

from app.core.ids import validate_id
from app.models.schemas import Hypothesis, HypothesisCategory, HypothesisStatus
from app.services import evidence as evidence_service
from app.services import git_context as git_context_service
from app.services.ai.agent.tool_registry import Tool, ToolRegistry
from app.services.ai.memory import fact_ledger, hypothesis_ledger
from app.services.ai.memory.validators import FactValidator
from app.services.storage import store

logger = logging.getLogger(__name__)


class WatchdogReport(BaseModel):
    execution_id: str
    project_id: str
    test_plan_id: Optional[str] = None
    mode: str = 'deterministic'  # 'deterministic' | 'llm_verified'
    gate_status: str = 'unknown'
    gate_reasons: list[str] = Field(default_factory=list)
    summary_metrics: dict[str, Any] = Field(default_factory=dict)
    regression_findings: list[dict[str, Any]] = Field(default_factory=list)
    git_context: Optional[dict[str, Any]] = None
    suspect_commits: list[dict[str, Any]] = Field(default_factory=list)
    root_cause_hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    recommended_verification: Optional[dict[str, Any]] = None
    narrative: str = ''
    fact_validation: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


def build_watchdog_tools(execution=None, *, extra_tools: Optional[list[Tool]] = None) -> ToolRegistry:
    """Build a strictly read-only ToolRegistry for WatchdogAgent.

    Raises ``RuntimeError`` if any tool is not ``risk='read'`` or requires confirmation.
    """
    from app.services.ai.agent.tools.evidence import (
        get_execution_evidence,
        get_execution_gate,
        inspect_git_changes_tool,
    )
    from app.services.ai.agent.tools.run_scope import run_tools

    registry = ToolRegistry(source='watchdog')
    base_tools: list[Tool] = [
        Tool(
            name='get_execution_evidence',
            description='Deterministic evidence for one finished run.',
            parameters={'type': 'object', 'properties': {'execution_id': {'type': 'string'}}, 'required': ['execution_id']},
            handler=get_execution_evidence,
            risk='read',
        ),
        Tool(
            name='get_execution_gate',
            description='CI gate verdict (pass/fail/error) and reasons for one finished run.',
            parameters={'type': 'object', 'properties': {'execution_id': {'type': 'string'}}, 'required': ['execution_id']},
            handler=get_execution_gate,
            risk='read',
        ),
        inspect_git_changes_tool,
    ]
    if execution is not None:
        base_tools.extend(run_tools(execution))
    if extra_tools:
        base_tools.extend(extra_tools)

    for tool in base_tools:
        if tool.risk != 'read' or tool.require_confirmation:
            raise RuntimeError(
                f"WatchdogAgent registry must contain read-only tools only "
                f"(rejected '{tool.name}' with risk='{tool.risk}')"
            )
        registry.register(tool)

    if any(t.risk != 'read' or t.require_confirmation for t in registry.list_tools()):
        raise RuntimeError('WatchdogAgent registry must contain read-only tools only')
    return registry


def _extract_summary_metrics(summary) -> dict[str, Any]:
    percentiles = getattr(summary, 'percentiles', None) or {}
    out: dict[str, Any] = {
        'total_requests': summary.total_requests,
        'avg_response_time': summary.avg_response_time,
        'p50_response_time': percentiles.get('p50'),
        'p90_response_time': percentiles.get('p90'),
        'p95_response_time': summary.p95_response_time if summary.p95_response_time is not None else percentiles.get('p95'),
        'p99_response_time': summary.p99_response_time if summary.p99_response_time is not None else percentiles.get('p99'),
        'max_response_time': summary.max_response_time,
        'error_rate': summary.error_rate,
        'throughput': summary.throughput,
    }
    sm = getattr(summary, 'streaming_metrics', None)
    if sm is not None:
        sm_dict = sm.model_dump() if hasattr(sm, 'model_dump') else (dict(sm) if isinstance(sm, dict) else {})
        ttft_pct = sm_dict.get('ttft_percentiles') if isinstance(sm_dict.get('ttft_percentiles'), dict) else {}
        ttft_p95 = sm_dict.get('ttft_p95_ms')
        if ttft_p95 is None:
            ttft_p95 = ttft_pct.get('p95')
        if ttft_p95 is not None:
            out['ttft_p95_ms'] = ttft_p95
        if sm_dict.get('tpot_avg_ms') is not None:
            out['tpot_avg_ms'] = sm_dict['tpot_avg_ms']
        if sm_dict.get('tokens_per_sec') is not None:
            out['tokens_per_sec'] = sm_dict['tokens_per_sec']
        if sm_dict.get('stream_interruption_rate') is not None:
            out['stream_interruption_rate'] = sm_dict['stream_interruption_rate']
    return out


def _compute_gate(ev: evidence_service.ExecutionEvidence) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if ev.load_generator and ev.load_generator.get('saturated'):
        return 'error', ['Load generator was saturated; metrics measure the generator, not the target']
    req_verdict = ev.requirements.verdict if ev.requirements else 'none'
    if ev.requirements and req_verdict == 'fail':
        for item in ev.requirements.items:
            if item.status == 'fail':
                reasons.append(
                    f"Requirement {item.id} failed ({item.metric} actual={item.actual} vs expected {item.operator} {item.expected})"
                )
    elif req_verdict == 'incomplete':
        reasons.append('One or more performance requirements could not be evaluated (incomplete)')
    baseline_comp = (ev.baseline or {}).get('baseline') if isinstance(ev.baseline, dict) else None
    baseline_verdict = baseline_comp.get('verdict') if isinstance(baseline_comp, dict) else None
    if baseline_verdict in ('regression', 'mixed'):
        reasons.append(f"Baseline comparison verdict: {baseline_verdict} ({baseline_comp.get('summary')})")
    if reasons:
        return 'fail', reasons
    if req_verdict == 'none' and not baseline_verdict:
        return 'unconfigured', ['Neither performance requirements nor a baseline are recorded for this run']
    return 'pass', ['All evaluated requirements and baseline checks passed']


def _collect_regressions(ev: evidence_service.ExecutionEvidence) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    baseline_comp = (ev.baseline or {}).get('baseline') if isinstance(ev.baseline, dict) else None
    if isinstance(baseline_comp, dict):
        raw_deltas = baseline_comp.get('deltas')
        for delta in raw_deltas if isinstance(raw_deltas, list) else []:
            if isinstance(delta, dict) and delta.get('is_regression'):
                findings.append({
                    'kind': 'baseline_overall_regression',
                    'metric': delta.get('metric'),
                    'baseline': delta.get('baseline'),
                    'target': delta.get('target'),
                    'delta_pct': delta.get('delta_pct'),
                })
        raw_txns = baseline_comp.get('transactions')
        for txn in raw_txns if isinstance(raw_txns, list) else []:
            if isinstance(txn, dict) and txn.get('is_regression'):
                findings.append({
                    'kind': 'baseline_transaction_regression',
                    'label': txn.get('label'),
                    'metric': txn.get('metric'),
                    'baseline': txn.get('baseline'),
                    'target': txn.get('target'),
                    'delta_pct': txn.get('delta_pct'),
                })
    if ev.requirements:
        for item in ev.requirements.items:
            if item.status == 'fail':
                findings.append({
                    'kind': 'requirement_failure',
                    'requirement_id': item.id,
                    'transaction': item.transaction,
                    'matched_labels': list(getattr(item, 'matched_labels', None) or []),
                    'metric': item.metric,
                    'actual': item.actual,
                    'expected': item.expected,
                    'operator': item.operator,
                })
    return findings


def _build_git_correlation(
    execution,
    ev: evidence_service.ExecutionEvidence,
    *,
    repo_root: Optional[str] = None,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
    snapshot = execution.context_snapshot if isinstance(execution.context_snapshot, dict) else {}
    git_meta = dict(snapshot.get('git') or {}) if isinstance(snapshot.get('git'), dict) else {}

    # Check if baseline execution has a distinct git_sha
    baseline_comp = (ev.baseline or {}).get('baseline') if isinstance(ev.baseline, dict) else None
    base_exec_id = baseline_comp.get('execution_id') if isinstance(baseline_comp, dict) else None
    base_sha = git_meta.get('base_sha') or ''
    if not base_sha and isinstance(base_exec_id, str) and base_exec_id:
        base_exec = store.get_execution(base_exec_id) or store.executions.get(base_exec_id)
        if base_exec is not None and isinstance(base_exec.context_snapshot, dict):
            base_git = base_exec.context_snapshot.get('git') or {}
            if isinstance(base_git, dict) and base_git.get('git_sha'):
                base_sha = str(base_git['git_sha'])

    head_sha = str(git_meta.get('git_sha') or '')
    if base_sha:
        git_meta['base_sha'] = base_sha
    if head_sha and (not git_meta.get('changed_files') or (base_sha and base_sha != head_sha and not git_meta.get('diff_stat'))):
        try:
            inspected = git_context_service.inspect_git_changes(
                head_sha=head_sha,
                base_sha=base_sha or None,
                repo_root=repo_root,
            )
            inspected_dict = inspected.model_dump()
            for k, v in inspected_dict.items():
                if k == 'diff_excerpt':
                    continue
                if v and not git_meta.get(k):
                    git_meta[k] = v
        except Exception as err:
            logger.debug('Local git inspection skipped for %s: %s', execution.id, err)

    git_meta.pop('diff_excerpt', None)
    if not git_meta:
        return None, []

    suspects: list[dict[str, Any]] = []
    if git_meta.get('git_sha') or git_meta.get('changed_files'):
        suspects.append({
            'git_sha': git_meta.get('git_sha', ''),
            'base_sha': git_meta.get('base_sha', ''),
            'pr_number': git_meta.get('pr_number'),
            'commit_message': git_meta.get('commit_message', ''),
            'changed_files': list(git_meta.get('changed_files') or []),
            'diff_stat': git_meta.get('diff_stat', ''),
        })
    return git_meta, suspects


class WatchdogAgent:
    """Code-level read-only triage agent that correlates regressions with Git diffs."""

    def __init__(self, adapter=None, *, extra_tools: Optional[list[Tool]] = None):
        self._adapter = adapter
        self._extra_tools = extra_tools or []

    async def investigate(
        self,
        execution_id: str,
        *,
        deterministic_only: bool = False,
        repo_root: Optional[str] = None,
        persist_hypotheses: bool = True,
    ) -> WatchdogReport:
        validate_id(execution_id)
        try:
            execution = await store.get_execution_full(execution_id)
        except Exception:
            execution = None
        if execution is None:
            execution = store.peek_execution(execution_id)
        if execution is None:
            raise LookupError(f'Execution not found: {execution_id}')
        if not execution.summary or not execution.summary.total_requests:
            raise ValueError('Execution has no usable parsed report yet')

        # Enforce read-only tool boundary on every investigation.
        registry = build_watchdog_tools(execution, extra_tools=self._extra_tools)
        _ = registry.list_tools()

        ev = await evidence_service.build_evidence(execution, execution.summary)
        summary_metrics = _extract_summary_metrics(execution.summary)
        gate_status, gate_reasons = _compute_gate(ev)
        regressions = _collect_regressions(ev)
        git_meta, suspects = await asyncio.to_thread(_build_git_correlation, execution, ev, repo_root=repo_root)

        notes: list[str] = []
        if ev.load_generator and ev.load_generator.get('saturated'):
            notes.append('Load generator was saturated during this run; treat latency regressions with caution.')

        hypotheses_out: list[dict[str, Any]] = []
        recommended_verification: Optional[dict[str, Any]] = None
        snapshot = execution.context_snapshot if isinstance(execution.context_snapshot, dict) else {}
        raw_config = snapshot.get('test_config')
        config = raw_config if isinstance(raw_config, dict) else {}
        raw_threads = config.get('concurrent_users')
        planned_threads = None
        if not isinstance(raw_threads, bool) and raw_threads is not None:
            try:
                if isinstance(raw_threads, float) and not math.isfinite(raw_threads):
                    planned_threads = None
                else:
                    planned_threads = int(raw_threads) or None
            except (TypeError, ValueError, OverflowError):
                planned_threads = None

        if regressions:
            changed_files = (git_meta or {}).get('changed_files') or []
            files_hint = ', '.join(changed_files[:5]) if changed_files else 'recent code or configuration changes'
            top_reg = regressions[0]
            metric_name = top_reg.get('metric', 'p95_response_time')
            statement = (
                f"【假设】检测到性能退化（{metric_name}），可能与变更文件 {files_hint} 引入的慢路径或资源竞争有关。"
            )
            falsification = (
                f"在相同环境与并发负载（{planned_threads or '同基线'} 线程）下回退或修复 {files_hint} 后复测，"
                f"若 {metric_name} 恢复至基线/需求阈值以内则证实，否则证伪。"
            )
            raw_metric_l = str(metric_name).lower()
            if 'ttft' in raw_metric_l and 'p95' in raw_metric_l:
                prediction_metric = 'ttft_p95'
            elif 'ttft' in raw_metric_l and 'p99' in raw_metric_l:
                prediction_metric = 'ttft_p99'
            elif 'ttft' in raw_metric_l:
                prediction_metric = 'ttft_avg'
            elif 'tpot' in raw_metric_l:
                prediction_metric = 'tpot_avg'
            elif 'tokens_per_sec' in raw_metric_l or 'tok/s' in raw_metric_l:
                prediction_metric = 'tokens_per_sec'
            elif 'interruption' in raw_metric_l:
                prediction_metric = 'stream_interruption_rate'
            elif 'p95' in raw_metric_l:
                prediction_metric = 'p95'
            elif 'p99' in raw_metric_l:
                prediction_metric = 'p99'
            elif 'avg' in raw_metric_l:
                prediction_metric = 'avg'
            elif 'error' in raw_metric_l:
                prediction_metric = 'error_rate'
            elif 'throughput' in raw_metric_l or 'tps' in raw_metric_l:
                prediction_metric = 'throughput'
            else:
                prediction_metric = raw_metric_l
            direction_op = str(top_reg.get('operator') or '').lower()
            if not direction_op:
                direction_op = 'gte' if prediction_metric in ('throughput', 'tokens_per_sec') else 'lte'
            prediction_obj: Optional[dict[str, Any]] = None
            target_val = top_reg.get('expected') if top_reg.get('expected') is not None else top_reg.get('baseline')
            per_label_keys = set((getattr(execution.summary, 'per_label', None) or {}).keys())
            is_txn_scoped = bool(top_reg.get('label') or top_reg.get('transaction'))
            resolved_label: Optional[str] = None
            if is_txn_scoped:
                matched_clean = [
                    ml.strip() for ml in (top_reg.get('matched_labels') or [])
                    if isinstance(ml, str) and ml.strip()
                ]
                if len(matched_clean) > 1:
                    # prediction.label supports a single sampler; leave prediction unset for multi-sampler requirements
                    resolved_label = None
                else:
                    cand_labels: list[str] = []
                    if isinstance(top_reg.get('label'), str) and top_reg['label'].strip():
                        cand_labels.append(top_reg['label'].strip())
                    cand_labels.extend(matched_clean)
                    if isinstance(top_reg.get('transaction'), str) and top_reg['transaction'].strip():
                        cand_labels.append(top_reg['transaction'].strip())
                    for cand in cand_labels:
                        if not per_label_keys or cand in per_label_keys:
                            resolved_label = cand
                            break
            # Never fall back to overall scope for a transaction-scoped regression whose sampler label cannot be resolved
            if (
                isinstance(target_val, (int, float))
                and not isinstance(target_val, bool)
                and math.isfinite(float(target_val))
                and (not is_txn_scoped or resolved_label is not None)
            ):
                prediction_obj = {
                    'metric': prediction_metric,
                    'change': 'below' if direction_op in ('lte', 'lt') else 'above',
                    'value': float(target_val),
                    'threads': planned_threads or 10,
                    'after': f'revert or fix {files_hint}',
                }
                if resolved_label is not None:
                    prediction_obj['label'] = resolved_label

            hyp_id: Optional[str] = None
            if persist_hypotheses:
                try:
                    det_hyp_id = hashlib.sha256(
                        json.dumps([execution.id, 'watchdog', prediction_metric, resolved_label or ''], ensure_ascii=False).encode()
                    ).hexdigest()
                    hyp = Hypothesis(
                        hypothesis_id=det_hyp_id,
                        source_execution_id=execution.id,
                        project_id=execution.project_id or 'default',
                        module=execution.test_plan_id or execution.id,
                        version=(git_meta or {}).get('git_sha') or 'unknown',
                        test_type=str(config.get('test_type') or ''),
                        category=HypothesisCategory.ROOT_CAUSE,
                        statement=statement,
                        confidence=0.6 if changed_files else 0.45,
                        status=HypothesisStatus.UNTESTED,
                        supporting_facts=[str(metric_name)],
                        testable_prediction=falsification,
                        falsification_design=falsification,
                        prediction=prediction_obj,
                    )
                    hyp_id = await hypothesis_ledger.add(hyp, if_absent=True)
                except Exception as err:
                    logger.warning('Watchdog failed to persist hypothesis for %s: %s', execution.id, err)

            hypotheses_out.append({
                'hypothesis_id': hyp_id,
                'statement': statement,
                'confidence': 0.6 if changed_files else 0.45,
                'suspect_files': changed_files[:10],
                'falsification_design': falsification,
                'prediction': prediction_obj,
            })
            recommended_verification = {
                'action': 'manual_or_approved_rerun_only',
                'auto_executed': False,
                'hypothesis_id': hyp_id,
                'test_plan_id': execution.test_plan_id,
                'suggested_threads': planned_threads,
                'reason': f"Re-run after addressing suspect changes ({files_hint}) to verify or refute hypothesis.",
            }

        # Deterministic narrative summary (numbers strictly from computed summary_metrics)
        narrative_lines = [
            f"Execution `{execution.id}` gate={gate_status}.",
            f"Requests={summary_metrics['total_requests']}, "
            f"Avg={summary_metrics['avg_response_time']}ms, "
            f"P95={summary_metrics['p95_response_time']}ms, "
            f"P99={summary_metrics['p99_response_time']}ms, "
            f"ErrorRate={summary_metrics['error_rate']}%, "
            f"TPS={summary_metrics['throughput']}.",
        ]
        if hypotheses_out:
            narrative_lines.append(hypotheses_out[0]['statement'])
        deterministic_narrative = '\n'.join(narrative_lines)
        narrative = deterministic_narrative
        mode = 'deterministic'

        # Optional LLM reasoning when explicitly enabled and adapter available
        adapter = self._adapter
        if not deterministic_only and adapter is None:
            try:
                from app.services.ai.adapters.factory import AIAdapterFactory
                adapter = AIAdapterFactory.create()
            except Exception:
                adapter = None

        used_llm = False
        if not deterministic_only and adapter is not None:
            try:
                prompt = (
                    "You are a read-only performance watchdog. Summarize the regression and suspect Git changes "
                    "using ONLY the exact numbers below. Mark hypotheses with 【假设】.\n\n"
                    f"{evidence_service.format_for_prompt(ev)}\n\n"
                    f"{git_context_service.format_for_prompt(git_meta)}"
                )
                llm_resp = await adapter.generate(prompt)
                llm_text = (llm_resp.content if hasattr(llm_resp, 'content') else llm_resp) if llm_resp is not None else ''
                if isinstance(llm_text, str) and llm_text.strip():
                    narrative = llm_text.strip()
                    used_llm = True
            except Exception as err:
                logger.warning('Watchdog LLM step skipped for %s, falling back to deterministic mode: %s', execution.id, err)
                notes.append(f'LLM reasoning unavailable ({type(err).__name__}); returned deterministic report.')

        # Build structured comparison extra_values for FactValidator
        canonical_map = {
            'p50_response_time': 'p50', 'p90_response_time': 'p90',
            'p95_response_time': 'p95', 'p99_response_time': 'p99',
            'avg': 'avg_response_time', 'tps': 'throughput',
        }
        extra_values: dict[str, dict[str, Any]] = {
            'baseline': {'overall': {}, 'labels': {}},
            'previous': {'overall': {}, 'labels': {}},
            'requirement': {'overall': {}, 'labels': {}},
        }
        def _add_extra(bucket: dict[str, list[float]], m_key: str, val: Any) -> None:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fv = float(val)
                if not math.isfinite(fv):
                    return
                vals = bucket.setdefault(canonical_map.get(m_key, m_key), [])
                if fv not in vals:
                    vals.append(fv)

        if ev.requirements:
            for item in ev.requirements.items:
                if item.transaction:
                    lbl_b = extra_values['requirement']['labels'].setdefault(item.transaction, {})
                    _add_extra(lbl_b, item.metric, item.expected)
                else:
                    _add_extra(extra_values['requirement']['overall'], item.metric, item.expected)
        if ev.throughput_cap:
            _add_extra(extra_values['requirement']['overall'], 'throughput', ev.throughput_cap)
        if isinstance(ev.baseline, dict):
            for subj_key in ('baseline', 'previous'):
                comp = ev.baseline.get(subj_key)
                if not isinstance(comp, dict):
                    continue
                for row in comp.get('deltas') or []:
                    if isinstance(row, dict) and row.get('metric'):
                        _add_extra(extra_values[subj_key]['overall'], str(row['metric']), row.get('baseline'))
                for row in comp.get('transactions') or []:
                    if isinstance(row, dict) and row.get('metric') and (row.get('label') or row.get('transaction')):
                        lbl = str(row.get('label') or row.get('transaction'))
                        lbl_b = extra_values[subj_key]['labels'].setdefault(lbl, {})
                        _add_extra(lbl_b, str(row['metric']), row.get('baseline'))

        # Always run FactValidator on the final narrative
        jtl_path = os.path.join(execution.report_dir or '', 'result.jtl')
        fact = await fact_ledger.load(execution.id)
        if fact is None:
            fact = await asyncio.to_thread(
                fact_ledger.compute_from_summary,
                summary=execution.summary,
                execution_id=execution.id,
                jtl_path=jtl_path,
                module=execution.test_plan_id or execution.id,
                version=(git_meta or {}).get('git_sha') or 'unknown',
                test_type=str(config.get('test_type') or ''),
            )
        val_result = await asyncio.to_thread(FactValidator().validate, narrative, fact, extra_values)
        fact_validation = {
            'valid': val_result.is_valid,
            'checked_claims': len(val_result.claims),
            'mismatches': list(val_result.mismatches),
            'unbound_count': val_result.unbound_claims,
            'source': 'llm' if used_llm else 'deterministic',
        }
        if used_llm:
            if val_result.is_valid:
                mode = 'llm_verified'
            else:
                # Preserve the rejected LLM FactValidator diagnostics while returning the safe deterministic narrative.
                fact_validation['source'] = 'llm_attempt_rejected'
                mode = 'deterministic'
                narrative = deterministic_narrative
                notes.append('LLM narrative failed FactValidator check; fell back to deterministic narrative.')

        return WatchdogReport(
            execution_id=execution.id,
            project_id=execution.project_id or 'default',
            test_plan_id=execution.test_plan_id,
            mode=mode,
            gate_status=gate_status,
            gate_reasons=gate_reasons,
            summary_metrics=summary_metrics,
            regression_findings=regressions,
            git_context=git_meta,
            suspect_commits=suspects,
            root_cause_hypotheses=hypotheses_out,
            recommended_verification=recommended_verification,
            narrative=narrative,
            fact_validation=fact_validation,
            notes=notes,
        )
