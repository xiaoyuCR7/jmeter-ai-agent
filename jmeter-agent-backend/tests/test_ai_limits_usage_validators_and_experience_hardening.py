"""Regression tests for model_limits, usage, watchdog_agent, validators, and experience hardening."""

from types import SimpleNamespace

import httpx
import pytest

from app.models.schemas import DetailedTestSummary, TestExecutionInfo, TestExecutionStatus
from app.services.ai import model_limits, usage
from app.services.ai.agents import watchdog_agent
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.ai.memory import experience
from app.services.ai.memory.validators import FactValidator


@pytest.mark.asyncio
async def test_model_limits_resolves_env_prefixed_api_key(monkeypatch):
    monkeypatch.setenv('TEST_LIMITS_KEY', 'sk-resolved-secret')
    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={'data': [{'id': 'demo-model', 'context_window': 131072}]})

    transport = httpx.MockTransport(handler)
    size = await model_limits._ask_provider(
        {
            'model': 'demo-model',
            'api_key': 'env:TEST_LIMITS_KEY',
            'api_base': 'https://api.example.com/v1',
            'adapter_type': 'openai',
        },
        transport=transport,
    )
    assert size == 131072
    assert captured_headers.get('authorization') == 'Bearer sk-resolved-secret'


def test_usage_record_handles_non_finite_bool_and_unparseable_values():
    with usage.metered() as used:
        usage.record(float('nan'), float('inf'))
        usage.record(True, 'not-a-number')
        usage.record('120', 45)
    assert used == {'calls': 3, 'input_tokens': 120, 'output_tokens': 45}

    resp = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens='100',
            cache_creation_input_tokens=True,
            cache_read_input_tokens=float('nan'),
            output_tokens='50',
        )
    )
    # Outside meter: should be a safe no-op even with weird values
    usage.record_anthropic(resp)

    with usage.metered() as used2:
        usage.record_anthropic(resp)
    assert used2 == {'calls': 1, 'input_tokens': 100, 'output_tokens': 50}


@pytest.mark.asyncio
async def test_watchdog_ignores_bool_and_non_finite_threads_and_targets(monkeypatch):
    execution = TestExecutionInfo(
        id='exec-wd-1',
        project_id='proj-wd',
        test_plan_id='plan-wd',
        jmx_path='/tmp/wd.jmx',
        status=TestExecutionStatus.COMPLETED,
        summary=DetailedTestSummary(
            total_requests=100,
            failed_requests=0,
            error_rate=0.0,
            avg_response_time=120.0,
            min_response_time=10.0,
            max_response_time=500.0,
            throughput=50.0,
            received_bytes_per_sec=0.0,
            sent_bytes_per_sec=0.0,
            percentiles={'p95': 300.0},
        ),
        context_snapshot={'test_config': {'concurrent_users': float('inf')}},
    )

    monkeypatch.setattr(watchdog_agent.store, 'peek_execution', lambda eid: execution if eid == 'exec-wd-1' else None)

    async def fake_build_evidence(*_a, **_kw):
        return SimpleNamespace(load_generator=None, requirements=None, throughput_cap=None, baseline=None, previous=None)

    monkeypatch.setattr(watchdog_agent.evidence_service, 'build_evidence', fake_build_evidence)
    monkeypatch.setattr(watchdog_agent, '_compute_gate', lambda _ev: ('FAIL', ['regression']))
    monkeypatch.setattr(
        watchdog_agent,
        '_collect_regressions',
        lambda _ev: [{'metric': 'p95_response_time', 'expected': True, 'operator': 'lte'}],
    )
    monkeypatch.setattr(watchdog_agent, '_build_git_correlation', lambda *_a, **_kw: ({}, []))

    agent = WatchdogAgent()
    report = await agent.investigate('exec-wd-1', deterministic_only=True, persist_hypotheses=False)
    assert report.gate_status == 'FAIL'
    assert report.root_cause_hypotheses
    assert report.root_cause_hypotheses[0].get('prediction') is None


def test_fact_validator_rejects_bool_and_non_finite_values():
    assert FactValidator._finite_float(True) is None
    assert FactValidator._finite_float(False) is None
    assert FactValidator._finite_float(float('nan')) is None
    assert FactValidator._finite_float(float('inf')) is None
    assert FactValidator._finite_float(42) == 42.0

    vals = FactValidator._values(
        [{'avg_response_time': True}, {'avg_response_time': float('inf')}, {'avg_response_time': 125.5}],
        'avg_response_time',
    )
    assert vals == [125.5]
    assert FactValidator._matches(float('nan'), 100.0, 'avg_response_time', 10.0, 0.05) is False
    assert FactValidator._matches(100.0, float('inf'), 'avg_response_time', 10.0, 0.05) is False


