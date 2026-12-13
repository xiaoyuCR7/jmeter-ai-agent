"""Agent/MCP tools for the requirements → run → verdict loop.

They expose the same deterministic evidence the report page shows, so an
external assistant (Claude Code, Cursor, …) analyses identical numbers.
"""
import asyncio
import math

from app.services.ai.agent.tool_registry import Tool
from app.services.ai.agent.tools.jmeter import plan_run_preview
from app.services.execution_lifecycle import validate_id


def _project(project_id: str):
    from app.services.storage import store
    validate_id(project_id)
    if project_id not in store.projects:
        raise ValueError(f'Project not found: {project_id}')


def _is_finite_number(val) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(val)
    except OverflowError:
        return False


async def get_performance_requirements(project_id: str) -> dict:
    from app.services.requirements import get_requirements
    _project(project_id)
    stored = await get_requirements(project_id)
    if stored is None:
        return {'project_id': project_id, 'requirements': None,
                'note': 'No requirements recorded; extract them from a test document first.'}
    return {'project_id': project_id, 'requirements': stored.model_dump()}


async def extract_performance_requirements(project_id: str, document_text: str, source_name: str = '') -> dict:
    from app.services.ai.adapters.factory import AIAdapterFactory
    from app.services.requirements import extract_requirements
    _project(project_id)
    try:
        adapter = AIAdapterFactory.create()
    except Exception as exc:
        return {
            'error': (
                f'Internal LLM adapter is not configured ({exc}). '
                'MCP_API_TOKENS cannot POST /api/v1/ai/model-configs; that route needs ADMIN_API_TOKENS. '
                'Preset the server model with AI_MODEL_ID, AI_MODEL and AI_MODEL_API_KEY '
                '(or AI_MODEL_API_KEY_ENV, making sure Docker Compose also passes the named variable into the container via .env.bench or environment) '
                'so this tool can run without an admin token, '
                'or extract the structured performance requirements with your own LLM reasoning and call '
                'save_performance_requirements(project_id, requirements).'
            ),
            'project_id': project_id,
            'zero_llm_key_hint': True,
        }
    draft = await extract_requirements(document_text, adapter, source_name)
    return {'project_id': project_id, 'draft': draft.model_dump(), 'saved': False,
            'note': 'Draft only. Review items whose source_verified is false, then call save_performance_requirements.'}


async def save_performance_requirements(project_id: str, requirements: dict) -> dict:
    from app.services.requirements import PerformanceRequirements, save_requirements
    _project(project_id)
    saved = await save_requirements(project_id, PerformanceRequirements.model_validate(requirements))
    return {'project_id': project_id, 'saved': True, 'requirements': saved.model_dump()}


