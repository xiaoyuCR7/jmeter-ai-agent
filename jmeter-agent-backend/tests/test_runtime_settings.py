"""Settings that claim to change how JMeter runs must reach the run: heap, timeout, RMI and logging."""
import logging
import os
from pathlib import Path

import pytest

import app.services.jmeter.executor as executor_mod
from app.core import logging_setup
from app.core.config import Settings, settings
from app.services.jmeter.executor import JMeterExecutor, jvm_environment, run_timeout

PLAN = '''<jmeterTestPlan><hashTree><TestPlan/><hashTree>
<ThreadGroup enabled="true"><stringProp name="ThreadGroup.num_threads">5</stringProp>
<boolProp name="ThreadGroup.scheduler">{scheduler}</boolProp>
<stringProp name="ThreadGroup.duration">{duration}</stringProp>
<stringProp name="ThreadGroup.delay">0</stringProp></ThreadGroup><hashTree/>
</hashTree></hashTree></jmeterTestPlan>'''


def _plan(tmp_path, duration, scheduler='true'):
    path = tmp_path / 'plan.jmx'
    path.write_text(PLAN.format(duration=duration, scheduler=scheduler), encoding='utf-8')
    return str(path)


def test_heap_settings_reach_the_jvm(monkeypatch):
    for name in ('HEAP', 'GC_ALGO', 'JVM_ARGS'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, 'JMETER_HEAP_MIN', '512m')
    monkeypatch.setattr(settings, 'JMETER_HEAP_MAX', '4g')
    monkeypatch.setattr(settings, 'JMETER_EXTRA_OPTS', '-Dfoo=bar')
    env = jvm_environment()
    assert env['HEAP'].startswith('-Xms512m -Xmx4g')
    assert env['GC_ALGO'] == settings.JMETER_GC_OPTS
    assert env['JVM_ARGS'] == '-Dfoo=bar'
    # What bin/jmeter reads on POSIX.
    monkeypatch.setattr(settings, 'JMETER_EXECUTION_MODE', 'local')
    assert JMeterExecutor._process_environment()['HEAP'] == env['HEAP']


def test_environment_variables_win_over_heap_settings(monkeypatch):
    monkeypatch.setenv('HEAP', '-Xms1g -Xmx1g')
    monkeypatch.setenv('JVM_ARGS', '-Dmine=1')
    monkeypatch.setattr(settings, 'JMETER_EXTRA_OPTS', '-Dfoo=bar')
    env = jvm_environment()
    assert env['HEAP'] == '-Xms1g -Xmx1g'
    assert env['JVM_ARGS'] == '-Dfoo=bar -Dmine=1'  # Later arguments win in the JVM.


def test_container_runs_do_not_get_host_heap_settings(monkeypatch):
    monkeypatch.delenv('HEAP', raising=False)
    monkeypatch.setattr(settings, 'JMETER_EXECUTION_MODE', 'container')
    assert 'HEAP' not in JMeterExecutor._process_environment()


@pytest.mark.parametrize('value', ['2', '2gb', '-Xmx2g', '0m', '2g -XX:+Foo'])
def test_malformed_heap_sizes_are_refused(value):
    with pytest.raises(ValueError):
        Settings(JMETER_HEAP_MAX=value)


def test_a_plan_longer_than_the_timeout_gets_its_duration(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'JMETER_TIMEOUT', 3600)
    assert run_timeout(_plan(tmp_path, 7200)) == 7200 + 720
    assert run_timeout(_plan(tmp_path, 3500)) == 3850  # Duration plus a tenth of it.
    assert run_timeout(_plan(tmp_path, 3400)) == 3740
    assert run_timeout(_plan(tmp_path, 2000)) == 3600  # Short of the timeout even with its five minutes.
    assert run_timeout(_plan(tmp_path, 60)) == 3600


def test_a_plan_without_a_fixed_duration_keeps_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'JMETER_TIMEOUT', 900)
    assert run_timeout(_plan(tmp_path, 7200, scheduler='false')) == 900
    assert run_timeout(str(tmp_path / 'missing.jmx')) == 900


