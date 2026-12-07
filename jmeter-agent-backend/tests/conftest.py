"""Point every place the app writes data at a throwaway directory for the whole test run.

Without this, a test that reached the database or a data folder wrote into the user's real
jmeter_agent.db, test_plans/, reports/ or model keys. This module is imported by pytest
before any test module, so the settings below are in place before the app is imported.
"""
import os
import shutil
import tempfile
from pathlib import Path

_DATA = Path(tempfile.mkdtemp(prefix='jmeter-agent-tests-'))

os.environ.update({
    'DATABASE_URL': f'sqlite+aiosqlite:///{(_DATA / "jmeter_agent.db").as_posix()}',
    # Memory tables share the database above; BASE_DIR roots test_data and the old memory files.
    'BASE_DIR': str(_DATA),
    'TEST_PLANS_DIR_DEFAULT': str(_DATA / 'test_plans'),
    'REPORTS_DIR_DEFAULT': str(_DATA / 'reports'),
    'AI_MODELS_CONFIG_FILE': str(_DATA / 'ai_models_config.json'),
    'LOG_FILE': 'off',  # An open log file would keep the folder above from being removed on Windows.
})

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from app.core import config, local_access  # noqa: E402  (must follow the environment above)
from app.services.jmeter import jmx_lint  # noqa: E402


@pytest.fixture(autouse=True)
def _no_jmeter_start(monkeypatch):
    """A load check starts JMeter; test_generated_plans_jmeter.py is where that happens on purpose."""
    monkeypatch.setattr(jmx_lint, 'load_check', lambda content: {'checked': False, 'ok': None, 'error': None})

@pytest.fixture(autouse=True)
def _instant_machine_reading(monkeypatch):
    """Every run reads the load generator's CPU, which takes a moment; tests get a fixed quiet reading."""
    from app.services.jmeter import load_generator
    monkeypatch.setattr(load_generator, 'read', lambda: {
        'cpu_percent': 5.0, 'memory_percent': 40.0, 'memory_used_gb': 3.2, 'memory_total_gb': 8.0, 'timestamp': 0.0})


# A user's paths_config.json would otherwise override the plan and report folders.
config.PATHS_CONFIG_FILE = str(_DATA / 'paths_config.json')


@pytest.fixture(autouse=True)
def _trusted_caller(request, monkeypatch):
    """Tests call the app directly; auth guard suites test the real access checks."""
    if request.module.__name__ not in (
        'test_local_access',
        'test_headless_guard',
        'test_console_api_and_compose',
        'test_stage4_e2e',
        'test_p0_security_and_guards',
    ):
        monkeypatch.setattr(local_access, 'is_authorized', lambda scope: True)
        monkeypatch.setattr(local_access, 'is_loopback_client', lambda scope: True)


@pytest_asyncio.fixture(autouse=True)
async def _close_ledgers():
    """Close on the test's own loop: an open connection's thread keeps pytest from exiting."""
    yield
    from app.services.ai.memory import fact_ledger, hypothesis_ledger
    from app.services.execution_lifecycle import execution_lifecycle
    if not execution_lifecycle._tasks and not execution_lifecycle._executors:
        execution_lifecycle._prepared.clear()
    await fact_ledger.close()
    await hypothesis_ledger.close()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_DATA, ignore_errors=True)