async def verify_report_claims(execution_id: str, report_text: str) -> dict:
    """Verify every numeric metric claim in a draft report against the execution's FactSheet."""
    import asyncio
    import os
    from app.services.ai.memory import fact_ledger
    from app.services.ai.memory.validators import FactValidator
    from app.services.storage import store

    validate_id(execution_id)
    fact = await fact_ledger.load(execution_id)
    try:
        execution = await store.get_execution_full(execution_id)
    except Exception:
        execution = store.get_execution(execution_id)
        if execution is None and fact is None:
            raise
    if fact is None:
        if execution is None:
            return {'error': f'Execution not found: {execution_id}'}
        if not execution.summary or not execution.summary.total_requests:
            return {'error': 'Execution has no usable parsed report yet'}
        jtl_path = os.path.join(execution.report_dir or '', 'result.jtl')
        config = (execution.context_snapshot or {}).get('test_config') or {}
        fact = await asyncio.to_thread(
            fact_ledger.compute_from_summary,
            summary=execution.summary,
            execution_id=execution.id,
            jtl_path=jtl_path,
            module=execution.test_plan_id,
            version='unknown',
            test_type=config.get('test_type', ''),
        )

    comparison_evidence: dict[str, dict] = {
        'baseline': {'overall': {}, 'labels': {}},
        'previous': {'overall': {}, 'labels': {}},
        'requirement': {'overall': {}, 'labels': {}},
    }
    if execution is not None and execution.summary and execution.summary.total_requests:
        import logging
        from app.services.evidence import build_evidence
        canonical_map = {
            'p50_response_time': 'p50',
            'p90_response_time': 'p90',
            'p95_response_time': 'p95',
            'p99_response_time': 'p99',
            'count': 'total_requests',
            'ttft_p50_ms': 'ttft_p50',
            'ttft_p90_ms': 'ttft_p90',
            'ttft_p95_ms': 'ttft_p95',
            'ttft_p99_ms': 'ttft_p99',
            'ttft_avg_ms': 'ttft_avg',
            'ttft_max_ms': 'ttft_max',
            'tpot_avg_ms': 'tpot_avg',
            'tpot_p95_ms': 'tpot_p95',
        }
        try:
            from app.services import baseline_compare

            def _add_val(bucket: dict, metric_key: str, val: float) -> None:
                vals = bucket.setdefault(metric_key, [])
                if val not in vals:
                    vals.append(val)

            def _populate_summary(target: dict, summary_obj) -> None:
                if summary_obj is None:
                    return
                overall_attrs = (
                    ('avg_response_time', 'avg_response_time'),
                    ('p50_response_time', 'p50'),
                    ('p90_response_time', 'p90'),
                    ('p95_response_time', 'p95'),
                    ('p99_response_time', 'p99'),
                    ('max_response_time', 'max_response_time'),
                    ('throughput', 'throughput'),
                    ('error_rate', 'error_rate'),
                    ('total_requests', 'total_requests'),
                )
                for attr, m_key in overall_attrs:
                    val = getattr(summary_obj, attr, None)
                    if _is_finite_number(val):
                        _add_val(target['overall'], m_key, float(val))
                for p_key, p_val in (getattr(summary_obj, 'percentiles', None) or {}).items():
                    if isinstance(p_key, str) and _is_finite_number(p_val):
                        _add_val(target['overall'], canonical_map.get(p_key, p_key), float(p_val))
                for lbl, metrics in (getattr(summary_obj, 'per_label', None) or {}).items():
                    if not isinstance(lbl, str) or not lbl or not isinstance(metrics, dict):
                        continue
                    lbl_bucket = target['labels'].setdefault(lbl, {})
                    for raw_m, val in metrics.items():
                        if isinstance(raw_m, str) and _is_finite_number(val):
                            _add_val(lbl_bucket, canonical_map.get(raw_m, raw_m), float(val))
                sm_obj = getattr(summary_obj, 'streaming_metrics', None)
                if sm_obj is not None:
                    for lbl, metrics in (getattr(sm_obj, 'per_label', None) or {}).items():
                        if not isinstance(lbl, str) or not lbl or not isinstance(metrics, dict):
                            continue
                        lbl_bucket = target['labels'].setdefault(lbl, {})
                        for raw_m, val in metrics.items():
                            if isinstance(raw_m, str) and _is_finite_number(val):
                                _add_val(lbl_bucket, canonical_map.get(raw_m, raw_m), float(val))
                    sm_overall = (
                        ('ttft_avg_ms', 'ttft_avg'),
                        ('ttft_max_ms', 'ttft_max'),
                        ('tpot_avg_ms', 'tpot_avg'),
                        ('tpot_p95_ms', 'tpot_p95'),
                        ('tokens_per_sec', 'tokens_per_sec'),
                        ('per_stream_tokens_per_sec_avg', 'tokens_per_sec'),
                        ('stream_interruption_rate', 'stream_interruption_rate'),
                    )
                    for attr, m_key in sm_overall:
                        val = getattr(sm_obj, attr, None)
                        if _is_finite_number(val):
                            _add_val(target['overall'], m_key, float(val))
                    for p_key, p_val in (getattr(sm_obj, 'ttft_percentiles', None) or {}).items():
                        if isinstance(p_key, str) and _is_finite_number(p_val):
                            _add_val(target['overall'], f'ttft_{p_key}', float(p_val))

            evidence = await build_evidence(execution, execution.summary)
            for item in evidence.requirements.items:
                m_key = canonical_map.get(item.metric, item.metric)
                if not _is_finite_number(item.expected):
                    continue
                val_f = float(item.expected)
                matched = [lbl for lbl in (getattr(item, 'matched_labels', None) or []) if isinstance(lbl, str) and lbl]
                txn = getattr(item, 'transaction', None)
                if matched:
                    for lbl in matched:
                        lbl_bucket = comparison_evidence['requirement']['labels'].setdefault(lbl, {})
                        _add_val(lbl_bucket, m_key, val_f)
                    if isinstance(txn, str) and txn and txn not in matched:
                        lbl_bucket = comparison_evidence['requirement']['labels'].setdefault(txn, {})
                        _add_val(lbl_bucket, m_key, val_f)
                elif isinstance(txn, str) and txn:
                    lbl_bucket = comparison_evidence['requirement']['labels'].setdefault(txn, {})
                    _add_val(lbl_bucket, m_key, val_f)
                else:
                    _add_val(comparison_evidence['requirement']['overall'], m_key, val_f)
            if _is_finite_number(evidence.throughput_cap):
                _add_val(comparison_evidence['requirement']['overall'], 'throughput', float(evidence.throughput_cap))
            baseline_data = evidence.baseline if isinstance(evidence.baseline, dict) else {}
            for subject_key in ('baseline', 'previous'):
                comp = baseline_data.get(subject_key)
                if not isinstance(comp, dict):
                    continue
                # Prefer complete reference execution / baseline snapshot metrics over filtered regression rows.
                ref_summary = None
                ref_exec_id = comp.get('execution_id')
                if isinstance(ref_exec_id, str) and ref_exec_id:
                    try:
                        ref_exec = await store.get_execution_full(ref_exec_id)
                    except Exception:
                        ref_exec = None
                    if ref_exec is None:
                        ref_exec = store.get_execution(ref_exec_id) or store.executions.get(ref_exec_id)
                    if (
                        ref_exec is not None
                        and getattr(ref_exec, 'project_id', None) == execution.project_id
                        and ref_exec.summary is not None
                        and ref_exec.summary.total_requests
                    ):
                        ref_summary = ref_exec.summary
                if ref_summary is None and subject_key == 'baseline':
                    try:
                        active_bl = await baseline_compare._active_baseline(execution.project_id, execution.test_plan_id)
                    except Exception:
                        active_bl = None
                    if active_bl and (not comp.get('baseline_id') or active_bl.get('id') == comp.get('baseline_id')):
                        ref_summary = baseline_compare._summary_from_snapshot(active_bl.get('metrics_snapshot') or {})
                if ref_summary is not None:
                    _populate_summary(comparison_evidence[subject_key], ref_summary)
                for row in comp.get('deltas') or []:
                    if not isinstance(row, dict):
                        continue
                    raw_metric = row.get('metric')
                    val = row.get('baseline')
                    if isinstance(raw_metric, str) and raw_metric and _is_finite_number(val):
                        m_key = canonical_map.get(raw_metric, raw_metric)
                        _add_val(comparison_evidence[subject_key]['overall'], m_key, float(val))
                for row in comp.get('transactions') or []:
                    if not isinstance(row, dict):
                        continue
                    label = row.get('label') or row.get('transaction')
                    raw_metric = row.get('metric')
                    val = row.get('baseline')
                    if isinstance(label, str) and label and isinstance(raw_metric, str) and raw_metric and _is_finite_number(val):
                        m_key = canonical_map.get(raw_metric, raw_metric)
                        lbl_bucket = comparison_evidence[subject_key]['labels'].setdefault(label, {})
                        _add_val(lbl_bucket, m_key, float(val))
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Comparison evidence enrichment failed for %s: %s", execution_id, error
            )

    result = await asyncio.to_thread(FactValidator().validate, report_text, fact, comparison_evidence)
    mismatches = [
        {
            'metric_name': m.get('metric'),
            'claimed_value': m.get('claimed'),
            'actual_value': m.get('actual'),
            'unit': m.get('unit', ''),
            'scope': m.get('scope', ''),
            'context': m.get('context', ''),
        }
        for m in result.mismatches
    ]
    return {
        'execution_id': execution_id,
        'valid': result.is_valid,
        'checked_claims': len(result.claims),
        'mismatches': mismatches,
        'missing_fields': result.missing_fields,
        'unbound_count': result.unbound_claims,
        'facts_summary': result.corrected_summary,
    }


