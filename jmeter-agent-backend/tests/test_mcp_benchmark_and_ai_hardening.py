"""Regression tests for MCP benchmark policy/headers, git_context, ml_analysis, persistence, and AI helpers."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import settings
from app.services import execution_persistence, git_context, mcp_benchmark, ml_analysis
from app.services.ai import analyzer, providers, usage


def test_mcp_benchmark_headless_without_policy_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'POLICY_FILE', '')
    with patch(
        'app.services.mcp_benchmark.resolve_and_validate_stream_target_url',
        return_value=('https://example.com/mcp', ['93.184.216.34']),
    ):
        with pytest.raises(ValueError, match='POLICY_FILE|Policy|fail-closed'):
            mcp_benchmark.resolve_and_validate_mcp_target_url('https://example.com/mcp')


def test_git_context_format_handles_non_list_changed_files():
    rendered = git_context.format_for_prompt({
        'git_sha': 'abcdef123456',
        'changed_files': 'not-a-list',
    })
    assert 'abcdef1234' in rendered


def test_ml_analysis_handles_none_and_nan_segments():
    detector = ml_analysis.MLAnomalyDetector()
    result = detector.analyze_timeline([
        {'time_range': '0-10s', 'avg_response_time': 100, 'error_rate': None, 'throughput': float('nan')},
        {'time_range': '10-20s', 'avg_response_time': 110, 'error_rate': 0.0, 'throughput': 50},
        {'time_range': '20-30s', 'avg_response_time': 105, 'error_rate': 0.0, 'throughput': 52},
    ])
    assert result is not None


def test_ai_usage_record_anthropic_handles_none_input_tokens():
    resp = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=None,
            output_tokens=10,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=None,
        )
    )
    with usage.metered() as used:
        usage.record_anthropic(resp)
    assert used['input_tokens'] == 5
    assert used['output_tokens'] == 10


def test_ai_analyzer_parse_response_rejects_none_with_type_error():
    inst = analyzer.TestAnalyzer.__new__(analyzer.TestAnalyzer)
    with pytest.raises(TypeError, match='non-string'):
        inst._parse_response(None)  # type: ignore[arg-type]


def test_ai_providers_is_local_handles_malformed_ipv6_url():
    assert providers.is_local('http://[::1') is False


def test_persist_project_raises_lookup_error_on_concurrent_delete():
    fake_project = SimpleNamespace(
        id='proj-del',
        storage_version=1,
        model_dump=lambda **kwargs: {
            'id': 'proj-del',
            'name': 'P',
            'environment': {'base_url': 'http://localhost'},
            'environments': [],
        },
        model_copy=lambda deep=True: fake_project,
    )
    with patch.object(execution_persistence.db_store, 'get_project', new=AsyncMock(return_value={'id': 'proj-del'})), \
         patch.object(execution_persistence.db_store, 'update_project', new=AsyncMock(return_value=None)):
        with pytest.raises(LookupError, match='Project not registered'):
            asyncio.run(execution_persistence.persist_project(fake_project, create=None))
