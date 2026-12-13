"""A finished run as JUnit XML, the format CI systems read test results in.

One test case per request label; a label with failed requests is a failed case. The suite's time is how
long the run lasted and a case's time is that request's average response time, both in seconds.
"""
import math
from typing import Any, Optional
from xml.etree import ElementTree as ET

from app.models.schemas import DetailedTestSummary


def _finite(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _failed(total: int, error_rate: float) -> int:
    """Failed requests from a percentage: rounded, since 3 failures of 1000 is 0.3% and not zero."""
    safe_total = max(0, int(total or 0))
    rate = max(0.0, min(100.0, _finite(error_rate, 0.0)))
    return min(safe_total, max(0, round(rate / 100 * safe_total)))


def junit_xml(summary: DetailedTestSummary, name: str = 'JMeter Test', timestamp: Optional[str] = None) -> bytes:
    suite = ET.Element('testsuite', name=name, errors='0')
    labels = summary.per_label or {}
    cases = labels or {'All Requests': {
        'avg_response_time': summary.avg_response_time, 'error_rate': summary.error_rate,
        'count': summary.total_requests, 'p95_response_time': (summary.percentiles or {}).get('p95'),
        'p99_response_time': (summary.percentiles or {}).get('p99')}}
    failures = 0
    for label, stats in cases.items():
        avg_ms = max(0.0, _finite(stats.get('avg_response_time'), 0.0))
        case = ET.SubElement(suite, 'testcase', classname=name, name=str(label),
                             time=f"{avg_ms / 1000:.3f}")
        rate = _finite(stats.get('error_rate'), 0.0)
        if rate > 0:
            failures += 1
            raw_count = stats.get('count')
            if raw_count is None:
                raw_count = stats.get('total_requests')
            count = max(0, int(_finite(raw_count, 0.0)))
            failed = f'{_failed(count, rate)} of {count} requests failed' if count else 'requests failed'
            failure = ET.SubElement(case, 'failure', message=f'Error rate: {rate:g}% ({failed})')
            failure.text = (f"P95: {stats.get('p95_response_time', 'N/A')}ms, "
                            f"P99: {stats.get('p99_response_time', 'N/A')}ms")
    throughput = _finite(summary.throughput, 0.0)
    total_requests = max(0, int(_finite(summary.total_requests, 0.0)))
    raw_duration = total_requests / throughput if throughput > 0 and total_requests > 0 else 0.0
    duration = raw_duration if math.isfinite(raw_duration) else 0.0
    suite.set('tests', str(len(cases)))
    suite.set('failures', str(failures))
    suite.set('time', f'{duration:.3f}')
    if timestamp:
        suite.set('timestamp', timestamp)
    # Whole-run numbers for jobs that plot them; JUnit readers ignore unknown properties.
    properties = ET.SubElement(suite, 'properties')
    for key, value in (('total_requests', summary.total_requests),
                       ('failed_requests', _failed(total_requests, summary.error_rate)),
                       ('error_rate_percent', summary.error_rate), ('throughput_per_second', summary.throughput),
                       ('avg_response_time_ms', summary.avg_response_time),
                       ('p95_response_time_ms', (summary.percentiles or {}).get('p95')),
                       ('p99_response_time_ms', (summary.percentiles or {}).get('p99'))):
        if value is not None:
            if isinstance(value, bool) or (isinstance(value, float) and not math.isfinite(value)):
                continue
            ET.SubElement(properties, 'property', name=key, value=f'{value:g}' if isinstance(value, float) else str(value))
    suite.remove(properties)
    suite.insert(0, properties)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(suite, encoding='utf-8')