async def get_execution_evidence(execution_id: str) -> dict:
    from app.services.evidence import build_evidence, format_for_prompt
    from app.services.storage import store
    validate_id(execution_id)
    try:
        execution = await store.get_execution_full(execution_id)
    except Exception:
        execution = store.get_execution(execution_id)
        if execution is None:
            raise
    if execution is None:
        return {'error': f'Execution not found: {execution_id}'}
    if not execution.summary or not execution.summary.total_requests:
        return {'error': 'Execution has no usable parsed report yet'}
    evidence = await build_evidence(execution, execution.summary)
    data = evidence.model_dump()
    if data.get('server_metrics'):
        data['server_metrics'].pop('chart', None)  # plot points are for the UI, not for reasoning
    return {'evidence': data, 'summary_for_analysis': format_for_prompt(evidence)}


async def promote_execution_to_baseline(execution_id: str) -> dict:
    from app.services.baseline_compare import promote_execution
    validate_id(execution_id)
    return await promote_execution(execution_id)


# Spelled out so the model uses the real field names; with a bare "object" it once sent
# load_profile.concurrent_users, which was silently dropped.
_REQUIREMENTS_SCHEMA = {
    'type': 'object',
    'description': 'PerformanceRequirements object as returned by extract/get',
    'properties': {
        'items': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'id': {'type': 'string', 'description': 'R1, R2, ...'},
            'scope': {'type': 'string', 'enum': ['global', 'each', 'transaction']},
            'transaction': {'type': ['string', 'null'],
                            'description': 'For scope=transaction: endpoint such as "POST /api/order", or sampler label'},
            'metric': {'type': 'string', 'enum': ['avg_response_time', 'p90', 'p95', 'p99', 'max_response_time',
                                                  'error_rate', 'throughput', 'ttft_avg', 'ttft_p95', 'ttft_p99',
                                                  'tpot_avg', 'tokens_per_sec', 'stream_interruption_rate']},
            'operator': {'type': 'string', 'enum': ['lte', 'lt', 'gte', 'gt']},
            'value': {'type': 'number', 'description': 'ms for times, % for error_rate, TPS for throughput'},
            'source': {'type': 'string', 'description': 'Exact clause quoted from the document'},
            'source_verified': {'type': 'boolean'},
        }, 'required': ['id', 'scope', 'metric', 'operator', 'value']}},
        'load_profile': {'type': 'object', 'properties': {
            'concurrency': {'type': ['integer', 'null'], 'description': 'Concurrent users'},
            'ramp_up_seconds': {'type': ['integer', 'null']},
            'duration_seconds': {'type': ['integer', 'null']},
            'target_tps': {'type': ['number', 'null']},
        }},
        'assumptions': {'type': 'array', 'items': {'type': 'string'}},
        'source_name': {'type': 'string'},
    },
    'required': ['items'],
}

