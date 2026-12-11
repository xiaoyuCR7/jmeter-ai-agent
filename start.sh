#!/bin/bash

echo "=========================================="
echo "  JMeter Agent - AI-Powered Performance Testing"
echo "=========================================="
echo ""

# Get script directory
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Allow overriding the backend port via the PORT environment variable
export PORT="${PORT:-8000}"
FRONTEND_PORT=3000

port_in_use() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        # Listening TCP only. A UDP socket, or a connection whose remote port is this number, is not a bind conflict.
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && return 0
    elif command -v ss >/dev/null 2>&1; then
        ss -tlnp 2>/dev/null | grep -qE ":$port([[:space:]]|$)" && return 0
    fi
    return 1
}

echo "Checking backend port $PORT availability..."
if port_in_use "$PORT"; then
    echo "ERROR: Port $PORT is already in use."
    echo ""
    echo "Possible solutions:"
    echo "  1. Stop the existing service on port $PORT."
    echo "  2. Use a different port by running:"
    echo "       PORT=8001 ./start.sh"
    echo ""
    exit 1
fi

echo "Checking frontend port $FRONTEND_PORT availability..."
if port_in_use "$FRONTEND_PORT"; then
    echo "ERROR: Frontend port $FRONTEND_PORT is already in use."
    echo ""
    echo "Stop the existing service on port $FRONTEND_PORT before running ./start.sh."
    echo ""
    exit 1
fi

kill_tree() {
    local pid="$1"
    local children child
    [ -n "$pid" ] || return 0
    children="$(pgrep -P "$pid" 2>/dev/null || true)"
    for child in $children; do
        kill_tree "$child"
    done
    kill "$pid" 2>/dev/null || true
}

cleanup() {
    if [ -n "$FRONTEND_PID" ]; then
        kill_tree "$FRONTEND_PID"
    fi
    if [ -n "$BACKEND_PID" ]; then
        # Signal backend directly so it can record CANCELLED and clean up its own JMeter process groups.
        kill "$BACKEND_PID" 2>/dev/null || true
    fi
}
trap 'echo ""; echo "Stopping services."; cleanup; exit 130' INT TERM

echo "[1/2] Starting backend service on port $PORT..."
cd "$SCRIPT_DIR/jmeter-agent-backend" || exit 1
if ! ACCESS_RAW="$(python3 -c "from app.core.local_access import access_url; print(access_url('http://127.0.0.1:${FRONTEND_PORT}'))")"; then
    echo "ERROR: Could not read the access link. Install the backend Python dependencies first:"
    echo "  pip install -r jmeter-agent-backend/requirements.txt"
    exit 1
fi
ACCESS_URL="$(printf '%s\n' "$ACCESS_RAW" | tail -n 1)"
if [ -z "$ACCESS_URL" ]; then
    echo "ERROR: Could not read the access link. Install the backend Python dependencies first:"
    echo "  pip install -r jmeter-agent-backend/requirements.txt"
    exit 1
fi
python3 -m app.main &
BACKEND_PID=$!

echo "[2/2] Starting frontend dev server on 127.0.0.1:$FRONTEND_PORT..."
cd "$SCRIPT_DIR/jmeter-agent-frontend" || { cleanup; exit 1; }
if [ ! -d node_modules ]; then
    echo "ERROR: Frontend dependencies are not installed. From the repository root, run:"
    echo "  npm install --prefix jmeter-agent-frontend"
    cleanup
    exit 1
fi
npm run dev -- --host 127.0.0.1 --port "$FRONTEND_PORT" --strictPort &
FRONTEND_PID=$!

listening() {
    python3 - "$1" "$2" "$3" <<'PY'
import signal, sys, time, urllib.request
url, needle, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
if timeout <= 0:
    sys.exit(1)
probe_deadline = time.monotonic() + timeout
def _on_timeout(_signum, _frame):
    raise TimeoutError()
signal.signal(signal.SIGALRM, _on_timeout)
signal.setitimer(signal.ITIMER_REAL, timeout)
try:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        chunks = []
        while True:
            if time.monotonic() >= probe_deadline:
                sys.exit(1)
            chunk = response.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
        if time.monotonic() >= probe_deadline:
            sys.exit(1)
        body = b"".join(chunks).decode("utf-8", "replace")
except Exception:
    sys.exit(1)
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
sys.exit(0 if needle in body else 1)
PY
}

echo ""
echo "Waiting for the backend and the frontend to listen..."
deadline=$((SECONDS + 120))
ready=0
while [ "$SECONDS" -lt "$deadline" ]; do
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "ERROR: The backend exited before it was listening. See the messages above."
        cleanup
        exit 1
    fi
    if ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
        echo "ERROR: The frontend exited before it was listening. See the messages above."
        cleanup
        exit 1
    fi
    remaining=$((deadline - SECONDS))
    [ "$remaining" -le 0 ] && break
    probe_timeout=$((remaining < 2 ? remaining : 2))
    backend_ok=0
    frontend_ok=0
    if listening "http://127.0.0.1:${PORT}/health" "healthy" "$probe_timeout"; then
        backend_ok=1
    fi
    remaining=$((deadline - SECONDS))
    if [ "$backend_ok" -eq 1 ] && [ "$remaining" -gt 0 ]; then
        probe_timeout=$((remaining < 2 ? remaining : 2))
        if listening "http://127.0.0.1:${FRONTEND_PORT}/" "JMeter Agent" "$probe_timeout"; then
            frontend_ok=1
        fi
    fi
    if [ "$backend_ok" -eq 1 ] && [ "$frontend_ok" -eq 1 ] && [ "$SECONDS" -le "$deadline" ]; then
        # The backend can exit after its health response while the frontend probe is still running.
        if ! kill -0 "$BACKEND_PID" 2>/dev/null || ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
            echo "ERROR: A service exited while startup was being checked. See the messages above."
            cleanup
            exit 1
        fi
        ready=1
        break
    fi
    remaining=$((deadline - SECONDS))
    [ "$remaining" -le 0 ] && break
    sleep 1
done

if [ "$ready" -ne 1 ]; then
    echo "ERROR: The services did not start listening within 2 minutes."
    cleanup
    exit 1
fi

echo ""
echo "=========================================="
echo "Services started successfully!"
echo "Open:     $ACCESS_URL"
echo "Backend:  http://localhost:$PORT"
echo "API Docs: http://localhost:$PORT/api/docs"
echo "=========================================="
echo ""
echo "Note: Press Ctrl+C to stop all services."
echo ""

if command -v xdg-open >/dev/null 2>&1; then OPENER=xdg-open
elif command -v open >/dev/null 2>&1; then OPENER=open
fi
if [ -n "$OPENER" ]; then ("$OPENER" "$ACCESS_URL" >/dev/null 2>&1) & fi

# Stay in the foreground. If either process exits, say so instead of looking idle.
while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
done
echo "ERROR: A service exited. See the messages above."
cleanup
exit 1
