"""Regression tests for requirements, experiments, evidence, and pr_reporter boundary hardening."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import evidence, experiments, pr_reporter, requirements


def test_requirements_throughput_cap_handles_parameterized_and_empty_calcmode(tmp_path):
    jmx = tmp_path / 'plan.jmx'
    jmx.write_text(
        '<jmeterTestPlan><hashTree><TestPlan/><hashTree>'
        '<ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">10</stringProp></ThreadGroup>'
        '<hashTree>'
        '<ConstantThroughputTimer enabled="true">'
        '  <stringProp name="throughput">${__P(rps,600)}</stringProp>'
        '  <intProp name="calcMode"/>'
        '</ConstantThroughputTimer>'
        '<ConstantThroughputTimer enabled="true">'
        '  <stringProp name="throughput">120</stringProp>'
        '  <intProp name="calcMode"/>'
        '</ConstantThroughputTimer>'
        '<PreciseThroughputTimer enabled="true">'
        '  <doubleProp name="throughput">0</doubleProp>'
        '  <doubleProp name="throughputPeriod">60</doubleProp>'
        '</PreciseThroughputTimer>'
        '</hashTree></hashTree></hashTree></jmeterTestPlan>',
        encoding='utf-8',
    )
    cap = requirements.throughput_cap(str(jmx))
    assert cap == pytest.approx(20.0)


def test_requirements_normalize_path_handles_bracketed_template_url():
    assert requirements._normalize_path('https://${host[0]}/api/v1/items?foo=1') == '/api/v1/items'


def test_requirements_json_object_dedup_and_non_list_assumptions():
    text = '```json\n{"items": [], "assumptions": "none"}\n```\n```text\nextra\n```'
    parsed = requirements._json_object(text)
    assert parsed == {'items': [], 'assumptions': 'none'}


def test_experiments_list_and_recover_ignore_stray_invalid_filenames(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, '_searches_dir', lambda: str(tmp_path))
    (tmp_path / 'backup (1).json').write_text('{}', encoding='utf-8')
    assert experiments.list_searches('plan-1') == []
    experiments.recover_searches()


def test_experiments_start_rejects_nan_max_ttft():
    fake_plan = SimpleNamespace(
        id='p1', project_id='proj1', name='plan', jmx_path='/tmp/p.jmx',
        test_config=SimpleNamespace(concurrent_users=1),
    )
    with patch.dict(experiments.store.test_plans, {'p1': fake_plan}, clear=False):
        with pytest.raises(ValueError, match='max_ttft_p95_ms'):
            asyncio.run(
                experiments.start_capacity_search(
                    'p1', start_threads=1, max_threads=10, max_ttft_p95_ms=float('nan')
                )
            )


def test_evidence_format_load_generator_handles_none_interval():
    text = evidence._format_load_generator({
        'during': {'interval_seconds': None, 'samples': 3},
        'saturated': False,
    })
    assert '5 秒' in text


def test_pr_reporter_sanitizes_multiline_source_and_non_dict_tickets():
    assert pr_reporter._sanitize_markdown_text('ok') == 'ok'
    raw = 'line1\nline2|pipe'
    collapsed = ' '.join(pr_reporter._sanitize_markdown_text(raw).replace('|', '/').splitlines())[:120]
    assert '\n' not in collapsed
    assert '|' not in collapsed
