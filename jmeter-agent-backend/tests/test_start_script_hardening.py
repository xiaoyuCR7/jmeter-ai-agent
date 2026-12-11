"""Regression tests for start.sh process cleanup and exit-code handling."""

import os
import re
import signal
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


def _shell_cleanup_helpers(text: str) -> str:
    start = text.index("process_identity()")
    end = text.index("\ncleanup()")
    assert start < end, "process_identity() must be defined before cleanup()"
    helpers = text[start:end]
    assert "kill_tree()" in helpers
    assert "parent_of()" in helpers
    return helpers


@pytest.mark.skipif(sys.platform == "win32", reason="start.sh is POSIX; Windows starts from start.bat")
def test_start_sh_kill_tree_terminates_grandchild_processes():
    helpers = _shell_cleanup_helpers(START_SH.read_text(encoding="utf-8"))

    script = """
___HELPERS___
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
echo "PARENT_PID=$PARENT_PID"
echo "GRAND_PID=$GRAND_PID"
IDENTITY="$(process_identity "$PARENT_PID")"
if [ -n "$IDENTITY" ]; then
    echo IDENTITY_SET=yes
else
    echo IDENTITY_SET=no
fi
kill_tree "$PARENT_PID" "not-the-spawned-process"
if kill -0 "$PARENT_PID" 2>/dev/null && kill -0 "$GRAND_PID" 2>/dev/null; then
    echo AFTER_STALE=alive
else
    echo AFTER_STALE=dead
fi
kill_tree "$PARENT_PID" "$IDENTITY"
wait "$PARENT_PID" 2>/dev/null || true
""".replace("___HELPERS___", helpers)
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=15)
    parent_pid = None
    grand_pid = None
    try:
        assert res.returncode == 0, res.stderr
        assert "IDENTITY_SET=yes" in res.stdout, res.stdout
        assert "AFTER_STALE=alive" in res.stdout, res.stdout
        parent_match = re.search(r"PARENT_PID=(\d+)", res.stdout)
        grand_match = re.search(r"GRAND_PID=(\d+)", res.stdout)
        assert parent_match is not None, f"Failed to spawn parent process: {res.stdout}"
        assert grand_match is not None, f"Failed to spawn grandchild process: {res.stdout}"
        parent_pid = int(parent_match.group(1))
        grand_pid = int(grand_match.group(1))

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
    finally:
        for pid in (grand_pid, parent_pid):
            if pid is None:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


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
    assert 'kill_tree "$FRONTEND_PID" "$FRONTEND_IDENTITY"' in cleanup_body
    assert 'kill "$FRONTEND_PID" 2>/dev/null || true' in cleanup_body
    assert 'kill "$BACKEND_PID" 2>/dev/null || true' in cleanup_body
    assert 'kill_tree "$BACKEND_PID"' not in cleanup_body
    assert '"$BACKEND_IDENTITY"' in cleanup_body
    trap_at = text.index("trap '")
    preamble = text[:trap_at]
    for assignment in ("FRONTEND_PID=", "FRONTEND_IDENTITY=", "BACKEND_PID=", "BACKEND_IDENTITY="):
        assert re.search(rf"(?m)^{re.escape(assignment)}$", preamble), assignment
    assert 'BACKEND_PID=$!\nBACKEND_IDENTITY="$(capture_process_identity "$BACKEND_PID")"' in text
    assert 'FRONTEND_PID=$!\nFRONTEND_IDENTITY="$(capture_process_identity "$FRONTEND_PID")"' in text
    assert text.index('cd "$SCRIPT_DIR/jmeter-agent-frontend" || { cleanup; exit 1; }') < text.index("FRONTEND_PID=$!")
