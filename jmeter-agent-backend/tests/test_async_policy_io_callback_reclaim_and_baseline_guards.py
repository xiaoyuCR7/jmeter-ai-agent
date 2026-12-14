"""Regression tests for async policy/IO offloading, callback reclaim, and baseline peak_threads guards."""
from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.schemas import DetailedTestSummary, TestExecutionStatus
from app.services import baseline_compare, notifications
from app.services.confirmations import ConfirmationManager
from app.services.policy import PolicyDecision


def _make_summary(total_requests: int = 100, diagnostics=None) -> DetailedTestSummary:
    s = DetailedTestSummary(
        total_requests=total_requests,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=120.0,
        p50_response_time=45.0,
        p90_response_time=90.0,
        p95_response_time=100.0,
        p99_response_time=115.0,
        throughput=20.0,
        received_bytes_per_sec=0.0,
        sent_bytes_per_sec=0.0,
    )
    s.diagnostics = diagnostics
    return s


def test_reclaim_finished_callbacks_uses_peek_execution(monkeypatch):
    """_reclaim_finished_callbacks must use store.peek_execution instead of store.executions.get."""
    monkeypatch.setattr(notifications, '_execution_callbacks', {
        'run-done': ('https://example.com/cb1', 'proj-1'),
        'run-active': ('https://example.com/cb2', 'proj-1'),
        'run-missing': ('https://example.com/cb3', 'proj-1'),
    })
    peek_calls = []

    class _FakeExecutionsDict:
        def get(self, *_args, **_kwargs):
            raise AssertionError('store.executions.get must not be called on event loop')

    class _FakeStore:
        executions = _FakeExecutionsDict()

        def peek_execution(self, eid: str):
            peek_calls.append(eid)
            if eid == 'run-done':
                return SimpleNamespace(status=TestExecutionStatus.COMPLETED)
            if eid == 'run-active':
                return SimpleNamespace(status=TestExecutionStatus.RUNNING)
            return None

    with patch('app.services.storage.store', _FakeStore()):
        notifications._reclaim_finished_callbacks()

    assert set(peek_calls) == {'run-done', 'run-active', 'run-missing'}
    assert list(notifications._execution_callbacks.keys()) == ['run-active']


def test_peak_threads_and_comparability_notes_guard_malformed_diagnostics():
    """Malformed diagnostics, bool/negative/non-finite peak_threads, and huge ints must not crash."""
    for bad_diag in [
        None,
        'not-a-dict',
        {'load': None},
        {'load': 'not-a-dict'},
        {'load': {'peak_threads': True}},
        {'load': {'peak_threads': False}},
        {'load': {'peak_threads': 0}},
        {'load': {'peak_threads': -5}},
        {'load': {'peak_threads': math.nan}},
        {'load': {'peak_threads': math.inf}},
        {'load': {'peak_threads': '10'}},
    ]:
        s = _make_summary(diagnostics=bad_diag)
        assert baseline_compare._peak_threads(s) is None
        notes = baseline_compare.comparability_notes(s, _make_summary(diagnostics={'load': {'peak_threads': 10}}))
        assert not any(n['kind'] == 'load' for n in notes)

    # Valid peak_threads with >20% difference yields a load note
    s_old = _make_summary(diagnostics={'load': {'peak_threads': 10}})
    s_new = _make_summary(diagnostics={'load': {'peak_threads': 50}})
    notes = baseline_compare.comparability_notes(s_old, s_new)
    assert any(n['kind'] == 'load' and n['baseline'] == 10 and n['target'] == 50 for n in notes)

    # Overflow-prone integer difference is safely handled as exceeding tolerance
    s_huge = _make_summary(diagnostics={'load': {'peak_threads': 10**400}})
    notes_huge = baseline_compare.comparability_notes(s_old, s_huge)
    assert any(n['kind'] == 'load' for n in notes_huge)


@pytest.mark.asyncio
async def test_evidence_for_fallback_uses_peek_execution():
    """When get_execution_full fails, evidence_for must fall back to store.peek_execution."""
    peek_calls = []

    class _FakeExecutionsDict:
        def get(self, *_args, **_kwargs):
            raise AssertionError('store.executions.get must not be called in async evidence_for')

        def values(self):
            return []

    class _FakeStore:
        executions = _FakeExecutionsDict()

        async def get_execution_full(self, _eid: str):
            raise RuntimeError('db unavailable')

        def peek_execution(self, eid: str):
            peek_calls.append(eid)
            return SimpleNamespace(summary=_make_summary(total_requests=100))

    fake_baseline = {
        'id': 'base-1',
        'name': 'Prod Baseline',
        'execution_id': 'exec-base',
        'metrics_snapshot': {},
    }
    exec_obj = SimpleNamespace(
        id='exec-cur',
        project_id='proj-1',
        test_plan_id='plan-1',
        start_time=None,
        context_snapshot={},
    )
    with patch('app.services.storage.store', _FakeStore()), \
         patch.object(baseline_compare, '_active_baseline', AsyncMock(return_value=fake_baseline)):
        result = await baseline_compare.evidence_for(exec_obj, _make_summary(total_requests=100))

    assert peek_calls == ['exec-base']
    assert result['baseline'] is not None


@pytest.mark.asyncio
async def test_confirmations_ask_with_policy_offloads_to_thread(monkeypatch):
    """ask_with_policy and _consume_ticket must offload load_policy/evaluate via asyncio.to_thread."""
    broker = ConfirmationManager()
    monkeypatch.setattr('app.services.confirmations.settings.POLICY_FILE', '/tmp/fake-policy.yaml')

    fake_eval = MagicMock()
    fake_eval.require_script_approval = True
    fake_eval.evaluate.return_value = PolicyDecision(action='deny', reason='denied by test', matched_rule='test')

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, '__name__', repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    with patch('app.services.confirmations.load_policy', return_value=fake_eval), \
         patch('app.services.confirmations.asyncio.to_thread', side_effect=_spy_to_thread):
        outcome = await broker.ask_with_policy('run_jmeter', {'test_plan_id': 'p1'}, None)
        assert outcome.status == 'denied'
        assert '_eval_policy' in to_thread_calls

        to_thread_calls.clear()
        outcome2 = await broker._consume_ticket('t1', 'run_jmeter', {'test_plan_id': 'p1'}, None)
        assert outcome2.status == 'denied'
        assert '_eval_ticket_policy' in to_thread_calls


@pytest.mark.asyncio
async def test_experiments_run_step_offloads_policy_check():
    """_run_step must offload _check_step_policy via asyncio.to_thread."""
    from app.services import experiments

    step = SimpleNamespace(threads=50, execution_id=None, status='pending', note='')
    search = SimpleNamespace(
        id='cap-1',
        steps=[step],
        confirm_stop=False,
        refine_steps=0,
        step_duration_seconds=30,
    )
    to_thread_funcs = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_funcs.append(func)
        return await real_to_thread(func, *args, **kwargs)

    with patch.object(experiments, '_check_step_policy', return_value='blocked by policy') as mock_check, \
         patch.object(experiments, '_save', return_value=None), \
         patch('app.services.experiments.asyncio.to_thread', side_effect=_spy_to_thread):
        ok = await experiments._run_step(search, SimpleNamespace(id='p1'), step, {})

    assert ok is False
    assert step.status == 'stopped'
    assert step.note == 'blocked by policy'
    assert mock_check in to_thread_funcs