async def get_execution_gate(execution_id: str) -> dict:
    from app.services.experiments import gate
    return await gate(execution_id)


async def start_capacity_search(plan_id: str, start_threads: int, max_threads: int, factor: float = 1.5,
                                max_error_rate: float = 1.0, step_duration_seconds: int | None = None,
                                max_ttft_p95_ms: float | None = None, callback_url: str | None = None,
                                callback_tag: str | None = None) -> dict:
    from app.services.confirmations import approved_details
    from app.services.experiments import start_capacity_search as start
    shown = approved_details.get() or {}
    via_ticket = bool(shown.get('via_ticket'))
    search = await start(
        plan_id,
        start_threads=start_threads,
        max_threads=max_threads,
        factor=factor,
        max_error_rate=max_error_rate,
        step_duration_seconds=step_duration_seconds,
        max_ttft_p95_ms=max_ttft_p95_ms,
        approved_sha256=shown.get('plan_sha256'),
        confirm_production=bool(shown.get('production_approved')),
        expected_env_fingerprint=shown.get('env_fingerprint'),
        via_ticket=via_ticket,
        approved_max_threads=max_threads if via_ticket else None,
        callback_url=callback_url,
        callback_tag=callback_tag,
    )
    return {'search_id': search.id, 'steps': [step.threads for step in search.steps],
            'note': 'Runs in the background; poll get_capacity_search with search_id.'}


