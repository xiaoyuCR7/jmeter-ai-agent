"""Deterministic GitHub PR performance comment renderer with FactValidator self-check."""
import math
import re
from typing import Any, Optional

from app.core.ids import validate_id
from app.services import evidence as evidence_service
from app.services.storage import store

_LOCAL_ABS_PATH_RE = re.compile(
    r'(?<!\w)[A-Za-z]:[\\/][^\s\'"<>|`]+|(?<![\w.:/])/(?:Users|home|var|tmp|app|opt|etc|srv|root|working_dir)/[^\s\'"<>|`]+'
)
_SECRET_TOKEN_RE = re.compile(
    r'(?i)(bearer\s+[A-Za-z0-9._\-]{8,}|(?:token|secret|api[_-]?key|password)\s*[=:]\s*[^\s&"\'<>|`]+)'
)


def _sanitize_markdown_text(text: str) -> str:
    """Scrub any accidental local absolute paths or secret token patterns from PR output."""
    if not text:
        return ''
    cleaned = _LOCAL_ABS_PATH_RE.sub(lambda m: m.group(0).replace('\\', '/').rstrip('/').rsplit('/', 1)[-1] or '<path>', text)
    cleaned = _SECRET_TOKEN_RE.sub('<redacted>', cleaned)
    return cleaned


def _safe_marker_id(raw: Optional[str]) -> str:
    text = re.sub(r'[^A-Za-z0-9_.-]+', '-', str(raw or 'default')).strip('-')
    return text or 'default'


def _fmt_num(val: Any, unit: str = '') -> str:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return 'N/A'
    formatted = f'{val:.2f}'.rstrip('0').rstrip('.') if isinstance(val, float) else str(val)
    return f'{formatted}{unit}'


