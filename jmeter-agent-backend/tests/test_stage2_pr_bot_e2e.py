"""Stage 2 Milestone E2E test: PR introduces slow query -> Git Diff -> Watchdog -> Idempotent PR Comment."""
import subprocess
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.schemas import (
    DetailedTestSummary,
    TestConfig,
    TestExecutionInfo,
    TestExecutionStatus,
    TestPlanInfo,
)
from app.services import baseline_compare, git_context, pr_reporter, requirements as requirement_service
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.storage import store


def _create_slow_query_pr_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = git_context._clean_git_env()
    run = lambda *args: subprocess.run(
        ['git', '-C', str(repo_dir), *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    run('init')
    run('config', 'user.email', 'dev@example.com')
    run('config', 'user.name', 'Dev Engineer')

    queries_dir = repo_dir / 'app' / 'queries'
    queries_dir.mkdir(parents=True, exist_ok=True)
    orders_file = queries_dir / 'orders.py'
    orders_file.write_text(
        'def fetch_recent_orders(conn, limit=50):\n'
        '    return conn.execute("SELECT id, total FROM orders ORDER BY id DESC LIMIT ?", (limit,))\n',
        encoding='utf-8',
    )
    run('add', '.')
    run('commit', '-m', 'chore: indexed orders query baseline')
    base_sha = run('rev-parse', 'HEAD')

    orders_file.write_text(
        'def fetch_recent_orders(conn, limit=50):\n'
        '    # Regression: full table scan + N+1 per-row lookup\n'
        '    rows = conn.execute("SELECT * FROM orders WHERE CAST(total AS TEXT) LIKE \'%9%\'")\n'
        '    return [conn.execute("SELECT * FROM order_items WHERE order_id = ?", (r[0],)) for r in rows[:limit]]\n',
        encoding='utf-8',
    )
    run('add', '.')
    run('commit', '-m', 'feat(orders): enrich order listing with item lookup')
    pr_sha = run('rev-parse', 'HEAD')
    return base_sha, pr_sha


@pytest.mark.asyncio
async def test_stage2_pr_slow_query_end_to_end(tmp_path, monkeypatch):
    repo_dir = tmp_path / 'orders_repo'
    base_sha, pr_sha = _create_slow_query_pr_repo(repo_dir)
    monkeypatch.setattr(settings, 'GIT_REPO_ROOT', str(repo_dir))
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'local')

    plan_id = 'plan_orders_e2e'
    project_id = 'proj_orders_e2e'
    jmx_path = tmp_path / 'orders_load.jmx'
    jmx_path.write_text('<jmeterTestPlan/>', encoding='utf-8')

    plan = TestPlanInfo(
        id=plan_id,
        project_id=project_id,
        name='Orders Listing Load Test',
        jmx_path=str(jmx_path),
        created_at=datetime.now(),
        test_config=TestConfig(test_type='concurrency', concurrent_users=30),
        endpoints_count=1,
    )
    monkeypatch.setitem(store.test_plans, plan_id, plan)

    base_summary = DetailedTestSummary(
        total_requests=300, avg_response_time=42.0, min_response_time=8.0, max_response_time=140.0,
        error_rate=0.0, throughput=150.0, received_bytes_per_sec=2000.0, sent_bytes_per_sec=800.0,
        p95_response_time=95.0, p99_response_time=125.0,
        percentiles={'p50': 38.0, 'p90': 78.0, 'p95': 95.0, 'p99': 125.0},
    )
    pr_summary = DetailedTestSummary(
        total_requests=300, avg_response_time=340.0, min_response_time=25.0, max_response_time=1600.0,
        error_rate=2.5, throughput=48.0, received_bytes_per_sec=1800.0, sent_bytes_per_sec=700.0,
        p95_response_time=780.0, p99_response_time=1420.0,
        percentiles={'p50': 290.0, 'p90': 610.0, 'p95': 780.0, 'p99': 1420.0},
    )

    base_exec = TestExecutionInfo(
        id='exec_base_orders',
        project_id=project_id,
        test_plan_id=plan_id,
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(jmx_path),
        summary=base_summary,
        context_snapshot={'git': {'git_sha': base_sha}},
    )
    pr_exec = TestExecutionInfo(
        id='exec_pr_orders',
        project_id=project_id,
        test_plan_id=plan_id,
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(jmx_path),
        summary=pr_summary,
        context_snapshot={
            'test_config': {'concurrent_users': 30, 'test_type': 'concurrency'},
            'git': {'git_sha': pr_sha, 'pr_number': 108, 'branch': 'feat/orders-items'},
        },
    )
    monkeypatch.setitem(store.executions, 'exec_base_orders', base_exec)
    monkeypatch.setitem(store.executions, 'exec_pr_orders', pr_exec)

    reqs = requirement_service.PerformanceRequirements.model_validate({
        'items': [
            {
                'id': 'R1',
                'scope': 'global',
                'metric': 'p95',
                'operator': 'lte',
                'value': 200.0,
                'source': 'Order listing P95 latency must stay <= 200ms',
            },
            {
                'id': 'R2',
                'scope': 'global',
                'metric': 'error_rate',
                'operator': 'lte',
                'value': 1.0,
                'source': 'Error rate must not exceed 1%',
            },
        ]
    })
    monkeypatch.setattr(requirement_service, 'get_requirements', AsyncMock(return_value=reqs))
    monkeypatch.setattr(
        baseline_compare,
        '_active_baseline',
        AsyncMock(return_value={
            'id': 'bl_orders',
            'name': 'main-orders-baseline',
            'execution_id': 'exec_base_orders',
            'metrics_snapshot': baseline_compare.snapshot_of(base_summary),
        }),
    )

    # 1. WatchdogAgent deterministic triage
    watchdog_report = await WatchdogAgent().investigate(
        'exec_pr_orders',
        deterministic_only=True,
        repo_root=str(repo_dir),
        persist_hypotheses=False,
    )
    assert watchdog_report.gate_status == 'fail'
    assert 'app/queries/orders.py' in (watchdog_report.git_context or {}).get('changed_files', [])
    assert watchdog_report.recommended_verification['auto_executed'] is False

    # 2. Build PR comment (with a pending approval ticket containing a fake path/token to verify redaction)
    comment = await pr_reporter.build_pr_comment(
        'exec_pr_orders',
        watchdog_report=watchdog_report.model_dump(),
        pending_tickets=[{
            'ticket_id': 'tkt_verify_108',
            'reason': r'Requires approval for /home/runner/secret.jmx and C:\Users\alice\private\win.jmx token=SUPER_SECRET_TOKEN',
        }],
    )
    assert comment['marker'] == f'<!-- jmeter-ai-agent:pr-report:{plan_id} -->'
    assert comment['gate_status'] == 'fail'
    md = comment['markdown']
    assert comment['marker'] in md
    assert 'FAIL' in md
    assert 'app/queries/orders.py' in md
    assert '【假设】' in md
    assert 'tkt_verify_108' in md
    assert 'POST /api/v1/approvals/tkt_verify_108/decide' in md
    assert '/home/runner/secret.jmx' not in md
    assert 'C:\\Users\\alice' not in md
    assert 'SUPER_SECRET_TOKEN' not in md
    assert comment['fact_check']['valid'] is True
    assert comment['fact_check']['checked_claims'] > 0
    assert comment['fact_check']['mismatches'] == []

    # 3. Verify HTTP endpoint GET /api/v1/executions/{id}/pr-comment
    client = TestClient(app, base_url='http://localhost')
    resp = client.get('/api/v1/executions/exec_pr_orders/pr-comment')
    assert resp.status_code == 200
    body = resp.json()
    assert body['marker'] == f'<!-- jmeter-ai-agent:pr-report:{plan_id} -->'
    assert body['gate_status'] == 'fail'
    assert body['fact_check']['valid'] is True
    assert body['fact_check']['checked_claims'] > 0
    assert body['fact_check']['mismatches'] == []


@pytest.mark.asyncio
async def test_headless_mcp_token_can_read_pr_comment_without_admin_token(tmp_path, monkeypatch):
    from app.core import local_access

    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'headless')
    monkeypatch.setattr(settings, 'MCP_API_TOKENS', ['mcp-readonly-ci-token'])
    monkeypatch.setattr(settings, 'APPROVAL_API_TOKEN', 'admin-only-approval-token')
    monkeypatch.setattr(
        local_access,
        'is_authorized',
        lambda scope: any(
            k.lower() == b'authorization' and v.decode('latin-1') == 'Bearer mcp-readonly-ci-token'
            for k, v in scope.get('headers', [])
        ),
    )
    monkeypatch.setattr(local_access, 'is_approval_authorized', lambda scope: False)
    monkeypatch.setattr(requirement_service, 'get_requirements', AsyncMock(return_value=None))
    monkeypatch.setattr(baseline_compare, '_active_baseline', AsyncMock(return_value=None))

    jmx_path = tmp_path / 'headless_plan.jmx'
    jmx_path.write_text('<jmeterTestPlan/>', encoding='utf-8')
    summary = DetailedTestSummary(
        total_requests=100, avg_response_time=55.0, min_response_time=10.0, max_response_time=180.0,
        error_rate=0.0, throughput=80.0, received_bytes_per_sec=1000.0, sent_bytes_per_sec=400.0,
        p95_response_time=120.0, p99_response_time=160.0,
        percentiles={'p50': 50.0, 'p90': 100.0, 'p95': 120.0, 'p99': 160.0},
    )
    exe = TestExecutionInfo(
        id='exec_headless_pr',
        project_id='proj_headless_pr',
        test_plan_id='plan_headless_pr',
        status=TestExecutionStatus.COMPLETED,
        jmx_path=str(jmx_path),
        summary=summary,
        context_snapshot={'test_config': {'concurrent_users': 10}},
    )
    monkeypatch.setitem(store.executions, 'exec_headless_pr', exe)

    client = TestClient(app, base_url='http://localhost')

    # Unauthenticated request must be rejected with 401
    unauth = client.get('/api/v1/executions/exec_headless_pr/pr-comment')
    assert unauth.status_code == 401

    # Ordinary MCP_API_TOKENS bearer token must be allowed (200) for read-only pr-comment
    ok = client.get(
        '/api/v1/executions/exec_headless_pr/pr-comment',
        headers={'Authorization': 'Bearer mcp-readonly-ci-token'},
    )
    assert ok.status_code == 200
    payload = ok.json()
    assert payload['execution_id'] == 'exec_headless_pr'
    assert payload['marker'] == '<!-- jmeter-ai-agent:pr-report:plan_headless_pr -->'
    assert payload['fact_check']['valid'] is True
    assert payload['fact_check']['checked_claims'] > 0
    assert 'mcp-readonly-ci-token' not in payload['markdown']
    assert 'admin-only-approval-token' not in payload['markdown']
    assert str(tmp_path) not in payload['markdown']

    # Non-allowlisted REST endpoints must still reject ordinary MCP token with 403
    forbidden = client.get(
        '/api/v1/executions/exec_headless_pr/report',
        headers={'Authorization': 'Bearer mcp-readonly-ci-token'},
    )
    assert forbidden.status_code == 403