async def get_capacity_search(search_id: str) -> dict:
    from app.services.experiments import load_search
    try:
        search = await asyncio.to_thread(load_search, search_id)
    except ValueError as error:
        return {'error': str(error)}
    if search is None:
        return {'error': f'Capacity search not found: {search_id}'}
    return search.model_dump(mode='json')


async def verification_run_preview(args: dict) -> dict | None:
    """Resolve the hypothesis's plan, effective verification load, and scripts for policy/ticket checks."""
    from app.services.ai.agent.tools.jmeter import run_preview
    from app.services.ai.memory import fact_ledger, hypothesis_ledger, prediction
    from app.services.storage import store

    hyp_id = args.get('hypothesis_id')
    if not isinstance(hyp_id, str) or not hyp_id.strip():
        return None
    hyp = await hypothesis_ledger.get(hyp_id.strip())
    if hyp is None:
        return None
    plan = store.get_test_plan(hyp.module)
    if plan is None:
        return None
    preview: dict = {
        'plan_id': plan.id,
        'project_id': plan.project_id,
        'jmx_path': plan.jmx_path,
    }
    raw_pred = getattr(hyp, 'prediction', None)
    testable_pred = getattr(hyp, 'testable_prediction', None) or ''
    expected = raw_pred or (prediction.from_text(testable_pred) if testable_pred else None)
    threads = expected.get('threads') if isinstance(expected, dict) else None
    if threads is None and getattr(hyp, 'source_execution_id', None):
        source = await fact_ledger.load(hyp.source_execution_id)
        if source and isinstance(source.load, dict):
            threads = source.load.get('threads')
    if _is_finite_number(threads) and int(threads) >= 1:
        preview['threads'] = int(threads)
    script_info = await run_preview({'jmx_path': plan.jmx_path})
    if isinstance(script_info, dict):
        preview.update(script_info)
    return preview


async def start_verification_run(hypothesis_id: str) -> dict:
    from app.services.confirmations import approved_details
    from app.services.experiments import start_verification
    shown = approved_details.get() or {}
    execution = await start_verification(
        hypothesis_id,
        approved_sha256=shown.get('plan_sha256'),
        confirm_production=bool(shown.get('production_approved')),
        expected_env_fingerprint=shown.get('env_fingerprint'),
        approved_threads=shown.get('threads'),
        via_ticket=bool(shown.get('via_ticket')),
    )
    return {'execution_id': execution.id, 'status': execution.status.value,
            'note': 'The hypothesis is judged automatically once this run finishes.'}