def test_experience_save_recovers_when_concurrent_delete_returns_none_from_update(monkeypatch):
    stored = {}

    class FakeStore:
        def __init__(self):
            self.first_get = True

        def get(self, doc_id):
            if self.first_get:
                self.first_get = False
                return SimpleNamespace(id=doc_id, metadata={'status': 'active', 'retired_reason': 'old'})
            return stored.get(doc_id)

        def update(self, doc_id, **kwargs):
            return None

        def add(self, doc):
            stored[doc.id] = doc

    monkeypatch.setattr(experience, 'lesson_store', FakeStore())
    saved = experience.save('proj-1', 'known_issue', 'Cache stampede', 'Use singleflight', ['cache'])
    assert saved is not None
    assert saved.title == 'Cache stampede'
    assert saved.id in stored


def test_experience_save_does_not_recreate_lesson_after_project_cleanup(monkeypatch):
    stored = {}

    class FakeStore:
        def get(self, doc_id):
            return SimpleNamespace(id=doc_id, metadata={'status': 'active'})

        def update(self, doc_id, **kwargs):
            experience.forget_project('proj-del')
            return None

        def delete_project(self, project_id, doc_types=None):
            stored.clear()
            return 1

        def add(self, doc):
            stored[doc.id] = doc

    monkeypatch.setattr(experience, 'lesson_store', FakeStore())
    with pytest.raises(LookupError):
        experience.save('proj-del', 'known_issue', 'Cleanup race', 'Should not reinsert', ['cleanup'])
    assert stored == {}


def test_experience_save_raises_when_conflict_fallback_update_returns_none(monkeypatch):
    import sqlite3

    class FakeStore:
        def __init__(self):
            self.gets = 0

        def get(self, doc_id):
            self.gets += 1
            if self.gets == 1:
                return None
            return SimpleNamespace(id=doc_id, metadata={'status': 'active'})

        def add(self, doc):
            raise sqlite3.IntegrityError('UNIQUE constraint failed')

        def update(self, doc_id, **kwargs):
            return None

    monkeypatch.setattr(experience, 'lesson_store', FakeStore())
    with pytest.raises(RuntimeError):
        experience.save('proj-race', 'known_issue', 'Conflict race', 'Unwritten', ['race'])


def test_fact_validator_compares_named_sampler_when_overall_ttft_is_infinite():
    sm = SimpleNamespace(
        ttft_avg_ms=float('inf'),
        ttft_max_ms=None,
        ttft_percentiles={},
        tpot_avg_ms=None,
        tpot_p95_ms=None,
        tpot_percentiles={},
        tokens_per_sec=None,
        per_stream_tokens_per_sec_avg=None,
        stream_interruption_rate=None,
        per_label={'checkout': {'ttft_avg': 42.0}},
    )
    fact = SimpleNamespace(
        execution_id='exec-ttft-1',
        summary=None,
        raw_summary=None,
        total_requests=3,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        throughput=10.0,
        percentiles={},
        streaming_metrics=sm,
        per_label={'checkout': {'count': 1, 'avg_response_time': 50.0}},
        labels=[{'label': 'checkout', 'count': 1, 'avg_response_time': 50.0, 'ttft_avg_ms': 42.0}],
        top_slow_labels=[],
        top_error_labels=[],
        comparison_context=None,
    )
    validator = FactValidator()
    res = validator.validate('checkout average TTFT 42 ms', fact)
    assert res.is_valid is True
    assert res.missing_fields == []


def test_fact_validator_handles_oversized_int_and_keeps_overall_separate_from_label():
    from types import SimpleNamespace
    from app.services.ai.memory.validators import FactValidator

    sm = SimpleNamespace(
        ttft_avg_ms=float("inf"),
        ttft_max_ms=None,
        ttft_percentiles={},
        tpot_avg_ms=None,
        tpot_p95_ms=None,
        tokens_per_sec=None,
        per_stream_tokens_per_sec_avg=None,
        stream_interruption_rate=None,
        per_label={"checkout": {"ttft_avg": 42.0}, "huge": {"ttft_avg": 10**400}},
    )
    fact = SimpleNamespace(
        execution_id="exec-overflow",
        summary=None,
        raw_summary=None,
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=100.0,
        min_response_time=10.0,
        max_response_time=200.0,
        throughput=10.0,
        percentiles={},
        streaming_metrics=sm,
        per_label={
            "checkout": {"ttft_avg": 42.0},
            "huge": {"ttft_avg": 10**400},
        },
        labels=[],
        top_slow_labels=[],
        top_error_labels=[],
        comparison_context=None,
    )
    validator = FactValidator()
    # Oversized integer should not raise OverflowError; it is treated as unavailable.
    res_huge = validator.validate("huge average TTFT 42 ms", fact)
    assert "ttft_avg" in res_huge.missing_fields

    # Explicit overall claim must NOT be satisfied by checkout's sampler value.
    res_mixed = validator.validate("checkout average TTFT 42 ms, overall average TTFT 42 ms", fact)
    assert "ttft_avg" in res_mixed.missing_fields