async def build_pr_comment(
    execution_id: str,
    *,
    test_plan_id: Optional[str] = None,
    watchdog_report: Optional[dict[str, Any]] = None,
    pending_tickets: Optional[list[dict[str, Any]]] = None,
    repo_root: Optional[str] = None,
) -> dict[str, Any]:
    """Build an idempotent, FactValidator-verified Markdown PR comment for one finished execution."""
    validate_id(execution_id)
    custom_get = getattr(store, '__dict__', {}).get('get_execution')
    class_get = getattr(type(store), 'get_execution', None)
    if custom_get is not None and getattr(custom_get, '__func__', None) is not class_get:
        execution = custom_get(execution_id)
        if execution is None or not getattr(execution, 'detail_loaded', True):
            execution = await store.get_execution_full(execution_id) or execution
    else:
        execution = await store.get_execution_full(execution_id)
    if execution is None:
        raise LookupError(f'Execution not found: {execution_id}')
    if not execution.summary or not execution.summary.total_requests:
        raise ValueError('Execution has no usable parsed report yet')

    resolved_plan_id = test_plan_id or execution.test_plan_id or execution.id
    marker = f'<!-- jmeter-ai-agent:pr-report:{_safe_marker_id(resolved_plan_id)} -->'

    if watchdog_report is None:
        from app.services.ai.agents.watchdog_agent import WatchdogAgent
        report_obj = await WatchdogAgent().investigate(
            execution_id,
            deterministic_only=True,
            repo_root=repo_root,
            persist_hypotheses=False,
        )
        watchdog_report = report_obj.model_dump()

    ev = await evidence_service.build_evidence(execution, execution.summary)
    gate_status = str(watchdog_report.get('gate_status') or 'unknown').lower()
    gate_reasons = list(watchdog_report.get('gate_reasons') or [])

    badge_map = {'pass': 'PASS', 'fail': 'FAIL', 'error': 'ERROR'}
    badge = badge_map.get(gate_status, gate_status.upper())

    lines: list[str] = [
        marker,
        f'## JMeter AI Agent Performance Gate: **{badge}**',
        '',
        f'- **Execution**: `{execution.id}` | **Plan**: `{_safe_marker_id(resolved_plan_id)}`',
    ]

    git_ctx = watchdog_report.get('git_context') or {}
    if isinstance(git_ctx, dict) and (git_ctx.get('git_sha') or git_ctx.get('base_sha')):
        base_s = str(git_ctx.get('base_sha') or '')[:10]
        head_s = str(git_ctx.get('git_sha') or '')[:10]
        sha_text = f'`{base_s}` -> `{head_s}`' if base_s and head_s else f'`{head_s or base_s}`'
        lines.append(f'- **Commit**: {sha_text}')

    if gate_reasons:
        lines.append('- **Gate Reasons**: ' + '; '.join(_sanitize_markdown_text(str(r)) for r in gate_reasons[:5]))

    if ev.load_generator and ev.load_generator.get('saturated'):
        lines.extend([
            '',
            '> **Warning**: Load generator was saturated during this run; latency/throughput figures may reflect generator limits.',
        ])

    # Core metrics & baseline comparison table
    summary = execution.summary
    percentiles = summary.percentiles or {}
    baseline_comp = (ev.baseline or {}).get('baseline') if isinstance(ev.baseline, dict) else None
    delta_by_metric: dict[str, dict[str, Any]] = {}
    if isinstance(baseline_comp, dict):
        for row in baseline_comp.get('deltas') or []:
            if isinstance(row, dict) and row.get('metric'):
                delta_by_metric[str(row['metric'])] = row

    p95_val = summary.p95_response_time if summary.p95_response_time is not None else percentiles.get('p95')
    p99_val = summary.p99_response_time if summary.p99_response_time is not None else percentiles.get('p99')
    metric_rows = [
        ('P50', 'p50_response_time', percentiles.get('p50'), 'ms'),
        ('P95', 'p95_response_time', p95_val, 'ms'),
        ('P99', 'p99_response_time', p99_val, 'ms'),
        ('Avg response time', 'avg_response_time', summary.avg_response_time, 'ms'),
        ('TPS', 'throughput', summary.throughput, ''),
        ('Error Rate', 'error_rate', summary.error_rate, '%'),
    ]
    lines.extend([
        '',
        '### Core Metrics vs Baseline',
        '',
        '| Metric | Current | Baseline | Delta |',
        '| :--- | :---: | :---: | :---: |',
    ])
    for label, key, cur_val, unit in metric_rows:
        drow = delta_by_metric.get(key) or {}
        base_val = drow.get('baseline')
        delta_pct = drow.get('delta_pct')
        delta_str = f'{delta_pct:+}%' if not isinstance(delta_pct, bool) and isinstance(delta_pct, (int, float)) and math.isfinite(delta_pct) else '-'
        if drow.get('is_regression'):
            delta_str += ' (regression)'
        lines.append(f'| {label} | {_fmt_num(cur_val, unit)} | {_fmt_num(base_val, unit)} | {delta_str} |')

    # Streaming / AI Metrics table when streaming_metrics is present
    if summary.streaming_metrics is not None:
        sm = summary.streaming_metrics
        sm_pct = sm.ttft_percentiles or {}
        sm_rows = [
            ('TTFT P50', 'ttft_p50_ms', sm_pct.get('p50'), 'ms'),
            ('TTFT P95', 'ttft_p95_ms', sm_pct.get('p95'), 'ms'),
            ('TTFT P99', 'ttft_p99_ms', sm_pct.get('p99'), 'ms'),
            ('TPOT Avg', 'tpot_avg_ms', sm.tpot_avg_ms, 'ms'),
            ('Tokens/s', 'tokens_per_sec', sm.tokens_per_sec, ' tok/s'),
            ('Stream Interruption Rate', 'stream_interruption_rate', sm.stream_interruption_rate, '%'),
        ]
        lines.extend([
            '',
            '### Streaming / AI Metrics',
            '',
            '| Metric | Current | Baseline | Delta |',
            '| :--- | :---: | :---: | :---: |',
        ])
        for label, key, cur_val, unit in sm_rows:
            drow = delta_by_metric.get(key) or {}
            base_val = drow.get('baseline')
            delta_pct = drow.get('delta_pct')
            delta_str = f'{delta_pct:+}%' if not isinstance(delta_pct, bool) and isinstance(delta_pct, (int, float)) and math.isfinite(delta_pct) else '-'
            if drow.get('is_regression'):
                delta_str += ' (regression)'
            lines.append(f'| {label} | {_fmt_num(cur_val, unit)} | {_fmt_num(base_val, unit)} | {delta_str} |')

    # Requirements verdict table
    if ev.requirements and ev.requirements.items:
        lines.extend([
            '',
            '### Performance Requirements Verdict',
            '',
            '| ID | Metric | Expected | Actual | Status | Source |',
            '| :--- | :--- | :---: | :---: | :---: | :--- |',
        ])
        for item in ev.requirements.items:
            src = ' '.join(_sanitize_markdown_text(item.source or '').replace('|', '/').splitlines())[:120]
            lines.append(
                f'| {item.id} | {item.metric} | {item.operator} {_fmt_num(item.expected)} | '
                f'{_fmt_num(item.actual)} | {item.status.upper()} | {src} |'
            )

    # Suspect Git changes & Watchdog hypotheses
    suspects = watchdog_report.get('suspect_commits') or []
    changed_files: list[str] = []
    for s in suspects:
        if isinstance(s, dict):
            for fpath in s.get('changed_files') or []:
                if isinstance(fpath, str) and fpath not in changed_files:
                    changed_files.append(fpath)

    hypotheses = watchdog_report.get('root_cause_hypotheses') or []
    if changed_files or hypotheses:
        lines.extend(['', '### Watchdog Attribution & Falsifiable Hypotheses', ''])
        if changed_files:
            lines.append('- **Suspect Changed Files**: ' + ', '.join(f'`{f}`' for f in changed_files[:15]))
        for hyp in hypotheses[:5]:
            if not isinstance(hyp, dict):
                continue
            stmt = _sanitize_markdown_text(str(hyp.get('statement') or ''))
            falsify = _sanitize_markdown_text(str(hyp.get('falsification_design') or ''))
            if stmt:
                lines.append(f'- {stmt}')
            if falsify:
                lines.append(f'  - Verification / Falsification: {falsify}')

    # Sanitized approval / verification guidance (never exposes tokens or absolute paths)
    rec = watchdog_report.get('recommended_verification')
    if pending_tickets or rec:
        lines.extend(['', '### Verification & Approval Guidance', ''])
        if pending_tickets:
            for ticket in pending_tickets[:5]:
                if not isinstance(ticket, dict):
                    continue
                tid = str(ticket.get('ticket_id') or '').strip()
                if not tid:
                    continue
                reason = _sanitize_markdown_text(str(ticket.get('reason') or ''))
                lines.append(
                    f'- Pending approval ticket `{tid}` ({reason}): '
                    f'approve via `POST /api/v1/approvals/{tid}/decide` with `{{"approved": true}}`.'
                )
        if isinstance(rec, dict) and rec.get('reason'):
            lines.append(f"- Recommended rerun (not auto-executed): {_sanitize_markdown_text(str(rec['reason']))}")

    markdown = _sanitize_markdown_text('\n'.join(lines).strip() + '\n')

    # Verify all numeric claims in the rendered Markdown via verify_report_claims logic
    from app.services.ai.agent.tools.evidence import verify_report_claims
    fact_check = await verify_report_claims(execution_id, markdown)

    return {
        'execution_id': execution.id,
        'test_plan_id': resolved_plan_id,
        'marker': marker,
        'gate_status': gate_status,
        'markdown': markdown,
        'fact_check': {
            'valid': False if fact_check.get('error') else bool(fact_check.get('valid', False)),
            'checked_claims': int(fact_check.get('checked_claims', 0)),
            'mismatches': list(fact_check.get('mismatches') or []),
            'unbound_count': int(fact_check.get('unbound_count', 0)),
            **({'error': str(fact_check['error'])} if fact_check.get('error') else {}),
        },
    }
