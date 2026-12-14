"""Tools for questions about one finished run, bound to that run.

The model never passes a path or an execution id it read somewhere: each tool already knows the
run, and compare_with_run accepts only runs of the same project.
"""

import asyncio
import csv
import math
import os
from typing import Optional

from app.core.config import settings, safe_path
from app.services.ai.agent.tool_registry import Tool

MAX_SAMPLES = 30
MAX_BUCKETS = 60


def _jtl(execution) -> str:
    return safe_path(os.path.join(execution.report_dir or '', 'result.jtl'), [settings.REPORTS_DIR])


def _rows(jtl_path: str):
    """(row, timeStamp, elapsed) for each readable sample."""
    with open(jtl_path, encoding='utf-8-sig', errors='replace', newline='') as file:
        reader = csv.DictReader(line.replace('\x00', '') for line in file)
        while True:
            try:
                row = next(reader)
            except StopIteration:
                break
            except csv.Error:
                continue
            try:
                yield row, int(row.get('timeStamp') or 0), int(row.get('elapsed') or 0)
            except ValueError:
                continue


def _samples(jtl_path: str, label, failed_only, min_elapsed_ms, from_second, to_second, limit,
             bucket_seconds: Optional[float] = None) -> dict:
    # Threads write rows as their samples end, so the file is not in start order: count from the
    # earliest sample, not the first row, or "second 0" moves and early samples get negative seconds.
    first = last = None
    for _, stamp, _ in _rows(jtl_path):
        first = stamp if first is None else min(first, stamp)
        last = stamp if last is None else max(last, stamp)
    first, last = first or 0, last or 0
    width = None
    if (
        isinstance(bucket_seconds, (int, float))
        and not isinstance(bucket_seconds, bool)
        and bucket_seconds > 0
    ):
        try:
            bucket_float = float(bucket_seconds)
        except OverflowError:
            bucket_float = float('nan')
        if math.isfinite(bucket_float):
            # Wide enough that the whole run fits in MAX_BUCKETS rows.
            width = max(bucket_float, (last - first) / 1000 / MAX_BUCKETS, 0.1)
    buckets: dict[int, dict] = {}
    matched, total = [], 0
    for row, stamp, elapsed in _rows(jtl_path):
        second = (stamp - first) / 1000
        if ((label and row.get('label') != label) or (failed_only and row.get('success') == 'true')
                or (min_elapsed_ms is not None and elapsed < min_elapsed_ms)
                or (from_second is not None and second < from_second)
                or (to_second is not None and second > to_second)):
            continue
        total += 1
        if width:
            bucket = buckets.setdefault(int(second // width), {'count': 0, 'failed': 0, 'elapsed': 0, 'threads': 0})
            bucket['count'] += 1
            bucket['failed'] += row.get('success') != 'true'
            bucket['elapsed'] += elapsed
            threads = row.get('allThreads') or ''
            bucket['threads'] = max(bucket['threads'], int(threads) if threads.isascii() and threads.isdigit() else 0)
            continue
        if len(matched) < limit:
            matched.append({
                'second': round(second, 1), 'label': row.get('label'), 'elapsed_ms': elapsed,
                'connect_ms': row.get('Connect'), 'latency_ms': row.get('Latency'),
                'code': row.get('responseCode'), 'success': row.get('success') == 'true',
                'message': (row.get('failureMessage') or row.get('responseMessage') or '')[:200],
                'threads': row.get('allThreads'),
            })
    if width:
        return {'matched': total, 'bucket_seconds': round(width, 1), 'buckets': [
            {'from_second': round(index * width, 1), 'count': b['count'], 'failed': b['failed'],
             'avg_ms': round(b['elapsed'] / b['count']), 'max_threads': b['threads']}
            for index, b in sorted(buckets.items())],
            'note': 'seconds count from the earliest sample; each row counts the matching samples in one window'}
    return {'matched': total, 'shown': len(matched), 'samples': matched,
            'note': 'seconds count from the earliest sample; the first rows that match are shown'}


def _bounded_int(value, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


def run_tools(execution) -> list[Tool]:
    """Read-only tools for questions about ``execution``."""
    from app.services.storage import store

    async def find_samples(label: Optional[str] = None, failed_only: bool = False,
                           min_elapsed_ms: Optional[int] = None, from_second: Optional[float] = None,
                           to_second: Optional[float] = None, limit: int = 20,
                           bucket_seconds: Optional[float] = None) -> dict:
        limit = _bounded_int(limit, 20, 1, MAX_SAMPLES)
        return await asyncio.to_thread(_samples, _jtl(execution), label, failed_only, min_elapsed_ms,
                                       from_second, to_second, limit, bucket_seconds)

    async def read_run_log(lines: int = 100) -> dict:
        from app.services.ai.agent.tools.jmeter import read_test_log
        if not execution.log_path:
            return {'error': 'This run has no JMeter log'}
        return await read_test_log(execution.log_path, _bounded_int(lines, 100, 1, 500))

    async def describe_plan() -> dict:
        from app.services.ai.agent.tools.jmx import parse_jmx_tree
        if not execution.jmx_path:
            return {'error': 'This run has no JMX file'}
        return await parse_jmx_tree(execution.jmx_path)

    async def detect_anomalies() -> dict:
        from app.services.ai.agent.tools.resource import detect_anomalies as detect
        return await detect(execution.id)

    async def list_runs(limit: int = 10) -> dict:
        capped = _bounded_int(limit, 10, 1, 20)
        by_id = {
            e.id: e
            for e in store.executions.values()
            if e.test_plan_id == execution.test_plan_id
            and e.id != execution.id
            and e.status.value == 'completed'
            and e.summary is not None
        }
        try:
            from app.services.db_store import db_store
            page = await db_store.list_executions(
                project_id=execution.project_id,
                test_plan_id=execution.test_plan_id,
                status='completed',
                offset=0,
                limit=capped + 1,
            )
            for row in page.get('executions') or []:
                rid = row.get('id') if isinstance(row, dict) else None
                if not rid or rid == execution.id or rid in by_id:
                    continue
                try:
                    hydrated = await store.get_execution_full(rid)
                except Exception:
                    hydrated = store.peek_execution(rid)
                if (
                    hydrated is not None
                    and hydrated.test_plan_id == execution.test_plan_id
                    and hydrated.status.value == 'completed'
                    and hydrated.summary is not None
                ):
                    by_id[rid] = hydrated
        except Exception:
            pass
        runs = sorted(
            by_id.values(),
            key=lambda e: e.start_time.isoformat() if e.start_time else '',
            reverse=True,
        )[:capped]
        return {'runs': [{
            'execution_id': e.id, 'start_time': e.start_time.isoformat() if e.start_time else None,
            'environment': (e.context_snapshot or {}).get('environment_id'),
            'total_requests': e.summary.total_requests, 'error_rate': e.summary.error_rate,
            'avg_ms': e.summary.avg_response_time, 'p95_ms': e.summary.percentiles.get('p95'),
            'throughput': e.summary.throughput} for e in runs]}

    async def compare_with_run(other_execution_id: str) -> dict:
        from app.services.ai.agent.tools.resource import compare_runs
        try:
            other = await store.get_execution_full(other_execution_id)
        except Exception:
            other = store.peek_execution(other_execution_id)
        if other is None or other.project_id != execution.project_id or other.status.value != 'completed':
            return {'error': 'Compare only with a finished run of the same project; list_runs shows them'}
        if not other.report_dir or not execution.report_dir:
            return {'error': 'One of the runs has no JTL report directory available for comparison'}
        return await compare_runs(_jtl(other), _jtl(execution), baseline_name=other.id[:8], target_name='this run')

    def tool(name, description, handler, properties=None):
        return Tool(name, description, {'type': 'object', 'properties': properties or {}}, handler)

    return [
        tool('find_samples', 'Individual samples of this run, filtered: by request label, failures only, '
             'slower than a threshold, or a time window in seconds from the start. Shows status code, failure '
             'message, connect and latency. With bucket_seconds, counts the matching samples per time window '
             '(count, failed, avg_ms, max_threads) instead: one call shows when failures or slow requests happened.',
             find_samples, {
                 'label': {'type': 'string'}, 'failed_only': {'type': 'boolean'},
                 'min_elapsed_ms': {'type': 'integer'}, 'from_second': {'type': 'number'},
                 'to_second': {'type': 'number'}, 'limit': {'type': 'integer', 'description': f'At most {MAX_SAMPLES}'},
                 'bucket_seconds': {'type': 'number', 'description': f'Window width; at most {MAX_BUCKETS} windows'}}),
        tool('read_run_log', "The end of this run's JMeter log", read_run_log,
             {'lines': {'type': 'integer', 'description': 'At most 500'}}),
        tool('describe_plan', 'The test plan this run executed: thread groups, requests, timers, assertions', describe_plan),
        tool('detect_anomalies', "Statistical spikes and drops in this run's timeline", detect_anomalies),
        tool('list_runs', 'Earlier finished runs of the same plan, newest first, with headline numbers', list_runs,
             {'limit': {'type': 'integer', 'description': 'At most 20'}}),
        tool('compare_with_run', 'Compare this run with an earlier finished run of the same project, per request',
             compare_with_run, {'other_execution_id': {'type': 'string'}}),
    ]