@pytest.mark.asyncio
async def test_detect_context_window_skips_provider_probe_when_disabled(monkeypatch):
    from app.services.ai import model_limits

    called = False

    async def boom(*_a, **_kw):
        nonlocal called
        called = True
        return 12345

    monkeypatch.setattr(model_limits, "_ask_provider", boom)
    size = await model_limits.detect_context_window(
        {"model": "unknown-disabled-model", "enabled": False, "api_key": "$SECRET_KEY"}
    )
    assert size is None
    assert called is False


@pytest.mark.asyncio
async def test_model_limits_refuses_sending_credentials_over_plain_http(monkeypatch):
    monkeypatch.setenv('TEST_HTTP_SECRET', 'sk-never-over-http')
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={'data': [{'id': 'demo-model', 'context_window': 65536}]})

    transport = httpx.MockTransport(handler)
    size = await model_limits._ask_provider(
        {
            'model': 'demo-model',
            'api_key': 'env:TEST_HTTP_SECRET',
            'api_base': 'http://provider.example.com/v1',
            'adapter_type': 'openai',
        },
        transport=transport,
    )
    assert size is None
    assert called is False

    # Credentialless local HTTP discovery still works.
    size_local = await model_limits._ask_provider(
        {
            'model': 'demo-model',
            'api_key': '',
            'api_base': 'http://localhost:11434/v1',
            'adapter_type': 'openai',
        },
        transport=transport,
    )
    assert size_local == 65536
    assert called is True


def test_fact_validator_listed_label_claim_compares_when_overall_is_non_finite():
    sm = SimpleNamespace(
        ttft_avg_ms=float('inf'),
        ttft_max_ms=None,
        ttft_percentiles={},
        tpot_avg_ms=None,
        tpot_p95_ms=None,
        tpot_percentiles={},
        tokens_per_sec=None,
        per_stream_tokens_per_sec_avg=None,
        stream_interruption_rate=None,
        per_label={'checkout': {'ttft_avg': 42.0}, 'search': {'ttft_avg': 88.0}},
    )
    fact = SimpleNamespace(
        execution_id='exec-listed-1',
        summary=None,
        raw_summary=None,
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        min_response_time=10.0,
        max_response_time=100.0,
        throughput=10.0,
        percentiles={},
        streaming_metrics=sm,
        per_label={'checkout': {'count': 5, 'avg_response_time': 50.0}, 'search': {'count': 5, 'avg_response_time': 80.0}},
        labels=[
            {'label': 'checkout', 'count': 5, 'avg_response_time': 50.0, 'ttft_avg_ms': 42.0},
            {'label': 'search', 'count': 5, 'avg_response_time': 80.0, 'ttft_avg_ms': 88.0},
        ],
        top_slow_labels=[],
        top_error_labels=[],
        comparison_context=None,
    )
    validator = FactValidator()
    res = validator.validate('checkout average TTFT 42 ms and search average TTFT 88 ms', fact)
    assert res.is_valid is True
    assert res.missing_fields == []


def test_experience_per_project_locks_do_not_block_unrelated_project(monkeypatch):
    import threading

    entered_save = threading.Event()
    release_save = threading.Event()
    deleted_projects = []
    save_wait_timed_out = threading.Event()

    class FakeStore:
        def get(self, doc_id):
            return None

        def add(self, doc):
            entered_save.set()
            if not release_save.wait(timeout=2.0):
                save_wait_timed_out.set()

        def delete_project(self, project_id, doc_types=None):
            deleted_projects.append(project_id)
            return 1

    monkeypatch.setattr(experience, 'lesson_store', FakeStore())
    t = threading.Thread(
        target=experience.save,
        args=('proj-a', 'known_issue', 'Slow save', 'Blocking on project A only', ['api']),
    )
    t.start()
    try:
        assert entered_save.wait(timeout=2.0)
        # Unrelated project B cleanup must complete without waiting for project A's save.
        assert experience.forget_project('proj-b') == 1
        assert not save_wait_timed_out.is_set()
        assert deleted_projects == ['proj-b']
    finally:
        release_save.set()
        t.join(timeout=2.0)


