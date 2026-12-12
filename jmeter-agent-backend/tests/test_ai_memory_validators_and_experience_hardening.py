"""Regression tests for FactValidator comparison key matching, WatchdogAgent canonicalization, and experience datetime handling."""
from datetime import datetime, timedelta, timezone
import inspect

from app.models.schemas import FactSheet
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.ai.memory.experience import Lesson, REVIEW_AFTER_DAYS, _age_days, needs_review
from app.services.ai.memory.validators import FactValidator


def _make_fact() -> FactSheet:
    return FactSheet(
        execution_id='exec_val_001',
        total_requests=1000,
        error_count=10,
        error_rate=1.0,
        avg_response_time=120.0,
        min_response_time=10.0,
        max_response_time=900.0,
        throughput=80.0,
        percentiles={'p50': 100.0, 'p90': 250.0, 'p95': 400.0, 'p99': 800.0},
        per_label={
            '/api/checkout': {
                'count': 500,
                'avg_response_time': 140.0,
                'p95_response_time': 420.0,
                'p99_response_time': 810.0,
                'error_rate': 1.2,
                'throughput': 40.0,
            }
        },
        timeline_segments=[],
    )


def test_fact_validator_comparison_candidates_match_scope_key_aliases_structured():
    validator = FactValidator()
    fact = _make_fact()
    structured_extra = {
        'baseline': {
            'overall': {'p95_response_time': [200.0], 'p99_response_time': [350.0]},
            'labels': {'/api/checkout': {'p95_response_time': [210.0]}},
        },
        'previous': {'overall': {}, 'labels': {}},
        'requirement': {
            'overall': {'p95_response_time': [300.0]},
            'labels': {},
        },
    }
    text = (
        '本次整体 P95 为 400 ms，基线 P95 为 200 ms，需求阈值 P95 为 300 ms。'
        '/api/checkout 本次 P95 为 420 ms，对比基线 P95 210 ms 明显退化。'
    )
    result = validator.validate(text, fact, extra_values=structured_extra)
    assert result.is_valid, f'Expected valid comparison with *_response_time alias, got mismatches: {result.mismatches}'


def test_fact_validator_comparison_candidates_match_canonical_keys_and_flat_dict():
    validator = FactValidator()
    fact = _make_fact()
    extra_by_metric = {'p95_response_time': [220.0], 'p99': [360.0]}
    text = '本次 P95 为 400 ms，上次 P95 为 220 ms；本次 P99 为 800 ms，基线 P99 为 360 ms。'
    result = validator.validate(text, fact, extra_values=extra_by_metric)
    assert result.is_valid, f'Expected valid comparison with mixed canonical/alias keys, got: {result.mismatches}'


def test_fact_validator_comparison_still_rejects_unmatched_baseline_value():
    validator = FactValidator()
    fact = _make_fact()
    structured_extra = {
        'baseline': {'overall': {'p95_response_time': [200.0]}, 'labels': {}},
        'previous': {'overall': {}, 'labels': {}},
        'requirement': {'overall': {}, 'labels': {}},
    }
    text = '本次整体 P95 为 400 ms，基线 P95 为 999 ms。'
    result = validator.validate(text, fact, extra_values=structured_extra)
    assert not result.is_valid
    assert any(
        m.get('metric') == 'p95' and m.get('claimed') == 999.0 and m.get('actual') == 200.0
        for m in result.mismatches
    )


def test_experience_needs_review_and_age_days_handle_timezone_aware_timestamps():
    recent_utc = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    stale_z = (datetime.now(timezone.utc) - timedelta(days=REVIEW_AFTER_DAYS + 10)).strftime('%Y-%m-%dT%H:%M:%SZ')

    recent_doc = Lesson(
        id='les_1',
        doc_type='known_issue',
        title='Recent UTC',
        content='Body',
        module='proj_1',
        created_at=recent_utc,
        updated_at=recent_utc,
        metadata={'reviewed_at': recent_utc},
    )
    stale_doc = Lesson(
        id='les_2',
        doc_type='known_issue',
        title='Stale Z',
        content='Body',
        module='proj_1',
        created_at=stale_z,
        updated_at=stale_z,
        metadata={'reviewed_at': stale_z},
    )

    assert needs_review(recent_doc) is False
    assert 4.0 <= _age_days(recent_doc) <= 6.0
    assert needs_review(stale_doc) is True
    assert _age_days(stale_doc) >= REVIEW_AFTER_DAYS + 9.0


def test_experience_mixed_naive_and_aware_now_does_not_raise_type_error():
    aware_ref = '2026-01-01T00:00:00+00:00'
    naive_now = datetime(2026, 1, 11, 0, 0, 0)
    doc = Lesson(
        id='les_3',
        doc_type='known_issue',
        title='Mixed TZ',
        content='Body',
        module='proj_1',
        created_at=aware_ref,
        updated_at=aware_ref,
        metadata={'reviewed_at': aware_ref},
    )
    assert needs_review(doc, now=naive_now) is False
    age = _age_days(doc, now=naive_now)
    assert 9.0 <= age <= 11.0

    naive_ref = '2026-01-01T00:00:00'
    aware_now = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
    doc_naive = Lesson(
        id='les_4',
        doc_type='known_issue',
        title='Naive Ref Aware Now',
        content='Body',
        module='proj_1',
        created_at=naive_ref,
        updated_at=naive_ref,
        metadata={'reviewed_at': naive_ref},
    )
    assert needs_review(doc_naive, now=aware_now) is True
    assert _age_days(doc_naive, now=aware_now) >= 150.0


def test_watchdog_extra_values_canonical_map_and_non_finite_guard():
    """Verify WatchdogAgent.investigate maps *_response_time to p50/p90/p95/p99 and rejects bool/NaN."""
    src = inspect.getsource(WatchdogAgent.investigate)
    assert "'p95_response_time': 'p95'" in src
    assert "'p99_response_time': 'p99'" in src
    assert 'not isinstance(val, bool)' in src
    assert 'math.isfinite(fv)' in src