async def inspect_git_changes(head_sha: str | None = None, base_sha: str | None = None) -> dict:
    """Read-only inspection of Git commits/diff between base_sha and head_sha."""
    import asyncio
    from app.services import git_context as git_context_service
    try:
        ctx = await asyncio.to_thread(
            git_context_service.inspect_git_changes,
            head_sha=head_sha,
            base_sha=base_sha,
        )
        return ctx.model_dump()
    except ValueError as err:
        return {'error': str(err)}


async def run_watchdog_investigation(execution_id: str, deterministic_only: bool = False) -> dict:
    """Run read-only WatchdogAgent triage on one finished execution."""
    from app.services.ai.agents.watchdog_agent import WatchdogAgent
    try:
        report = await WatchdogAgent().investigate(
            execution_id,
            deterministic_only=deterministic_only,
            persist_hypotheses=False,
        )
        return report.model_dump()
    except (LookupError, ValueError) as err:
        return {'error': str(err)}


inspect_git_changes_tool = Tool(
    name='inspect_git_changes',
    description=('Read-only Git diff inspection between two validated commit SHAs (7-40 hex chars) '
                 'in GIT_REPO_ROOT. Returns changed_files, diff_stat, and truncated diff_excerpt.'),
    parameters={
        'type': 'object',
        'properties': {
            'head_sha': {'type': 'string', 'description': 'Head commit SHA (7-40 hex chars)'},
            'base_sha': {'type': 'string', 'description': 'Optional base commit SHA (7-40 hex chars)'},
        },
    },
    handler=inspect_git_changes,
    risk='read',
)