def test_validator_rejects_unmeasured_second_label_instead_of_reusing_prior_label():
    streaming = SimpleNamespace(
        total_streaming_samples=1,
        ttft_avg_ms=None,
        ttft_max_ms=None,
        ttft_p95_ms=None,
        ttft_percentiles={},
        tpot_avg_ms=None,
        tpot_p95_ms=None,
        tpot_percentiles={},
        tokens_per_sec=None,
        per_stream_tokens_per_sec_avg=None,
        stream_interruption_rate=None,
        per_label={'checkout': {'ttft_avg': 42.0}},
    )
    fact = SimpleNamespace(
        execution_id='exec-unmeasured-label',
        summary=None,
        raw_summary=None,
        total_requests=1,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        max_response_time=50.0,
        percentiles={},
        throughput=10.0,
        per_label={'checkout': {'count': 1, 'avg_response_time': 50.0}},
        streaming_metrics=streaming,
        comparison_context=None,
    )
    validator = FactValidator()
    res = validator.validate('checkout average TTFT 42 ms, login average TTFT 42 ms', fact)
    assert res.missing_fields == ['ttft_avg']


def test_validator_retains_inherited_label_for_run_subject_and_handles_long_whitespace():
    import time

    fact = SimpleNamespace(
        execution_id='exec-subj-1',
        summary=None,
        raw_summary=None,
        total_requests=10,
        failed_requests=0,
        error_rate=0.0,
        avg_response_time=50.0,
        max_response_time=100.0,
        percentiles={'p95': 90.0},
        throughput=10.0,
        per_label={'checkout': {'count': 10, 'p95_response_time': 100.0}},
        streaming_metrics=None,
        timeline_segments=[],
        comparison_context=None,
    )
    extra = {
        'baseline': {
            'overall': {'p95': [90.0]},
            'labels': {'checkout': {'p95': [80.0]}},
        }
    }
    validator = FactValidator()
    # "baseline" is a run subject, not an unmeasured label, so it must stay bound to "checkout".
    res = validator.validate('checkout P95 100 ms, baseline P95 80 ms', fact, extra_values=extra)
    assert res.is_valid is True
    assert res.mismatches == []

    # Long whitespace before an unmeasured label must not trigger ReDoS backtracking.
    t0 = time.monotonic()
    res_ws = validator.validate('checkout P95 100 ms,' + (' ' * 20000) + 'login P95 100 ms', fact)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert res_ws.is_valid is True  # unbound matches also_measured, key point is linear-time match


def test_validator_records_missing_when_named_label_has_only_non_finite_metric():
    from types import SimpleNamespace
    from app.models.schemas import FactSheet
    from app.services.ai.memory.validators import FactValidator

    fact = FactSheet(
        execution_id="exec-lbl-nan",
        module="plan-1",
        version="v1",
        test_type="load",
        total_requests=100,
        error_rate=0.0,
        avg_response_time=100.0,
        min_response_time=50.0,
        max_response_time=200.0,
        throughput=10.0,
        percentiles={"p95": 150.0},
        per_label={"checkout": {"avg_response_time": 100.0}},
    )
    fact.streaming_metrics = SimpleNamespace(
        ttft_avg_ms=120.0,
        ttft_max_ms=None,
        ttft_percentiles={},
        tpot_avg_ms=None,
        tpot_p95_ms=None,
        tokens_per_sec=None,
        stream_interruption_rate=None,
        per_label={"checkout": {"ttft_avg": float("nan")}},
    )
    res = FactValidator().validate("checkout TTFT 120ms", fact)
    assert not res.is_valid
    assert "ttft_avg" in res.missing_fields


def test_validator_continuation_matcher_linear_on_overlapping_zh_tokens():
    import time
    from app.services.ai.memory.validators import _is_continuation_only

    adversarial = "并且" * 2000 + "unknown_label"
    t0 = time.monotonic()
    assert _is_continuation_only(adversarial) is False
    assert time.monotonic() - t0 < 0.2
    assert _is_continuation_only("，并且同时对比") is True
    assert _is_continuation_only(", but **also** ") is True
    assert _is_continuation_only(" ** ") is True


def test_experience_save_rejects_stale_generation_or_missing_project(monkeypatch, tmp_path):
    from app.services.ai.memory import experience

    store = experience.LessonStore(str(tmp_path / "lessons.db"))
    monkeypatch.setattr(experience, "lesson_store", store)
    gen = experience.project_generation("proj-gone")
    experience.forget_project("proj-gone")

    with pytest.raises(LookupError):
        experience.save(
            "proj-gone",
            "known_issue",
            "Stale save",
            "Should not write after project deletion",
            [],
            expected_generation=gen,
        )
    with pytest.raises(LookupError):
        experience.save(
            "proj-gone",
            "known_issue",
            "Missing project",
            "Should not write when verify_exists is False",
            [],
            verify_exists=lambda: False,
        )
    assert experience.for_project("proj-gone", include_retired=True) == []