@pytest.mark.asyncio
@pytest.mark.parametrize('ssl, expected', [(False, True), (True, False)])
async def test_distributed_runs_disable_rmi_ssl_unless_enabled(tmp_path, monkeypatch, ssl, expected):
    executor = object.__new__(JMeterExecutor)
    executor.system, executor.jmeter_path = 'Linux', 'jmeter'
    monkeypatch.setattr(settings, 'JMETER_REMOTE_SSL_ENABLED', ssl)
    monkeypatch.setattr(executor_mod.settings.__class__, 'REPORTS_DIR', property(lambda self: str(tmp_path)))
    seen = {}

    async def launch(cmd, execution_id, flag_file):
        seen['cmd'] = cmd
        raise RuntimeError('stop before starting a process')
    executor._launch = launch
    await executor.execute(_plan(tmp_path, 60), 'rmi-check', remote_engines=['engine:1099'])
    assert ('-Jserver.rmi.ssl.disable=true' in seen['cmd']) is expected


def test_logging_writes_info_lines_to_the_file(tmp_path, monkeypatch):
    path = tmp_path / 'logs' / 'backend.log'
    monkeypatch.setattr(settings, 'LOG_FILE', str(path))
    monkeypatch.setattr(settings, 'LOG_LEVEL', 'INFO')
    try:
        logging_setup.configure_logging()
        logging_setup.configure_logging()  # A second call must not double the handlers.
        logger = logging.getLogger('app')
        assert sum(1 for handler in logger.handlers if getattr(handler, logging_setup._MARK, False)) == 2
        logging.getLogger('app.services.example').info('heap %s', '2g')
        for handler in logger.handlers:
            handler.flush()
        assert 'INFO app.services.example: heap 2g' in path.read_text(encoding='utf-8')
    finally:
        monkeypatch.setattr(settings, 'LOG_FILE', 'off')
        logging_setup.configure_logging()
        assert logging_setup.log_file() == ''


def test_a_key_can_live_in_the_environment_instead_of_the_file(tmp_path, monkeypatch):
    import json
    from app.core import config
    monkeypatch.setattr(settings, 'AI_MODELS_CONFIG_FILE', str(tmp_path / 'ai_models_config.json'))
    monkeypatch.setenv('MY_MODEL_KEY', 'from-the-environment')
    config.save_user_model_configs([{'name': 'a', 'api_key': 'env:MY_MODEL_KEY'}, {'name': 'b', 'api_key': 'typed-in'}])
    saved = json.loads((tmp_path / 'ai_models_config.json').read_text(encoding='utf-8'))
    assert 'from-the-environment' not in json.dumps(saved)
    assert config.resolve_api_key(saved[0]['api_key']) == 'from-the-environment'
    assert config.resolve_api_key(saved[1]['api_key']) == 'typed-in'
    assert config.resolve_api_key('env:NOT_SET_ANYWHERE') == '' and config.resolve_api_key(None) == ''
    # The reference names no secret and is shown; a stored key never is.
    assert config.sanitize_model_config(saved[0])['api_key'] == 'env:MY_MODEL_KEY'
    assert config.sanitize_model_config(saved[1])['api_key'] == '***'
    assert [name for name in os.listdir(tmp_path)] == ['ai_models_config.json']  # No temporary file left behind.


def test_a_relative_database_path_is_taken_from_the_backend_folder(tmp_path, monkeypatch):
    import os
    from app.core.config import Settings
    monkeypatch.chdir(tmp_path)  # Started from somewhere else: the database must not follow.
    backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    url = Settings(DATABASE_URL='sqlite+aiosqlite:///./jmeter_agent.db').DATABASE_URL
    assert url == 'sqlite+aiosqlite:///' + os.path.join(backend, 'jmeter_agent.db').replace(os.sep, '/')
    absolute = 'sqlite+aiosqlite:///' + str(tmp_path / 'x.db').replace(os.sep, '/')
    assert Settings(DATABASE_URL=absolute).DATABASE_URL == absolute
    assert Settings(DATABASE_URL='sqlite+aiosqlite:///:memory:').DATABASE_URL == 'sqlite+aiosqlite:///:memory:'
    assert Settings(DATABASE_URL='postgresql+asyncpg://h/db').DATABASE_URL == 'postgresql+asyncpg://h/db'


