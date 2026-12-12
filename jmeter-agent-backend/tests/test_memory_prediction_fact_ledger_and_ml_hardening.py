"""Regression tests for memory prediction, fact_ledger, and ml_analysis hardening."""

from types import SimpleNamespace

import pytest

from app.models.schemas import DetailedTestSummary
from app.services.ai.memory import prediction
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ml_analysis import MLAnomalyDetector


def test_prediction_rejects_bool_and_malformed_dict_inputs():
    assert prediction._number(True) is None
    assert prediction._number(False) is None
    assert prediction._number(10**400) is None
    assert prediction.normalize({'metric': 'p95', 'change': 'below', 'value': True}, labels=None) is None
    assert prediction.describe({'metric': 'p95', 'change': 'invalid', 'value': 100}) == ''
    assert prediction.describe({'metric': 'p95', 'change': 'below', 'value': True}) == ''

    source = SimpleNamespace(execution_id='e1', percentiles={'p95': 100.0}, per_label={})
    run = SimpleNamespace(execution_id='e2', percentiles={'p95': 80.0}, per_label={})
    assert prediction.check_values({'metric': 'p95', 'change': 'bad', 'value': 10}, source, run) is None
    assert prediction.check_values({'metric': 'p95', 'change': 'below', 'value': True}, source, run) is None


def test_prediction_streaming_per_label_fallback_key():
    sm = SimpleNamespace(per_label={'chat': {'ttft_p95': 120.5}})
    fact = SimpleNamespace(per_label={}, streaming_metrics=sm)
    val = prediction._value(fact, {'metric': 'ttft_p95', 'label': 'chat'})
    assert val == 120.5


@pytest.mark.asyncio
async def test_fact_ledger_annotate_updates_version_and_module_columns_and_handles_corrupt_json(tmp_path):
    ledger = FactLedger(db_path=str(tmp_path / 'memory.db'))
    try:
        summary = DetailedTestSummary(
            total_requests=10,
            avg_response_time=50.0,
            min_response_time=10.0,
            max_response_time=100.0,
            error_rate=0.0,
            throughput=20.0,
            received_bytes_per_sec=100.0,
            sent_bytes_per_sec=50.0,
        )
        fact = FactLedger.compute_from_summary(summary, execution_id='exec-1', module='mod-a', version='v1')
        assert await ledger.save(fact) is True

        changed = await ledger.annotate('exec-1', module='mod-b', version='v2')
        assert changed is True

        db = await ledger._get_db()
        cursor = await db.execute(
            'SELECT module, test_plan_id, version, git_sha FROM fact_sheets WHERE execution_id = ?',
            ('exec-1',),
        )
        row = await cursor.fetchone()
        assert row == ('mod-b', 'mod-b', 'v2', 'v2')

        # Corrupt JSON row must return False cleanly instead of raising JSONDecodeError
        await db.execute(
            "UPDATE fact_sheets SET facts_json = '{not-json' WHERE execution_id = ?",
            ('exec-1',),
        )
        await db.commit()
        assert await ledger.annotate('exec-1', project_id='p1') is False
    finally:
        await ledger.close()


def test_ml_analysis_guards_booleans_overflow_and_short_ranges():
    detector = MLAnomalyDetector()
    # Short ranges list should not raise IndexError
    anomalies = detector._detect_spikes([10.0, 10.0, 10.0, 10.0, 500.0], 'response_time', ranges=['0-10s'])
    assert len(anomalies) == 1
    assert 'segment 4' in anomalies[0].description

    # Booleans and overflow in compare_to_baseline are skipped safely
    report = detector.compare_to_baseline(
        current={'avg_response_time': True, 'p95_response_time': 1e308, 'throughput': 100.0},
        baseline={'avg_response_time': 10.0, 'p95_response_time': 1e-308, 'throughput': False},
    )
    assert report.total_anomalies == 0
    assert report.summary == 'Insufficient comparable baseline metrics'

    # Booleans in timeline segments are coerced to 0.0 without crashing
    tl_report = detector.analyze_timeline([
        {'avg_response_time': True, 'error_rate': False, 'throughput': 100.0},
        {'avg_response_time': 10.0, 'error_rate': 0.0, 'throughput': 100.0},
        {'avg_response_time': 10.0, 'error_rate': 0.0, 'throughput': 100.0},
        {'avg_response_time': 10.0, 'error_rate': 0.0, 'throughput': 100.0},
    ])
    assert tl_report.health_score == 100.0


def test_prediction_normalize_rejects_boolean_and_overflow_threads():
    from app.services.ai.memory import prediction

    assert prediction.normalize({"metric": "p95", "change": "decrease", "value": 10, "threads": True}, []) is None
    assert prediction.normalize({"metric": "p95", "change": "decrease", "value": 10, "threads": 10**400}, []) is None
    ok = prediction.normalize({"metric": "p95", "change": "decrease", "value": 10}, [])
    assert ok is not None and "threads" not in ok


def test_prediction_normalize_preserves_after_prerequisite_when_threads_invalid():
    from app.services.ai.memory import prediction

    res = prediction.normalize(
        {'metric': 'p95', 'change': 'below', 'value': 100, 'threads': True, 'after': 'enable query cache'},
        labels=None,
    )
    assert res == {'metric': 'p95', 'change': 'below', 'value': 100.0, 'after': 'enable query cache'}
    assert 'threads' not in res
    assert prediction.checkable(res) is False
