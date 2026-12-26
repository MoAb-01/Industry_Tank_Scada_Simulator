#!/usr/bin/env bash
# Launches the complete 4-Tier Industrial Tank Control & SIL SCADA stack:
#   Tier 0: PostgreSQL 16 Historian DB (127.0.0.1:5432)
#   Tier 1: Renode STM32F407VG FreeRTOS ELF (USART2 TCP :3456, Monitor :1234)
#   Tier 2: 50 Hz Physics Plant & SIL Bridge (HTTP :8001)
#   Tier 3: FastAPI SCADA Backend & Historian (HTTP/WS :8000)
#   Tier 4: ISA-101 React + TypeScript HMI (Vite :5173)
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT_DIR/.run_logs"
PID_DIR="$ROOT_DIR/.run_pids"
VENV="$ROOT_DIR/.venv"
RENODE_BIN="${RENODE_BIN:-/home/antigravity/tools/renode/renode}"
PG_BIN="/usr/lib/postgresql/16/bin"

mkdir -p "$LOG_DIR" "$PID_DIR" "$ROOT_DIR/.pgrun"

# 0. Ensure PostgreSQL 16 is running
if ! pg_isready -h 127.0.0.1 -p 5432 -U scada >/dev/null 2>&1; then
  echo "[Tier 0] Starting PostgreSQL 16..."
  if [ ! -f "$ROOT_DIR/.pgdata/PG_VERSION" ]; then
    "$PG_BIN/initdb" -D "$ROOT_DIR/.pgdata" --username=scada --auth=trust --encoding=UTF8 >/dev/null
  fi
  "$PG_BIN/pg_ctl" -D "$ROOT_DIR/.pgdata" -l "$ROOT_DIR/.pgrun/postgres.log" \
    -o "-k $ROOT_DIR/.pgrun -h 127.0.0.1 -p 5432" start >/dev/null
  createdb -h 127.0.0.1 -p 5432 -U scada tank_scada 2>/dev/null || true
else
  echo "[Tier 0] PostgreSQL 16 already running on 127.0.0.1:5432."
fi

# 1. Start Renode STM32F407VG SIL (USART2 :3456, Monitor :1234)
echo "[Tier 1] Starting Renode STM32F407VG FreeRTOS ELF..."
"$RENODE_BIN" --disable-gui --plain --port 1234 --hide-log \
  -e "\$uart_port=3456; include @$ROOT_DIR/renode/tank_sil.resc" \
  >"$LOG_DIR/renode.log" 2>&1 &
echo $! >"$PID_DIR/renode.pid"

for i in $(seq 1 40); do
  if (echo >/dev/tcp/127.0.0.1/3456) 2>/dev/null; then
    echo "[Tier 1] Renode USART2 ready on 127.0.0.1:3456 (Monitor :1234)."
    break
  fi
  sleep 0.25
done

# 3. Start Tier 3 SCADA Backend & Historian (:8000) before Tier 2 streams into it
echo "[Tier 3] Starting FastAPI SCADA Backend & Historian on :8000..."
(
  cd "$ROOT_DIR"
  PYTHONPATH="$ROOT_DIR" "$VENV/bin/uvicorn" backend.app.main:app \
    --host 0.0.0.0 --port 8000 --log-level info \
    >"$LOG_DIR/backend.log" 2>&1
) &
echo $! >"$PID_DIR/backend.pid"

for i in $(seq 1 40); do
  if curl -sf http://127.0.0.1:8000/api/historian/status >/dev/null 2>&1; then
    echo "[Tier 3] SCADA Backend ready on http://127.0.0.1:8000."
    break
  fi
  sleep 0.25
done

# 2. Start Tier 2 Physics Plant & SIL Bridge (:8001)
echo "[Tier 2] Starting 50 Hz Physics Plant & SIL Bridge on :8001..."
(
  cd "$ROOT_DIR"
  PYTHONPATH="$ROOT_DIR" "$VENV/bin/python" -m plant.server \
    --host 0.0.0.0 --port 8001 \
    --renode-host 127.0.0.1 --renode-port 3456 \
    --backend-ws-url ws://127.0.0.1:8000/ws/ingest \
    --backend-http-url http://127.0.0.1:8000/api/internal/ingest \
    --initial-level 45.0 \
    >"$LOG_DIR/plant.log" 2>&1
) &
echo $! >"$PID_DIR/plant.pid"

for i in $(seq 1 40); do
  if curl -sf http://127.0.0.1:8001/health >/dev/null 2>&1; then
    echo "[Tier 2] Physics Plant & SIL Bridge ready on http://127.0.0.1:8001."
    break
  fi
  sleep 0.25
done

# 4. Start Tier 4 ISA-101 HMI (:5173)
echo "[Tier 4] Starting ISA-101 React HMI on :5173..."
(
  cd "$ROOT_DIR/hmi"
  npm run dev -- --host 0.0.0.0 --port 5173 >"$LOG_DIR/hmi.log" 2>&1
) &
echo $! >"$PID_DIR/hmi.pid"

for i in $(seq 1 40); do
  if curl -sf http://127.0.0.1:5173/ >/dev/null 2>&1; then
    echo "[Tier 4] ISA-101 HMI ready on http://127.0.0.1:5173."
    break
  fi
  sleep 0.25
done

echo ""
echo "========================================================="
echo " Industrial Tank Control & SIL SCADA Stack Running"
echo "  - STM32F4 Renode UART : tcp://127.0.0.1:3456 (Mon :1234)"
echo "  - Physics Plant API   : http://127.0.0.1:8001"
echo "  - SCADA Backend API   : http://127.0.0.1:8000"
echo "  - ISA-101 HMI         : http://127.0.0.1:5173"
echo "  - Logs                : $LOG_DIR/"
echo "  - Stop                : $ROOT_DIR/scripts/stop_stack.sh"
echo "========================================================="
