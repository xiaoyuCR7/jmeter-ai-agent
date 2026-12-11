"""Regression tests for start.sh process cleanup and exit-code handling."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
START_SH = REPO_ROOT / "start.sh"


@pytest.mark.skipif(sys.platform == "win32", reason="start.sh is POSIX; Windows starts from start.bat")
def test_start_sh_syntax_is_valid():
    res = subprocess.run(["bash", "-n", str(START_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="start.sh is POSIX; Windows starts from start.bat")
def test_start_sh_kill_tree_terminates_grandchild_processes():
    text = START_SH.read_text(encoding="utf-8")
    match = re.search(r"(kill_tree\(\)\s*\{.*?\n\})", text, re.S)
    assert match is not None, "kill_tree helper not found in start.sh"
    kill_tree_fn = match.group(1)

    script = f"""
{kill_tree_fn}
bash -c 'bash -c "sleep 60; true" & wait' &
PARENT_PID=$!
for _ in $(seq 1 30); do
    CHILD_PID="$(pgrep -P "$PARENT_PID" 2>/dev/null | head -n 1)"
    if [ -n "$CHILD_PID" ]; then
        GRAND_PID="$(pgrep -P "$CHILD_PID" 2>/dev/null | head -n 1)"
        if [ -n "$GRAND_PID" ]; then
            break
        fi
    fi
    sleep 0.1
done
echo "GRAND_PID=$GRAND_PID"
kill_tree "$PARENT_PID"
wait "$PARENT_PID" 2>/dev/null || true
"""
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    m = re.search(r"GRAND_PID=(\d+)", res.stdout)
    assert m is not None, f"Failed to spawn grandchild process: {res.stdout}"
    grand_pid = int(m.group(1))

    # Give the OS a brief moment to reap the terminated grandchild
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(grand_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert not alive, f"Grandchild process {grand_pid} survived kill_tree"


def test_start_sh_preserves_access_url_python_failure_and_cleans_up_on_cd_error():
    text = START_SH.read_text(encoding="utf-8")
    # Must not pipe python3 directly into tail -n 1 in the `if ! ...` condition
    assert 'if ! ACCESS_RAW="$(python3 -c' in text
    assert 'ACCESS_URL="$(printf \'%s\\n\' "$ACCESS_RAW" | tail -n 1)"' in text
    # Must clean up BACKEND_PID if cd into frontend fails
    assert 'cd "$SCRIPT_DIR/jmeter-agent-frontend" || { cleanup; exit 1; }' in text
    # ss port check must handle end-of-line as well as whitespace
    assert 'grep -qE ":$port([[:space:]]|$)"' in text
    # Frontend uses kill_tree (to stop Vite grandchildren), while backend receives
    # SIGTERM directly so it can gracefully cancel and clean up managed JMeter groups.
    cleanup_match = re.search(r"cleanup\(\)\s*\{(.*?)\n\}", text, re.S)
    assert cleanup_match is not None, "cleanup helper not found in start.sh"
    cleanup_body = cleanup_match.group(1)
    assert 'kill_tree "$FRONTEND_PID"' in cleanup_body
    assert 'kill "$BACKEND_PID" 2>/dev/null || true' in cleanup_body
    assert 'kill_tree "$BACKEND_PID"' not in cleanup_body
