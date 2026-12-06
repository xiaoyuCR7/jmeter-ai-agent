"""Tests for PR-E: read-only Git diff correlator and code-level read-only WatchdogAgent."""
import subprocess
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.models.schemas import (
    DetailedTestSummary,
    TestConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
)
from app.services import baseline_compare, git_context, requirements as requirement_service
from app.services.ai.agent.tool_registry import Tool
from app.services.ai.agents.watchdog_agent import WatchdogAgent, build_watchdog_tools
from app.services.storage import store


def _init_temp_git_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    run = lambda *args: subprocess.run(
        ['git', '-C', str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    run('init')
    run('config', 'user.email', 'ci@example.com')
    run('config', 'user.name', 'CI Bot')

    (repo_dir / 'app').mkdir(parents=True, exist_ok=True)
    (repo_dir / 'app' / 'orders.py').write_text('def list_orders():\n    return []\n', encoding='utf-8')
    run('add', '.')
    run('commit', '-m', 'baseline: fast orders query')
    base_sha = run('rev-parse', 'HEAD')

    (repo_dir / 'app' / 'orders.py').write_text(
        'def list_orders():\n    # N+1 slow query regression\n    return [i for i in range(10000)]\n',
        encoding='utf-8',
    )
    run('add', '.')
    run('commit', '-m', 'feat: add unindexed orders scan')
    head_sha = run('rev-parse', 'HEAD')
    return base_sha, head_sha


@pytest.mark.parametrize('bad_sha', [
    '--upload-pack=evil',
    '-n',
    'abc123; rm -rf /',
    'HEAD~1',
    'not-a-hex-sha',
    '12345',
    'a' * 41,
    '',
])
def test_validate_git_sha_blocks_injection_and_malformed_inputs(bad_sha):
    with pytest.raises(ValueError):
        git_context.validate_git_sha(bad_sha)


def test_inspect_git_changes_reads_diff_between_two_shas_and_truncates(tmp_path):
    repo_dir = tmp_path / 'sample_repo'
    base_sha, head_sha = _init_temp_git_repo(repo_dir)

    ctx = git_context.inspect_git_changes(
        base_sha=base_sha,
        head_sha=head_sha,
        repo_root=str(repo_dir),
        max_diff_bytes=300,
    )
    assert ctx.base_sha == base_sha
    assert ctx.git_sha == head_sha
    assert 'app/orders.py' in ctx.changed_files
    assert 'orders.py' in ctx.diff_stat
    assert 'unindexed orders scan' in ctx.commit_message
    assert len(ctx.diff_excerpt.encode('utf-8')) <= 320


def test_build_watchdog_tools_rejects_write_and_execute_tools():
    async def dummy():
        return {}

    write_tool = Tool(name='dangerous_write', description='mutates state', parameters={}, handler=dummy, risk='write')
    exec_tool = Tool(name='dangerous_exec', description='runs jmeter', parameters={}, handler=dummy, risk='execute')

    with pytest.raises(RuntimeError, match='read-only tools only'):
        build_watchdog_tools(extra_tools=[write_tool])

    with pytest.raises(RuntimeError, match='read-only tools only'):
        build_watchdog_tools(extra_tools=[exec_tool])

    # Default read-only registry succeeds and contains zero write/execute tools
    reg = build_watchdog_tools()
    tools = reg.list_tools()
    assert len(tools) >= 3
    assert all(t.risk == 'read' and not t.require_confirmation for t in tools)


@pytest.mark.asyncio
async def test_watchdog_agent_deterministic_zero_llm_key_correlates_git_diff(tmp_path, monkeypatch):
    repo_dir = tmp_path / 'repo'
    base_sha, head_sha = _init_temp_git_repo(repo_dir)
    monkeypatch.setattr(settings, 'GIT_REPO_ROOT', str(repo_dir))

    plan = TestPlanInfo(
        id='plan_wd',
        project_id='proj_wd',
        name='Orders API',
        jmx_path=str(tmp_path / 'orders.jmx'),
        created_at=datetime.now(),
        test_config=TestConfig(test_type='concurrency', concurrent_users=20),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, 'plan_wd', plan)

    base_summary = DetailedTestSummary(
        total_requests=200, avg_response_time=45.0, min_response_time=10.0, max_response_time=120.0,
        error_rate=0.0, throughput=120.0, received_bytes_per_sec=1000.0, sent_bytes_per_sec=500.0,
        p95_response_time=80.0, p99_response_time=110.0, percentiles={'p50': 40.0, 'p95': 80.0, 'p99': 110.0},
    )
    head_summary = DetailedTestSummary(
        total_requests=200, avg_response_time=210.0, min_response_time=30.0, max_response_time=950.0,
        error_rate=0.5, throughput=42.0, received_bytes_per_sec=1000.0, sent_bytes_per_sec=500.0,
        p95_response_time=480.0, p99_response_time=820.0, percentiles={'p50': 180.0, 'p95': 480.0, 'p99': 820.0},
    )

    base_exec = TestExecutionInfo(
        id='exec_base_wd', project_id='proj_wd', test_plan_id='plan_wd',
        status=TestExecutionStatus.COMPLETED, jmx_path=plan.jmx_path,
        summary=base_summary, context_snapshot={'git': {'git_sha': base_sha}},
    )
    head_exec = TestExecutionInfo(
        id='exec_head_wd', project_id='proj_wd', test_plan_id='plan_wd',
        status=TestExecutionStatus.COMPLETED, jmx_path=plan.jmx_path,
        summary=head_summary,
        context_snapshot={
            'test_config': {'concurrent_users': 20, 'test_type': 'concurrency'},
            'git': {'git_sha': head_sha, 'pr_number': 77},
        },
    )
    monkeypatch.setitem(store.executions, 'exec_base_wd', base_exec)
    monkeypatch.setitem(store.executions, 'exec_head_wd', head_exec)

    monkeypatch.setattr(requirement_service, 'get_requirements', AsyncMock(return_value=None))
    monkeypatch.setattr(
        baseline_compare,
        '_active_baseline',
        AsyncMock(return_value={
            'id': 'bl_wd',
            'name': 'main-baseline',
            'execution_id': 'exec_base_wd',
            'metrics_snapshot': baseline_compare.snapshot_of(base_summary),
        }),
    )

    agent = WatchdogAgent()
    report = await agent.investigate('exec_head_wd', deterministic_only=True, persist_hypotheses=False)

    assert report.mode == 'deterministic'
    assert report.gate_status == 'fail'
    assert report.regression_findings
    assert report.git_context is not None
    assert report.git_context['base_sha'] == base_sha
    assert report.git_context['git_sha'] == head_sha
    assert 'app/orders.py' in report.git_context['changed_files']
    assert report.suspect_commits and 'app/orders.py' in report.suspect_commits[0]['changed_files']
    assert report.root_cause_hypotheses and '【假设】' in report.root_cause_hypotheses[0]['statement']
    assert report.recommended_verification is not None
    assert report.recommended_verification['auto_executed'] is False
    assert report.fact_validation['valid'] is True
    assert report.fact_validation['mismatches'] == []


@pytest.mark.asyncio
async def test_watchdog_agent_llm_mode_validates_claims_with_fact_validator(tmp_path, monkeypatch):
    monkeypatch.setattr(requirement_service, 'get_requirements', AsyncMock(return_value=None))
    monkeypatch.setattr(baseline_compare, '_active_baseline', AsyncMock(return_value=None))

    summary = DetailedTestSummary(
        total_requests=150, avg_response_time=50.0, min_response_time=10.0, max_response_time=200.0,
        error_rate=0.0, throughput=75.0, received_bytes_per_sec=500.0, sent_bytes_per_sec=200.0,
        p95_response_time=120.0, p99_response_time=180.0, percentiles={'p50': 45.0, 'p95': 120.0, 'p99': 180.0},
    )
    exe = TestExecutionInfo(
        id='exec_llm_wd', project_id='proj_llm', test_plan_id='plan_llm',
        status=TestExecutionStatus.COMPLETED, jmx_path=str(tmp_path / 'p.jmx'),
        summary=summary, context_snapshot={},
    )
    monkeypatch.setitem(store.executions, 'exec_llm_wd', exe)

    class FakeAdapter:
        async def generate(self, prompt: str):
            return type('Resp', (), {'content': '【假设】本次 P95 为 120ms，P99 为 180ms，吞吐量 75 TPS，错误率 0%。'})()

    agent = WatchdogAgent(adapter=FakeAdapter())
    report = await agent.investigate('exec_llm_wd', deterministic_only=False, persist_hypotheses=False)
    assert report.mode == 'llm_verified'
    assert report.fact_validation['valid'] is True
    assert report.fact_validation['mismatches'] == []