evidence_tools = [
    Tool(
        name='get_performance_requirements',
        description='Get the structured performance requirements (thresholds per metric/transaction and load profile) recorded for a project.',
        parameters={'type': 'object', 'properties': {'project_id': {'type': 'string'}}, 'required': ['project_id']},
        handler=get_performance_requirements,
    ),
    Tool(
        name='extract_performance_requirements',
        description=('Extract quantifiable performance requirements from test document text as a reviewable draft '
                     'using the server-configured LLM. Each item quotes its source sentence; source_verified=false '
                     'means the quote was not found in the text. In Zero-LLM-Key mode (no internal LLM key), extract '
                     'structured requirements directly with your own LLM reasoning and call save_performance_requirements.'),
        parameters={'type': 'object', 'properties': {
            'project_id': {'type': 'string'},
            'document_text': {'type': 'string', 'description': 'Requirement/test plan text, ideally the performance section'},
            'source_name': {'type': 'string', 'description': 'Document name for traceability'},
        }, 'required': ['project_id', 'document_text']},
        handler=extract_performance_requirements,
    ),
    Tool(
        name='save_performance_requirements',
        description=('Save reviewed performance requirements for a project. Later reports judge every run against them. '
                     'The user approves this call in a confirmation dialog shown with your arguments, so never write '
                     'that the user approved or authorized anything inside the requirements; assumptions only record '
                     'how the document was interpreted or what it left out.'),
        parameters={'type': 'object', 'properties': {
            'project_id': {'type': 'string'}, 'requirements': _REQUIREMENTS_SCHEMA,
        }, 'required': ['project_id', 'requirements']},
        handler=save_performance_requirements,
        risk='write',
    ),
    Tool(
        name='verify_report_claims',
        description=('Check recognized numeric performance claims (P50/P90/P95/P99, avg/max latency, TPS, error rate, '
                     'total requests) in a draft report against the execution\'s FactSheet within configured tolerance. '
                     'Call this before publishing a report and ensure checked_claims > 0; valid=true means no mismatch '
                     'was found among recognized claims.'),
        parameters={
            'type': 'object',
            'properties': {
                'execution_id': {'type': 'string', 'description': 'Finished execution ID to verify claims against'},
                'report_text': {'type': 'string', 'description': 'Draft performance report or summary text to check'},
            },
            'required': ['execution_id', 'report_text'],
        },
        handler=verify_report_claims,
    ),
    Tool(
        name='get_execution_evidence',
        description=('Deterministic evidence for one finished run: per-requirement verdicts with source quotes, comparison with '
                     'the active baseline and the previous run (global and per transaction), and Prometheus server metrics '
                     'for the run window with saturation and correlation to response time. Use this before writing any analysis.'),
        parameters={'type': 'object', 'properties': {'execution_id': {'type': 'string'}}, 'required': ['execution_id']},
        handler=get_execution_evidence,
    ),
    Tool(
        name='promote_execution_to_baseline',
        description='Make a finished run the active baseline of its test plan; future runs are compared with it.',
        parameters={'type': 'object', 'properties': {'execution_id': {'type': 'string'}}, 'required': ['execution_id']},
        handler=promote_execution_to_baseline,
        risk='write',
    ),
    Tool(
        name='get_execution_gate',
        description=('The CI gate of one run: pass, fail or error, with the reasons (failed requirements, regression '
                     'against the baseline); pending while the run or its results are not finished.'),
        parameters={'type': 'object', 'properties': {'execution_id': {'type': 'string'}}, 'required': ['execution_id']},
        handler=get_execution_gate,
    ),
    Tool(
        name='start_capacity_search',
        description=('Find how much load a test plan takes: run it at rising thread counts (start_threads multiplied by '
                     'factor up to max_threads) and stop at the first step that fails a requirement, exceeds '
                     'max_error_rate (%) or stops gaining throughput. The plan file is not changed.'),
        parameters={'type': 'object', 'properties': {
            'plan_id': {'type': 'string'}, 'start_threads': {'type': 'integer', 'minimum': 1},
            'max_threads': {'type': 'integer', 'minimum': 1}, 'factor': {'type': 'number', 'minimum': 1.1, 'maximum': 4},
            'max_error_rate': {'type': 'number', 'minimum': 0, 'maximum': 100},
            'step_duration_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 3600,
                                      'description': 'Optional per-step duration override in seconds for native workloads'},
            'max_ttft_p95_ms': {'type': 'number', 'exclusiveMinimum': 0,
                                'description': 'Optional TTFT P95 ceiling in milliseconds to stop streaming capacity search'},
            'callback_url': {'type': 'string', 'description': 'Optional HTTPS webhook URL (must match WEBHOOK_ALLOWED_HOSTS)'},
            'callback_tag': {'type': 'string', 'description': 'Optional correlation tag echoed in capacity callback payload'}},
            'required': ['plan_id', 'start_threads', 'max_threads']},
        handler=start_capacity_search,
        risk='execute',
        preview=plan_run_preview,
    ),
    Tool(
        name='get_capacity_search',
        description='Progress and result of a capacity search: the load, throughput, P95, error rate and verdict of each step.',
        parameters={'type': 'object', 'properties': {'search_id': {'type': 'string'}}, 'required': ['search_id']},
        handler=get_capacity_search,
    ),
    Tool(
        name='start_verification_run',
        description=('Rerun the plan of an open hypothesis at the load its prediction names, so the prediction is '
                     'checked automatically when the run ends.'),
        parameters={'type': 'object', 'properties': {'hypothesis_id': {'type': 'string'}}, 'required': ['hypothesis_id']},
        handler=start_verification_run,
        risk='execute',
        preview=verification_run_preview,
    ),
    inspect_git_changes_tool,
    Tool(
        name='run_watchdog_investigation',
        description=('Read-only proactive triage for a finished execution: correlates baseline/requirement '
                     'regressions with Git diffs, outputs falsifiable hypotheses and verification guidance '
                     'without ever triggering JMeter runs.'),
        parameters={
            'type': 'object',
            'properties': {
                'execution_id': {'type': 'string'},
                'deterministic_only': {'type': 'boolean', 'description': 'Skip LLM reasoning and return deterministic report only'},
            },
            'required': ['execution_id'],
        },
        handler=run_watchdog_investigation,
        risk='read',
    ),
]