def test_headless_image_makes_logs_and_model_config_writable():
    """The official image must not depend on AI_MODELS_CONFIG_FILE being overridden at run time."""
    dockerfile = (Path(__file__).resolve().parents[2] / 'Dockerfile').read_text(encoding='utf-8')
    assert 'AI_MODELS_CONFIG_FILE="/app/data/ai_models_config.json"' in dockerfile
    assert '/app/logs' in dockerfile
    assert 'chown -R jmeter:jmeter' in dockerfile
    assert 'USER jmeter' in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]' in dockerfile
    script = (Path(__file__).resolve().parents[2] / 'deploy' / 'docker-entrypoint.sh').read_text(encoding='utf-8')
    assert 'uid 10001' in script and 'chown -R 10001:10001' in script
    assert 'does not switch to root' in script


def test_environment_model_preset_is_used_only_when_the_file_is_empty(tmp_path, monkeypatch):
    from app.core import config
    secret = 'preset-secret-value'
    monkeypatch.setattr(settings, 'AI_MODELS_CONFIG_FILE', str(tmp_path / 'ai_models_config.json'))
    monkeypatch.setattr(settings, 'AI_MODEL_ID', 'qwen')
    monkeypatch.setattr(settings, 'AI_MODEL_NAME', 'Qwen')
    monkeypatch.setattr(settings, 'AI_MODEL', 'qwen-plus')
    monkeypatch.setattr(settings, 'AI_MODEL_API_BASE', 'https://models.example/v1')
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY', secret)
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY_ENV', '')
    monkeypatch.setattr(settings, 'AI_MODEL_ADAPTER', 'openai_compatible')
    monkeypatch.setenv('AI_MODEL_API_KEY', secret)

    preset = config.get_all_model_configs()
    assert preset[0]['id'] == 'qwen'
    assert preset[0]['api_key'] == 'env:AI_MODEL_API_KEY'
    assert secret not in str(preset)
    assert config.resolve_api_key(preset[0]['api_key']) == secret
    assert not (tmp_path / 'ai_models_config.json').exists()

    # A key loaded into settings but not yet exported still resolves, and still is not stored.
    monkeypatch.delenv('AI_MODEL_API_KEY')
    assert config.resolve_api_key('env:AI_MODEL_API_KEY') == ''
    restored = config.get_all_model_configs()
    assert restored[0]['api_key'] == 'env:AI_MODEL_API_KEY'
    assert secret not in str(restored)
    assert config.resolve_api_key(restored[0]['api_key']) == secret

    # A malformed/unreadable config file must not silently fall back to the environment preset.
    (tmp_path / 'ai_models_config.json').write_text('{not-json', encoding='utf-8')
    assert config.get_all_model_configs() == []

    config.save_user_model_configs([{'id': 'file-model', 'name': 'File', 'model': 'other', 'api_key': 'env:OTHER', 'enabled': True}])
    assert config.get_all_model_configs()[0]['id'] == 'file-model'


def test_incomplete_model_preset_names_variables_and_not_the_key(monkeypatch, caplog):
    from app.core.config import model_preset_problem, validate_deployment_security
    monkeypatch.setattr(settings, 'DEPLOY_MODE', 'local')
    monkeypatch.setattr(settings, 'HOST', '127.0.0.1')
    monkeypatch.setattr(settings, 'AI_MODEL_ID', 'qwen')
    monkeypatch.setattr(settings, 'AI_MODEL', '')
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY', 'do-not-log-this-key')
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY_ENV', '')
    monkeypatch.setenv('AI_MODEL_API_KEY', 'do-not-log-this-key')
    problem = model_preset_problem()
    assert 'AI_MODEL' in problem
    assert 'do-not-log-this-key' not in problem
    with caplog.at_level('WARNING'):
        validate_deployment_security()
    assert any('AI model preset is incomplete' in rec.message for rec in caplog.records)
    assert all('do-not-log-this-key' not in rec.message for rec in caplog.records)


