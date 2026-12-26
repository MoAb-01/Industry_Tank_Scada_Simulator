#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/app"
PORT="${PORT:-7860}"
RENODE_BIN="${RENODE_BIN:-/opt/renode/renode}"

cleanup() {
  echo "[entrypoint] Shutting down background tiers..."
  kill "${PLANT_PID:-}" "${RENODE_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# 1. Start Tier 1: Renode STM32F407VG FreeRTOS + Dual-Slot Bootloader (USART2 :3456)
echo "[Tier 1] Starting Renode STM32F407VG SIL..."
"$RENODE_BIN" --disable-gui --plain --port 1234 --hide-log \
  "$APP_DIR/renode/tank_sil.resc" \
  >/tmp/renode.log 2>&1 &
RENODE_PID=$!

for i in $(seq 1 60); do
  if (echo >/dev/tcp/127.0.0.1/3456) 2>/dev/null; then
    echo "[Tier 1] Renode USART2 ready on 127.0.0.1:3456."
    break
  fi
  sleep 0.25
done

# 2. Start Tier 2: 50 Hz Physics Plant & SIL Bridge (:8001)
echo "[Tier 2] Starting 50 Hz Physics Plant & SIL Bridge on :8001..."
python -m plant.server \
  --host 127.0.0.1 --port 8001 \
  --renode-host 127.0.0.1 --renode-port 3456 \
  --backend-ws-url "ws://127.0.0.1:${PORT}/ws/ingest" \
  --backend-http-url "http://127.0.0.1:${PORT}/api/internal/ingest" \
  --initial-level 45.0 \
  >/tmp/plant.log 2>&1 &
PLANT_PID=$!

# 3. Start Tier 3 + Tier 4: FastAPI SCADA Backend + Static React Bench HMI (:${PORT})
echo "[Tier 3+4] Starting FastAPI SCADA Backend & Bench HMI on 0.0.0.0:${PORT}..."
exec uvicorn backend.app.main:app --host 0.0.0.0 --port "${PORT}" --log-level info
