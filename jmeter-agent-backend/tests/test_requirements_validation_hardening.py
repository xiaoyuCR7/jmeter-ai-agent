"""Regression tests for LoadProfile.target_tps finiteness and duplicate 40-char requirement IDs."""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services.requirements import (
    LoadProfile,
    PerformanceRequirements,
    extract_requirements,
)


@pytest.mark.parametrize('bad_tps', [float('inf'), float('-inf'), float('nan'), 'inf', 'Infinity', '-inf', 'nan'])
def test_load_profile_rejects_non_finite_target_tps(bad_tps):
    with pytest.raises(ValidationError):
        LoadProfile.model_validate({'target_tps': bad_tps})


@pytest.mark.asyncio
async def test_extract_requirements_caps_deduplicated_id_length():
    long_id = 'R' * 40
    payload = {
        'items': [
            {
                'id': long_id,
                'metric': 'p95',
                'operator': '<=',
                'value': 300,
                'unit': 'ms',
                'scope': 'global',
                'source': 'p95 <= 300ms',
            },
            {
                'id': long_id,
                'metric': 'p99',
                'operator': '<=',
                'value': 500,
                'unit': 'ms',
                'scope': 'global',
                'source': 'p99 <= 500ms',
            },
        ],
        'load_profile': {'concurrency': 50, 'target_tps': 100.0},
        'assumptions': [],
    }

    class _FakeAdapter:
        async def chat(self, _messages, **_kwargs):
            return SimpleNamespace(content=json.dumps(payload))

    result = await extract_requirements('p95 <= 300ms and p99 <= 500ms', _FakeAdapter(), source_name='spec.txt')
    assert len(result.items) == 2
    ids = [item.id for item in result.items]
    assert len(set(ids)) == 2
    assert all(len(item_id) <= 40 for item_id in ids)
    revalidated = PerformanceRequirements.model_validate(result.model_dump())
    assert [item.id for item in revalidated.items] == ids
