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

# Kernel start time of a live PID. A recycled PID has a different start time,
# so cleanup can refuse to signal a process this invocation did not start.
process_identity() {
    local pid="$1"
    case "$pid" in
        ''|*[!0-9]*) return 0 ;;
    esac
    if [ -r "/proc/$pid/stat" ]; then
        # comm is wrapped in parentheses and may contain spaces or ')'.
        # starttime is the 20th field after the closing parenthesis (field 22).
        awk -F')' 'NF>1 { n=split($NF, f, " "); if (n >= 20 && f[20] ~ /^[0-9]+$/) print f[20] }' "/proc/$pid/stat" 2>/dev/null || true
        return 0
    fi
    ps -o lstart= -p "$pid" 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

parent_of() {
    local pid="$1"
    case "$pid" in
        ''|*[!0-9]*) return 0 ;;
    esac
    if [ -r "/proc/$pid/stat" ]; then
        awk -F')' 'NF>1 { n=split($NF, f, " "); if (n >= 2 && f[2] ~ /^[0-9]+$/) print f[2] }' "/proc/$pid/stat" 2>/dev/null || true
        return 0
    fi
    ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]'
}

capture_process_identity() {
    local pid="$1" identity="" attempt
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        identity="$(process_identity "$pid")"
        if [ -n "$identity" ]; then
            printf '%s' "$identity"
            return 0
        fi
        kill -0 "$pid" 2>/dev/null || return 0
        sleep 0.02
    done
}

# expected is the identity captured when this pid was spawned. Children are
# signaled only while they still belong to that same process.
kill_tree() {
    local pid="$1"
    local expected="$2"
    local children child child_identity current
    case "$pid" in
        ''|*[!0-9]*|0|1) return 0 ;;
    esac
    [ -n "$expected" ] || return 0
    current="$(process_identity "$pid")"
    [ -n "$current" ] && [ "$current" = "$expected" ] || return 0
    children="$(pgrep -P "$pid" 2>/dev/null || true)"
    for child in $children; do
        case "$child" in
            ''|*[!0-9]*|0|1) continue ;;
        esac
        [ "$(parent_of "$child")" = "$pid" ] || continue
        child_identity="$(process_identity "$child")"
        [ -n "$child_identity" ] || continue
        [ "$(parent_of "$child")" = "$pid" ] || continue
        kill_tree "$child" "$child_identity"
    done
    current="$(process_identity "$pid")"
    [ -n "$current" ] && [ "$current" = "$expected" ] || return 0
    kill "$pid" 2>/dev/null || true
}

cleanup() {
    if [ -n "$FRONTEND_PID" ]; then
        if [ -n "$FRONTEND_IDENTITY" ]; then
            kill_tree "$FRONTEND_PID" "$FRONTEND_IDENTITY"
        else
            # Spawn records the pid before its identity. Inherited pids were cleared
            # before the trap, so an empty identity still belongs to this invocation.
            kill "$FRONTEND_PID" 2>/dev/null || true
        fi
    fi
    if [ -n "$BACKEND_PID" ]; then
        # Signal backend directly so it can record CANCELLED and clean up its own JMeter process groups.
        if [ -z "$BACKEND_IDENTITY" ] || [ "$(process_identity "$BACKEND_PID")" = "$BACKEND_IDENTITY" ]; then
            kill "$BACKEND_PID" 2>/dev/null || true
        fi
    fi
}
# Drop PIDs inherited from the environment before any failure path or signal can run cleanup.
FRONTEND_PID=
FRONTEND_IDENTITY=
BACKEND_PID=
BACKEND_IDENTITY=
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
BACKEND_IDENTITY="$(capture_process_identity "$BACKEND_PID")"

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
FRONTEND_IDENTITY="$(capture_process_identity "$FRONTEND_PID")"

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
