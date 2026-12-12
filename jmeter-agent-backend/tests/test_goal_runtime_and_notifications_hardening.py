"""Regression tests for goal_runtime timezone normalization and notifications metric preservation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.schemas import TestExecutionStatus
from app.services import goal_runtime, notifications


def test_goal_runtime_parse_iso_converts_non_utc_offset_to_utc_naive():
    # 2026-05-01T18:00:00+08:00 == 2026-05-01T10:00:00 UTC
    parsed = goal_runtime._parse_iso('2026-05-01T18:00:00+08:00')
    assert parsed == datetime(2026, 5, 1, 10, 0, 0)
    assert parsed.tzinfo is None


@pytest.mark.asyncio
async def test_find_latest_completed_execution_id_compares_aware_timestamps_in_utc(monkeypatch):
    # exec_older: 18:00+08:00 => 10:00 UTC
    # exec_newer: 11:00Z      => 11:00 UTC (actually 1 hour newer!)
    tz_plus_8 = timezone(timedelta(hours=8))
    exec_older = SimpleNamespace(
        id='exec-older',
        project_id='p1',
        test_plan_id='plan-1',
        status=TestExecutionStatus.COMPLETED,
        summary=SimpleNamespace(total_requests=10),
        end_time=datetime(2026, 5, 1, 18, 0, 0, tzinfo=tz_plus_8),
        start_time=None,
    )
    exec_newer = SimpleNamespace(
        id='exec-newer',
        project_id='p1',
        test_plan_id='plan-1',
        status=TestExecutionStatus.COMPLETED,
        summary=SimpleNamespace(total_requests=10),
        end_time=datetime(2026, 5, 1, 11, 0, 0, tzinfo=timezone.utc),
        start_time=None,
    )
    monkeypatch.setattr(
        goal_runtime,
        'store',
        SimpleNamespace(executions={'exec-older': exec_older, 'exec-newer': exec_newer}),
    )

    class _EmptyScalars:
        def all(self):
            return []

    class _EmptyResult:
        def scalars(self):
            return _EmptyScalars()

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, stmt):
            return _EmptyResult()

    monkeypatch.setattr(goal_runtime, 'get_session_factory', lambda: (lambda: _FakeSession()))

    runtime = goal_runtime.GoalRuntime()
    latest = await runtime._find_latest_completed_execution_id('p1', 'plan-1')
    assert latest == 'exec-newer'


def test_notifications_key_metrics_preserves_zero_p95_and_p99():
    metrics = notifications._key_metrics({
        'total_requests': 10,
        'avg_response_time': 0.0,
        'p95_response_time': 0.0,
        'p99_response_time': 0.0,
        'percentiles': {},
        'error_rate': 0.0,
        'throughput': 100.0,
    })
    assert metrics['p95_response_time'] == 0.0
    assert metrics['p99_response_time'] == 0.0

    # Fallback to percentiles when top-level keys are None
    metrics_fallback = notifications._key_metrics({
        'p95_response_time': None,
        'p99_response_time': None,
        'percentiles': {'p95': 42.5, 'p99': 99.1},
    })
    assert metrics_fallback['p95_response_time'] == 42.5
    assert metrics_fallback['p99_response_time'] == 99.1
