#!/bin/bash

echo "=========================================="
echo "  JMeter Agent - AI-Powered Performance Testing"
echo "=========================================="
echo ""

# Get script directory
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Allow overriding the backend port via the PORT environment variable
export PORT="${PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-3000}"

echo "Checking backend port $PORT availability..."
port_in_use=0
if command -v lsof >/dev/null 2>&1; then
    if lsof -i ":$PORT" >/dev/null 2>&1; then
        port_in_use=1
    fi
elif command -v ss >/dev/null 2>&1; then
    if ss -tlnp 2>/dev/null | grep -q ":$PORT "; then
        port_in_use=1
    fi
fi

if [ "$port_in_use" -eq 1 ]; then
    echo "ERROR: Port $PORT is already in use."
    echo ""
    echo "Possible solutions:"
    echo "  1. Stop the existing service on port $PORT."
    echo "  2. Use a different port by running:"
    echo "       PORT=8001 ./start.sh"
    echo ""
    exit 1
fi

cleanup() {
    kill "$BACKEND_PID" "$FRONTEND_PID" 2>/dev/null || true
}
trap 'echo ""; echo "Stopping services."; cleanup; exit 130' INT TERM

echo "[1/2] Starting backend service on port $PORT..."
cd "$SCRIPT_DIR/jmeter-agent-backend" || exit 1
if ! ACCESS_URL="$(python3 -m app.core.local_access | tail -n 1)"; then
    echo "ERROR: Could not read the access link. Install the backend Python dependencies first:"
    echo "  pip install -r jmeter-agent-backend/requirements.txt"
    exit 1
fi
if [ -z "$ACCESS_URL" ]; then
    echo "ERROR: Could not read the access link. Install the backend Python dependencies first:"
    echo "  pip install -r jmeter-agent-backend/requirements.txt"
    exit 1
fi
python3 -m app.main &
BACKEND_PID=$!

echo "[2/2] Starting frontend dev server..."
cd "$SCRIPT_DIR/jmeter-agent-frontend" || exit 1
if [ ! -d node_modules ]; then
    echo "ERROR: Frontend dependencies are not installed. From the repository root, run:"
    echo "  npm install --prefix jmeter-agent-frontend"
    kill "$BACKEND_PID" 2>/dev/null || true
    exit 1
fi
npm run dev &
FRONTEND_PID=$!

listening() {
    python3 - "$1" "$2" <<'PY'
import sys, urllib.request
url, needle = sys.argv[1], sys.argv[2]
try:
    with urllib.request.urlopen(url, timeout=2) as response:
        body = response.read().decode("utf-8", "replace")
except Exception:
    sys.exit(1)
sys.exit(0 if needle in body else 1)
PY
}

echo ""
echo "Waiting for the backend and the frontend to listen..."
ready=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 \
         21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40 \
         41 42 43 44 45 46 47 48 49 50 51 52 53 54 55 56 57 58 59 60 \
         61 62 63 64 65 66 67 68 69 70 71 72 73 74 75 76 77 78 79 80 \
         81 82 83 84 85 86 87 88 89 90 91 92 93 94 95 96 97 98 99 100 \
         101 102 103 104 105 106 107 108 109 110 111 112 113 114 115 116 117 118 119 120; do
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
    backend_ok=0
    frontend_ok=0
    if listening "http://127.0.0.1:${PORT}/health" "healthy"; then
        backend_ok=1
    fi
    if listening "http://127.0.0.1:${FRONTEND_PORT}/" "JMeter Agent"; then
        frontend_ok=1
    fi
    if [ "$backend_ok" -eq 1 ] && [ "$frontend_ok" -eq 1 ]; then
        ready=1
        break
    fi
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
