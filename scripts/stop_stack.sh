#!/usr/bin/env bash
# Stops all SIL SCADA stack processes started by run_stack.sh (leaves PostgreSQL running unless --stop-pg is passed).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_DIR="$ROOT_DIR/.run_pids"
PG_BIN="/usr/lib/postgresql/16/bin"

for name in hmi plant backend renode; do
  pidfile="$PID_DIR/$name.pid"
  if [ -f "$pidfile" ]; then
    pid="$(cat "$pidfile")"
    if kill -0 "$pid" 2>/dev/null; then
      echo "Stopping $name (PID $pid)..."
      pkill -TERM -P "$pid" 2>/dev/null || true
      kill -TERM "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
      done
      kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$pidfile"
  fi
done
pkill -TERM -f "$ROOT_DIR/hmi/node_modules/.bin/vite" 2>/dev/null || true

if [ "${1:-}" = "--stop-pg" ]; then
  if pg_isready -h 127.0.0.1 -p 5432 -U scada >/dev/null 2>&1; then
    echo "Stopping PostgreSQL 16..."
    "$PG_BIN/pg_ctl" -D "$ROOT_DIR/.pgdata" stop -m fast >/dev/null || true
  fi
fi

echo "SIL SCADA stack stopped."
