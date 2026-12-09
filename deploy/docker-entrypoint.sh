#!/bin/sh
# Runs as the image user (jmeter, uid 10001). Refuse to start when a data volume
# is not writable, instead of dying later inside SQLite with "unable to open database file".
set -eu

uid=$(id -u)

fail_dir() {
  dir=$1
  cat >&2 <<EOF
jmeter-ai-agent: directory ${dir} is not writable by uid ${uid}.
This container runs as the non-root user jmeter (uid 10001) and does not switch to root.
If you bind-mounted a host directory, make it writable by that user:
  sudo chown -R 10001:10001 <host-directory>
A named volume created by 'docker compose up' inherits the image directory owner and does not need chown.
Without this, startup fails with sqlite3.OperationalError: unable to open database file.
EOF
  exit 1
}

require_writable() {
  dir=$1
  if [ ! -d "$dir" ] || [ ! -w "$dir" ] || [ ! -x "$dir" ]; then
    fail_dir "$dir"
  fi
}

require_writable /app/data
require_writable /app/reports
# /app/test_plans may be mounted read-only or host-owned in CI for pre-existing .jmx plans.
require_writable /app/test_data
require_writable /app/capacity_searches
require_writable /app/logs

# DATABASE_URL may point the SQLite file somewhere other than /app/data.
case "${DATABASE_URL:-}" in
  sqlite+aiosqlite:///*|sqlite:///*)
    db_path=${DATABASE_URL#*:///}
    db_path=${db_path%%\?*}
    case "$db_path" in
      ""|:memory:*)
        ;;
      /*)
        require_writable "$(dirname "$db_path")"
        ;;
    esac
    ;;
esac

exec "$@"
