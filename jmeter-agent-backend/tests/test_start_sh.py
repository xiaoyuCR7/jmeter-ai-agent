"""start.sh preflight and readiness guards used by the local desktop demo."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
START = ROOT / 'start.sh'


def test_start_sh_is_executable_in_git():
    """README tells Linux and macOS to run ./start.sh. A 644 blob fails that with Permission denied."""
    completed = subprocess.run(
        ['git', 'ls-files', '-s', 'start.sh'], cwd=ROOT, capture_output=True, text=True, check=True)
    assert completed.stdout.startswith('100755 '), completed.stdout


@pytest.mark.skipif(sys.platform == 'win32', reason='start.sh is POSIX; Windows starts from start.bat')
def test_port_preflight_asks_lsof_for_listening_tcp_only(tmp_path):
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    log = tmp_path / 'lsof-args'
    lsof = fake_bin / 'lsof'
    lsof.write_text(
        '#!/bin/sh\n'
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'exit 0\n',
        encoding='utf-8')
    lsof.chmod(0o755)
    script = START.read_text(encoding='utf-8')
    start = script.index('port_in_use()')
    end = script.index('echo "Checking backend port')
    probe = script[start:end] + 'port_in_use 3000\n'
    env = os.environ.copy()
    env['PATH'] = str(fake_bin) + os.pathsep + env.get('PATH', '')
    completed = subprocess.run(['bash', '-c', probe], env=env, capture_output=True, text=True)
    assert completed.returncode == 0
    recorded = log.read_text(encoding='utf-8')
    assert '-iTCP:3000' in recorded
    assert '-sTCP:LISTEN' in recorded
    assert '-i :3000' not in recorded and '-i:3000' not in recorded


def test_vite_dev_proxy_targets_the_ipv4_loopback_the_backend_binds():
    text = (ROOT / 'jmeter-agent-frontend' / 'vite.config.ts').read_text(encoding='utf-8')
    # Default to 127.0.0.1 rather than localhost (which can resolve to ::1 with no IPv4 retry),
    # while still honoring HOST/PORT from process.env or jmeter-agent-backend/.env (including ::1)
    # and preserving the browser's Host header for TrustedHostMiddleware.
    assert "backendEnv.HOST?.trim() || '127.0.0.1'" in text
    assert "loadEnv(mode, resolve(configDir, '../jmeter-agent-backend'), '')" in text
    assert 'targetHost.includes(\':\') ? `[${targetHost}]` : targetHost' in text
    assert 'changeOrigin: false' in text
    assert 'changeOrigin: true' not in text
    assert 'http://localhost:' not in text


def test_readiness_rechecks_both_processes_before_the_success_banner():
    text = START.read_text(encoding='utf-8')
    gate = text.index('A service exited while startup was being checked')
    ready = text.index('ready=1', gate)
    banner = text.index('Services started successfully!')
    assert gate < ready < banner
    assert 'kill -0 "$BACKEND_PID"' in text[gate - 400:ready]
    assert 'kill -0 "$FRONTEND_PID"' in text[gate - 400:ready]