def test_sqlite_directory_must_be_writable_before_startup(tmp_path, monkeypatch):
    from app.core.config import ensure_sqlite_directory_writable
    memory = 'sqlite+aiosqlite:///:memory:'
    monkeypatch.setattr(settings, 'DATABASE_URL', memory)
    ensure_sqlite_directory_writable()

    database = tmp_path / 'data' / 'jmeter_agent.db'
    monkeypatch.setattr(settings, 'DATABASE_URL', 'sqlite+aiosqlite:///' + database.as_posix())
    ensure_sqlite_directory_writable()
    assert database.parent.is_dir()

    monkeypatch.setattr(os, 'access', lambda path, mode: False)
    with pytest.raises(RuntimeError, match='uid 10001') as raised:
        ensure_sqlite_directory_writable()
    message = str(raised.value)
    assert 'chown -R 10001:10001' in message
    assert 'does not switch to root' in message
    assert 'unable to open database file' not in message

    # Windows-safe fallback when neither os.geteuid nor os.getuid exists.
    monkeypatch.delattr(os, 'geteuid', raising=False)
    monkeypatch.delattr(os, 'getuid', raising=False)
    with pytest.raises(RuntimeError, match='the current user') as win_raised:
        ensure_sqlite_directory_writable()
    assert 'uid 10001' in str(win_raised.value)
    assert 'chown -R 10001:10001' in str(win_raised.value)


@pytest.mark.asyncio
async def test_adding_first_stored_model_evicts_cached_preset_adapter(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.api.model_routes import add_model_config
    from app.models.schemas import AIModelConfig
    from app.services.ai.adapters.factory import AIAdapterFactory

    monkeypatch.setattr(settings, 'AI_MODELS_CONFIG_FILE', str(tmp_path / 'ai_models_config.json'))
    monkeypatch.setattr(settings, 'AI_MODEL_ID', 'preset-model')
    monkeypatch.setattr(settings, 'AI_MODEL', 'qwen-plus')
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY', 'preset-key')
    monkeypatch.setattr(settings, 'AI_MODEL_API_KEY_ENV', '')
    monkeypatch.setattr(settings, 'AI_MODEL_ADAPTER', 'openai_compatible')
    monkeypatch.setenv('AI_MODEL_API_KEY', 'preset-key')

    fake_preset = AsyncMock()
    fake_preset._closed = True
    monkeypatch.setitem(AIAdapterFactory._adapters, 'preset-model', fake_preset)
    try:
        await add_model_config(AIModelConfig(
            id='stored-model',
            name='Stored',
            model='gpt-4o-mini',
            api_key='env:STORED_KEY',
            context_window=128000,
        ))
        assert 'preset-model' not in AIAdapterFactory._adapters
        fake_preset.retire.assert_awaited_once()
    finally:
        await AIAdapterFactory.invalidate()


def test_a_jmeter_left_running_is_stopped_only_if_it_is_the_recorded_process(tmp_path):
    import subprocess
    import sys
    import psutil
    from app.services.jmeter import executor
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    try:
        executor._record_process(str(tmp_path), child.pid)
        recorded = (tmp_path / executor.PID_FILE).read_text()
        # The same process ID, started at another time: some unrelated program, which must be left alone.
        (tmp_path / executor.PID_FILE).write_text(recorded.replace('"started": ', '"started": 1'))
        assert executor.stop_recorded_process(str(tmp_path)) is False
        assert psutil.pid_exists(child.pid) and child.poll() is None
        assert not (tmp_path / executor.PID_FILE).exists()

        executor._record_process(str(tmp_path), child.pid)
        assert executor.stop_recorded_process(str(tmp_path)) is True
        assert child.wait(timeout=10) is not None
        assert executor.stop_recorded_process(str(tmp_path)) is False  # Nothing recorded any more.
    finally:
        if child.poll() is None:
            child.kill()
