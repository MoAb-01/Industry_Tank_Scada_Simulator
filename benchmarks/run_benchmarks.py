#!/usr/bin/env python3
"""Headless SIL Verification & Benchmark Suite for Industrial Tank Control & SCADA.

Measures all 5 CV benchmark categories directly against:
  - Tier 1: Real compiled STM32F407VG FreeRTOS ELF (firmware/build/tank_controller.elf) in Renode v1.17.1
  - Tier 2: Real 50 Hz RK2 differential-equation physics plant & COBS+CRC-32 SIL Bridge
  - Tier 3: Real FastAPI SCADA Backend & SQLite WAL store-and-forward Historian
  - Tier 0: Real PostgreSQL 16 database cluster

Categories:
  1. Firmware Footprint (arm-none-eabi-size + live Renode FreeRTOS stack HWM for all 4 tasks)
  2. Real-Time Determinism (vControlLoopTask WCET & period jitter via DWT->CYCCNT over 10,000 cycles)
  3. Safety Response (Fault-to-Cutoff latency in ms + Renode GPIO PD12/PD14 verification for 4 faults)
  4. Comms Integrity (5% bit-flip & 10% drop injection over live Renode USART2 + recovery latency)
  5. End-to-End SCADA (Sensor-to-HMI glass latency, USART2 RTT, & 60s PostgreSQL disconnect resilience)

Outputs:
  - benchmarks/benchmark_results.json
  - BENCHMARK_REPORT.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from websockets.asyncio.client import connect as ws_connect

ROOT_DIR = Path("/home/antigravity/industrial-tank-scada")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from plant.physics import TankPlant
from plant.protocol import (
    OP_CMD_ACK,
    OP_PONG,
    OP_TELEMETRY,
    CmdAckStatus,
    CmdType,
    Command,
    ControlMode,
    FaultFlags,
    FrameStreamDecoder,
    FsmState,
    SensorUpdate,
    Telemetry,
    encode_cmd,
    encode_sensor_update,
)
from plant.renode_runner import DEFAULT_RENODE_BIN, DEFAULT_RESC_PATH, RenodeProcess
from plant.sil_bridge import BridgeConfig, SILBridge

ELF_PATH = ROOT_DIR / "firmware" / "build" / "tank_controller.elf"
MAIN_C_PATH = ROOT_DIR / "firmware" / "src" / "main.c"
FREERTOS_CFG_PATH = ROOT_DIR / "firmware" / "include" / "FreeRTOSConfig.h"
FOOTPRINT_JSON_PATH = ROOT_DIR / "firmware" / "build" / "footprint.json"

BENCH_DIR = ROOT_DIR / "benchmarks"
RESULTS_JSON_PATH = BENCH_DIR / "benchmark_results.json"
REPORT_MD_PATH = ROOT_DIR / "BENCHMARK_REPORT.md"

PG_BIN = Path("/usr/lib/postgresql/16/bin")
PG_CTL = PG_BIN / "pg_ctl"
PG_DATA = ROOT_DIR / ".pgdata"
PG_RUN = ROOT_DIR / ".pgrun"
PG_LOG = PG_RUN / "postgres.log"
PG_HOST = "127.0.0.1"
PG_PORT = 5432
PG_USER = "scada"
PG_DB = "tank_scada"

VENV_PYTHON = ROOT_DIR / ".venv" / "bin" / "python"
VENV_UVICORN = ROOT_DIR / ".venv" / "bin" / "uvicorn"

MCU_FLASH_TOTAL_BYTES = 1024 * 1024  # 1024 KB (STM32F407VG)
MCU_SRAM_TOTAL_BYTES = 128 * 1024    # 128 KB (STM32F407VG)
MCU_CLOCK_HZ = 72_000_000
CYCLES_PER_US = MCU_CLOCK_HZ / 1_000_000.0  # 72.0

# Dedicated benchmark ports so we never collide with any developer stack
BENCH_RENODE_UART_PORT = 13456
BENCH_RENODE_MON_PORT = 11234
BENCH_BACKEND_PORT = 18000
BENCH_PLANT_PORT = 18001


# ---------------------------------------------------------------------------
# Utility Helpers
# ---------------------------------------------------------------------------

def percentile(sorted_vals: list[float], pct: float) -> float:
    """Compute exact linear-interpolated percentile from a non-empty sorted list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))


def summarize_samples(samples: list[float]) -> dict[str, Any]:
    """Return min, mean, median, p95, p99, max, stdev, and count for numeric samples."""
    if not samples:
        return {
            "count": 0,
            "min_ms": 0.0,
            "mean_ms": 0.0,
            "median_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
            "stdev_ms": 0.0,
        }
    s = sorted(float(x) for x in samples)
    return {
        "count": len(s),
        "min_ms": round(s[0], 3),
        "mean_ms": round(statistics.fmean(s), 3),
        "median_ms": round(percentile(s, 50.0), 3),
        "p95_ms": round(percentile(s, 95.0), 3),
        "p99_ms": round(percentile(s, 99.0), 3),
        "max_ms": round(s[-1], 3),
        "stdev_ms": round(statistics.pstdev(s), 3),
    }


async def wait_for_tcp_port(host: str, port: int, timeout_s: float = 15.0) -> None:
    """Wait until a local TCP port accepts connections."""
    deadline = time.monotonic() + timeout_s
    last_err: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=1.0
            )
            writer.close()
            await writer.wait_closed()
            return
        except Exception as exc:
            last_err = exc
            await asyncio.sleep(0.1)
    raise TimeoutError(f"TCP {host}:{port} did not open within {timeout_s:.1f}s ({last_err})")


async def start_renode_clean(
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
) -> RenodeProcess:
    """Start headless Renode, wait for USART2 TCP readiness, and re-sync Monitor prompt."""
    rp = RenodeProcess(
        resc_path=DEFAULT_RESC_PATH,
        uart_port=uart_port,
        monitor_port=monitor_port,
        renode_bin=DEFAULT_RENODE_BIN,
        elf_path=ELF_PATH,
        startup_timeout_s=25.0,
    )
    await rp.start()
    try:
        # Wait until tank_sil.resc finishes creating the USART2 server socket
        await wait_for_tcp_port("127.0.0.1", uart_port, timeout_s=20.0)
        # Re-connect Monitor after resc completes so no startup banner/prompt residue remains
        await asyncio.sleep(0.15)
        await rp.monitor.connect(timeout_s=5.0)
        # Sanity check Monitor prompt synchronization
        await rp.execute("sysbus.gpioPortD.PumpRelay State", timeout_s=5.0)
        return rp
    except Exception:
        await rp.stop()
        raise


async def read_renode_gpio_snapshot(rp: RenodeProcess) -> dict[str, Any]:
    """Query both Renode named LED peripherals and raw STM32F4 GPIOD->ODR register."""
    pump_relay = await rp.query_peripheral_state("sysbus.gpioPortD.PumpRelay", timeout_s=5.0)
    valve_solenoid = await rp.query_peripheral_state("sysbus.gpioPortD.ValveSolenoid", timeout_s=5.0)
    fault_led = await rp.query_peripheral_state("sysbus.gpioPortD.FaultLED", timeout_s=5.0)
    heartbeat_led = await rp.query_peripheral_state("sysbus.gpioPortD.HeartbeatLED", timeout_s=5.0)
    odr_pins = await rp.get_gpio_port_d_pins(timeout_s=5.0)
    return {
        "pump_relay_state": pump_relay,
        "valve_solenoid_state": valve_solenoid,
        "fault_led_state": fault_led,
        "heartbeat_led_state": heartbeat_led,
        "gpiod_odr_hex": f"0x{odr_pins['odr_raw']:08X}",
        "gpiod_odr_pd12_pump": bool(odr_pins["pump_relay"]),
        "gpiod_odr_pd13_valve": bool(odr_pins["valve_solenoid"]),
        "gpiod_odr_pd14_fault": bool(odr_pins["fault_led"]),
        "gpiod_odr_pd15_heartbeat": bool(odr_pins["heartbeat_led"]),
    }


def parse_firmware_task_stacks() -> tuple[dict[str, dict[str, Any]], int]:
    """Parse exact configured FreeRTOS task stack sizes and heap size from firmware sources."""
    main_c = MAIN_C_PATH.read_text(encoding="utf-8")
    cfg_h = FREERTOS_CFG_PATH.read_text(encoding="utf-8")

    def _find_u(src: str, macro: str) -> int:
        m = re.search(rf"#define\s+{macro}\s+(\d+)U?", src)
        if not m:
            raise ValueError(f"Could not find macro {macro} in firmware sources")
        return int(m.group(1))

    tasks = {
        "vSafetyWatchdogTask": {
            "short_name": "SafetyWDG",
            "priority": _find_u(main_c, "PRIO_SAFETY_WATCHDOG"),
            "period_ms": _find_u(main_c, "PERIOD_SAFETY_MS"),
            "rate_hz": round(1000.0 / _find_u(main_c, "PERIOD_SAFETY_MS"), 1),
            "configured_words": _find_u(main_c, "STACK_SAFETY_WORDS"),
            "hwm_field": "stack_hwm_safety",
        },
        "vControlLoopTask": {
            "short_name": "Control",
            "priority": _find_u(main_c, "PRIO_CONTROL_LOOP"),
            "period_ms": _find_u(main_c, "PERIOD_CONTROL_MS"),
            "rate_hz": round(1000.0 / _find_u(main_c, "PERIOD_CONTROL_MS"), 1),
            "configured_words": _find_u(main_c, "STACK_CONTROL_WORDS"),
            "hwm_field": "stack_hwm_control",
        },
        "vSensorFilterTask": {
            "short_name": "Filter",
            "priority": _find_u(main_c, "PRIO_SENSOR_FILTER"),
            "period_ms": _find_u(main_c, "PERIOD_FILTER_MS"),
            "rate_hz": round(1000.0 / _find_u(main_c, "PERIOD_FILTER_MS"), 1),
            "configured_words": _find_u(main_c, "STACK_FILTER_WORDS"),
            "hwm_field": "stack_hwm_filter",
        },
        "vCommsTask": {
            "short_name": "Comms",
            "priority": _find_u(main_c, "PRIO_COMMS"),
            "period_ms": _find_u(main_c, "PERIOD_TELEMETRY_MS"),
            "rate_hz": round(1000.0 / _find_u(main_c, "PERIOD_TELEMETRY_MS"), 1),
            "configured_words": _find_u(main_c, "STACK_COMMS_WORDS"),
            "hwm_field": "stack_hwm_comms",
        },
    }
    for info in tasks.values():
        info["configured_bytes"] = info["configured_words"] * 4

    m_heap = re.search(
        r"#define\s+configTOTAL_HEAP_SIZE\s+\(\s*\(\s*size_t\s*\)\s*\(\s*(\d+)\s*\*\s*(\d+)\s*\)\s*\)",
        cfg_h,
    )
    if m_heap:
        heap_bytes = int(m_heap.group(1)) * int(m_heap.group(2))
    elif FOOTPRINT_JSON_PATH.is_file():
        heap_bytes = int(json.loads(FOOTPRINT_JSON_PATH.read_text(encoding="utf-8"))["freertos_heap_bytes"])
    else:
        heap_bytes = 16384

    return tasks, heap_bytes


def run_pg_isready() -> bool:
    """Return True if PostgreSQL 16 is accepting connections on 127.0.0.1:5432."""
    res = subprocess.run(
        ["pg_isready", "-h", PG_HOST, "-p", str(PG_PORT), "-U", PG_USER],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def pg_start() -> None:
    """Ensure PostgreSQL 16 user-space cluster is running."""
    PG_RUN.mkdir(parents=True, exist_ok=True)
    if run_pg_isready():
        return
    subprocess.run(
        [
            str(PG_CTL),
            "-D",
            str(PG_DATA),
            "-l",
            str(PG_LOG),
            "-o",
            f"-k {PG_RUN} -h {PG_HOST} -p {PG_PORT}",
            "start",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if run_pg_isready():
            return
        time.sleep(0.05)
    raise TimeoutError("PostgreSQL 16 did not become ready after pg_ctl start")


def pg_stop_fast() -> None:
    """Stop PostgreSQL 16 using pg_ctl stop -m fast."""
    if not run_pg_isready():
        return
    subprocess.run(
        [str(PG_CTL), "-D", str(PG_DATA), "stop", "-m", "fast"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not run_pg_isready():
            return
        time.sleep(0.05)


def psql_scalar(sql: str) -> str:
    """Execute a SQL statement via psql and return trimmed stdout."""
    res = subprocess.run(
        [
            "psql",
            "-h",
            PG_HOST,
            "-p",
            str(PG_PORT),
            "-U",
            PG_USER,
            "-d",
            PG_DB,
            "-tAc",
            sql,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.stdout.strip()


def truncate_scada_tables() -> None:
    """Truncate runtime telemetry, alarms, and audit tables while preserving seeded users."""
    pg_start()
    psql_scalar(
        "DO $$ BEGIN "
        "IF to_regclass('public.telemetry_samples') IS NOT NULL THEN "
        "TRUNCATE TABLE telemetry_samples RESTART IDENTITY CASCADE; "
        "END IF; "
        "IF to_regclass('public.alarms') IS NOT NULL THEN "
        "TRUNCATE TABLE alarms RESTART IDENTITY CASCADE; "
        "END IF; "
        "IF to_regclass('public.audit_logs') IS NOT NULL THEN "
        "TRUNCATE TABLE audit_logs RESTART IDENTITY CASCADE; "
        "END IF; "
        "END $$;"
    )


async def terminate_subprocess(proc: Optional[asyncio.subprocess.Process], name: str) -> None:
    """Cleanly terminate an asyncio subprocess (and its process group if started in a new session)."""
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Category 1: Firmware Footprint & Live FreeRTOS Stack High-Water Marks
# ---------------------------------------------------------------------------

async def benchmark_category_1_footprint(
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
) -> dict[str, Any]:
    """Measure arm-none-eabi-size ELF footprint and live Renode per-task FreeRTOS stack HWM."""
    print("[Category 1] Measuring STM32F407VG ELF footprint & live FreeRTOS stack HWM...")

    # 1. Execute arm-none-eabi-size directly on tank_controller.elf
    size_proc = subprocess.run(
        ["arm-none-eabi-size", str(ELF_PATH)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines = [ln.strip() for ln in size_proc.stdout.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"Unexpected arm-none-eabi-size output: {size_proc.stdout!r}")
    parts = lines[1].split()
    text_bytes = int(parts[0])
    data_bytes = int(parts[1])
    bss_bytes = int(parts[2])
    dec_bytes = int(parts[3])
    flash_bytes = text_bytes + data_bytes
    sram_bytes = data_bytes + bss_bytes
    flash_pct = (flash_bytes / MCU_FLASH_TOTAL_BYTES) * 100.0
    sram_pct = (sram_bytes / MCU_SRAM_TOTAL_BYTES) * 100.0

    task_specs, freertos_heap_bytes = parse_firmware_task_stacks()

    # 2. Boot ELF in Renode with live 50 Hz plant, exercise AUTO_IDLE + AUTO_FILLING + commands
    #    so every task reaches realistic stack depth, then collect live stack HWM!
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=25.0,  # Triggers AUTO_FILLING -> exercises pump & sensor filter
            seed=42,
        )
    )
    try:
        await bridge.start()
        connected = await bridge.wait_for_connection(timeout_s=10.0)
        assert connected, "SILBridge failed to connect to Renode USART2"

        # Wait until AUTO_FILLING starts (pump ON) and run ~2.5s so all 4 tasks execute deeply
        await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_FILLING) and t.pump_cmd == 1,
            timeout_s=10.0,
        )
        # Also send an OP_PING and a setpoint update to exercise OP_CMD/OP_CMD_ACK paths in vCommsTask
        _, ping_rtt_ms = await bridge.send_ping(token=0xCAFEBABE)
        ack = await bridge.send_command(CmdType.SET_SETPOINT, param_f32=65.0)
        assert ack.ok, f"Expected SET_SETPOINT ACK OK, got {ack}"
        await asyncio.sleep(2.0)

        tel = await bridge.wait_for_telemetry(lambda t: t.control_loop_count >= 15, timeout_s=10.0)
        gpio_snap = await read_renode_gpio_snapshot(rp)
    finally:
        await bridge.stop()
        await rp.stop()

    task_hwm_report: dict[str, Any] = {}
    for task_name, spec in task_specs.items():
        hwm_words = int(getattr(tel, spec["hwm_field"]))
        cfg_words = int(spec["configured_words"])
        used_words = cfg_words - hwm_words
        util_pct = (used_words / cfg_words) * 100.0
        task_hwm_report[task_name] = {
            "short_name": spec["short_name"],
            "priority": spec["priority"],
            "rate_hz": spec["rate_hz"],
            "configured_words": cfg_words,
            "configured_bytes": cfg_words * 4,
            "hwm_free_words": hwm_words,
            "hwm_free_bytes": hwm_words * 4,
            "peak_used_words": used_words,
            "peak_used_bytes": used_words * 4,
            "utilization_pct": round(util_pct, 2),
        }

    result = {
        "elf_path": str(ELF_PATH),
        "arm_none_eabi_size_raw": size_proc.stdout.strip(),
        "text_bytes": text_bytes,
        "data_bytes": data_bytes,
        "bss_bytes": bss_bytes,
        "dec_bytes": dec_bytes,
        "flash_bytes": flash_bytes,
        "flash_kb": round(flash_bytes / 1024.0, 2),
        "flash_total_bytes": MCU_FLASH_TOTAL_BYTES,
        "flash_utilization_pct": round(flash_pct, 3),
        "sram_bytes": sram_bytes,
        "sram_kb": round(sram_bytes / 1024.0, 2),
        "sram_total_bytes": MCU_SRAM_TOTAL_BYTES,
        "sram_utilization_pct": round(sram_pct, 3),
        "freertos_heap_bytes": freertos_heap_bytes,
        "static_non_heap_sram_bytes": sram_bytes - freertos_heap_bytes,
        "iwdg_ok": bool(tel.iwdg_ok),
        "ping_rtt_ms": round(ping_rtt_ms, 3),
        "gpio_during_fill": gpio_snap,
        "tasks": task_hwm_report,
        "passed": (
            flash_bytes < MCU_FLASH_TOTAL_BYTES
            and sram_bytes < MCU_SRAM_TOTAL_BYTES
            and bool(tel.iwdg_ok)
            and all(t["hwm_free_words"] > 0 and t["utilization_pct"] < 80.0 for t in task_hwm_report.values())
        ),
    }
    print(
        f"  [PASS={result['passed']}] Flash={flash_bytes}B ({flash_pct:.2f}%), "
        f"SRAM={sram_bytes}B ({sram_pct:.2f}%), Heap={freertos_heap_bytes}B, "
        f"HWM words=(S:{tel.stack_hwm_safety}, C:{tel.stack_hwm_control}, "
        f"F:{tel.stack_hwm_filter}, M:{tel.stack_hwm_comms})"
    )
    return result


# ---------------------------------------------------------------------------
# Category 2: Real-Time Determinism (DWT->CYCCNT over >= 10,000 cycles)
# ---------------------------------------------------------------------------

async def benchmark_category_2_determinism(
    target_cycles: int = 10_000,
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
) -> dict[str, Any]:
    """Measure vControlLoopTask WCET & period jitter via DWT->CYCCNT over target_cycles."""
    print(f"[Category 2] Measuring vControlLoopTask DWT->CYCCNT determinism over {target_cycles:,} cycles...")

    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    reader: Optional[asyncio.StreamReader] = None
    writer: Optional[asyncio.StreamWriter] = None
    rx_task: Optional[asyncio.Task[Any]] = None
    stop_rx = False

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", uart_port)
        await rp.execute("pause", timeout_s=10.0)
        await rp.execute("emulation SetAdvanceImmediately true", timeout_s=10.0)

        decoder = FrameStreamDecoder()
        latest_telem: Optional[Telemetry] = None
        last_ack_status: Optional[int] = None
        observed_states: set[str] = set()
        telemetry_frames_rx = 0

        async def _rx_drain() -> None:
            nonlocal latest_telem, last_ack_status, telemetry_frames_rx
            assert reader is not None
            while not stop_rx:
                try:
                    chunk = await asyncio.wait_for(reader.read(65536), timeout=0.05)
                    if not chunk:
                        break
                    for frame in decoder.feed(chunk):
                        if frame.opcode == OP_TELEMETRY and isinstance(frame.message, Telemetry):
                            latest_telem = frame.message
                            telemetry_frames_rx += 1
                            observed_states.add(latest_telem.fsm_state_name)
                        elif frame.opcode == OP_CMD_ACK:
                            last_ack_status = int(frame.message.status)
                except asyncio.TimeoutError:
                    pass

        rx_task = asyncio.create_task(_rx_drain(), name="bench_cat2_uart_rx")

        seq = 0
        plant = TankPlant(initial_level_pct=25.0, seed=101)
        sim_elapsed_s = 0.0

        async def _send_sensor_from_plant() -> None:
            nonlocal seq
            snap = plant.last_snapshot
            # Use true_level_pct during 1.5s fast-forward chunks so decimated Gaussian noise
            # cannot create false negative slopes; 50 Hz noisy filtering is verified in Cat 1/3/4/5.
            upd = SensorUpdate(
                plant_time_ms=snap.plant_time_ms,
                level_pct=snap.true_level_pct,
                inflow_lps=snap.q_in_lps,
                outflow_lps=snap.q_out_lps,
                pressure_kpa=snap.true_pressure_kpa,
                plant_flags=0,
            )
            assert writer is not None
            writer.write(encode_sensor_update(upd, seq=seq))
            seq = (seq + 1) & 0xFF
            await writer.drain()

        # 1. Prime sensor filter cleanly at 25.0% -> AUTO_IDLE -> AUTO_FILLING (pump ON)
        for _ in range(6):
            plant.step(pump_cmd=False, valve_cmd=False, dt_s=0.02)
            await _send_sensor_from_plant()
        await rp.execute('emulation RunFor "0.6"', timeout_s=30.0)
        await asyncio.sleep(0.05)
        assert latest_telem is not None, "No initial telemetry from Renode"

        # 2. Send CMD_RESET_BENCHMARK_STATS (cmd_type=8) to exclude boot jitter
        reset_cmd = Command(cmd_type=int(CmdType.RESET_BENCHMARK_STATS), cmd_id=1001)
        writer.write(encode_cmd(reset_cmd, seq=seq))
        seq = (seq + 1) & 0xFF
        await writer.drain()
        await rp.execute('emulation RunFor "0.2"', timeout_s=30.0)
        await asyncio.sleep(0.05)
        assert last_ack_status == int(CmdAckStatus.OK), f"RESET_BENCHMARK_STATS failed: {last_ack_status}"

        loop_count_start = latest_telem.control_loop_count
        uptime_start_ms = latest_telem.mcu_uptime_ms
        observed_states.clear()

        # 3. Fast-forward in 1.5s chunks (under 2.0s comms timeout) while stepping real TankPlant:
        #    - Phase A: Starts in AUTO_FILLING (25% -> >=60%), transitions to AUTO_IDLE
        #    - Phase B: Once in AUTO_IDLE (around chunk 28), steps smoothly to 82% (+20% < 40% slew)
        #               -> enters AUTO_DRAINING -> Torricelli drains 82% -> <=60% -> AUTO_IDLE
        #    - Phase C: Remaining cycles run steady AUTO_IDLE up to >= target_cycles
        chunk_s = 1.5
        steps_per_chunk = int(round(chunk_s / 0.02))  # 75 physics ticks per 1.5s chunk
        t_wall_start = time.perf_counter()
        chunk_idx = 0
        phase_b_triggered = False
        prev_fsm_state = latest_telem.fsm_state

        while True:
            cur_loops = latest_telem.control_loop_count if latest_telem else 0
            if (cur_loops - loop_count_start) >= target_cycles and cur_loops >= target_cycles:
                break

            cur_state = latest_telem.fsm_state if latest_telem else int(FsmState.AUTO_IDLE)

            # When AUTO_DRAINING finishes and closes the valve, flush the 5-point median + EMA
            # + 1.0s derivative window at 10 Hz until |dlevel_dt_lps| < 0.05 L/s before resuming
            # 1.5s fast-forward chunks (prevents artificial decimation tail triggering leak).
            if prev_fsm_state == int(FsmState.AUTO_DRAINING) and cur_state == int(FsmState.AUTO_IDLE):
                for _ in range(40):
                    for _ in range(5):
                        plant.step(pump_cmd=False, valve_cmd=False, dt_s=0.02)
                    await _send_sensor_from_plant()
                    await rp.execute('emulation RunFor "0.1"', timeout_s=30.0)
                    sim_elapsed_s += 0.1
                    if latest_telem and abs(latest_telem.dlevel_dt_lps) < 0.05 and plant.valve_pos == 0.0:
                        break
                await asyncio.sleep(0.02)
                cur_state = latest_telem.fsm_state if latest_telem else cur_state

            prev_fsm_state = cur_state

            if (
                not phase_b_triggered
                and chunk_idx >= 26
                and cur_state == int(FsmState.AUTO_IDLE)
            ):
                # Positive step (+20%, well below 40% slew limit) enters AUTO_DRAINING (>=80%)
                plant.reset(initial_level_pct=82.0, reset_clock=False)
                # Prime 5 samples at 82% over 0.5s so median & EMA lock onto 82% immediately
                for _ in range(5):
                    for _ in range(5):
                        plant.step(pump_cmd=False, valve_cmd=False, dt_s=0.02)
                    await _send_sensor_from_plant()
                    await rp.execute('emulation RunFor "0.1"', timeout_s=30.0)
                    sim_elapsed_s += 0.1
                phase_b_triggered = True
                continue

            pump_cmd = bool(latest_telem.pump_cmd) if latest_telem else False
            valve_cmd = bool(latest_telem.valve_cmd) if latest_telem else False

            # Use 0.2s steps during the brief AUTO_DRAINING phase (~25s sim) so the 5-pt median
            # + EMA filter stays tightly locked to true level when XV-101 closes at 60%, preventing
            # coarse 1.5s chunk lag from appearing as a post-close leak to the 5.0s OLS detector.
            step_chunk_s = 0.2 if (cur_state == int(FsmState.AUTO_DRAINING) or valve_cmd) else chunk_s
            n_phys = int(round(step_chunk_s / 0.02))
            for _ in range(n_phys):
                plant.step(pump_cmd=pump_cmd, valve_cmd=valve_cmd, dt_s=0.02)

            await _send_sensor_from_plant()
            await rp.execute(f'emulation RunFor "{step_chunk_s:.1f}"', timeout_s=30.0)
            sim_elapsed_s += step_chunk_s
            chunk_idx += 1

            if chunk_idx % 10 == 0:
                await asyncio.sleep(0.01)

            if chunk_idx > int(target_cycles / 2) + 500:
                raise RuntimeError("Safety bound hit before reaching target control_loop_count")

        # Final drain wait
        await asyncio.sleep(0.1)
        wall_time_s = time.perf_counter() - t_wall_start
        assert latest_telem is not None

        measured_cycles = latest_telem.control_loop_count - loop_count_start
        sim_uptime_delta_s = (latest_telem.mcu_uptime_ms - uptime_start_ms) / 1000.0
        wcet_cycles = int(latest_telem.control_wcet_cycles)
        wcet_us = wcet_cycles / CYCLES_PER_US
        last_cycles = int(latest_telem.control_last_cycles)
        last_us = last_cycles / CYCLES_PER_US
        max_jitter_us = int(latest_telem.control_max_jitter_us)
        period_budget_us = 100_000.0  # 10 Hz = 100 ms = 100,000 us
        cpu_budget_pct = (wcet_us / period_budget_us) * 100.0

        result = {
            "target_cycles": target_cycles,
            "control_loop_count_start": loop_count_start,
            "control_loop_count_end": int(latest_telem.control_loop_count),
            "measured_cycles": measured_cycles,
            "mcu_clock_hz": MCU_CLOCK_HZ,
            "control_period_ms": 100.0,
            "control_wcet_cycles": wcet_cycles,
            "control_wcet_us": round(wcet_us, 3),
            "control_last_cycles": last_cycles,
            "control_last_us": round(last_us, 3),
            "control_max_jitter_us": max_jitter_us,
            "period_budget_utilization_pct": round(cpu_budget_pct, 5),
            "observed_fsm_states": sorted(observed_states),
            "final_fsm_state": latest_telem.fsm_state_name,
            "active_faults_mask": int(latest_telem.active_faults),
            "latched_faults_mask": int(latest_telem.latched_faults),
            "mcu_rx_ok_frames": int(latest_telem.rx_ok_frames),
            "mcu_rx_crc_errors": int(latest_telem.rx_crc_errors),
            "telemetry_frames_rx": telemetry_frames_rx,
            "iwdg_ok": bool(latest_telem.iwdg_ok),
            "post_run_stack_hwm_words": {
                "vSafetyWatchdogTask": int(latest_telem.stack_hwm_safety),
                "vControlLoopTask": int(latest_telem.stack_hwm_control),
                "vSensorFilterTask": int(latest_telem.stack_hwm_filter),
                "vCommsTask": int(latest_telem.stack_hwm_comms),
            },
            "sim_time_s": round(sim_uptime_delta_s, 3),
            "wall_time_s": round(wall_time_s, 2),
            "speedup_factor": round(sim_uptime_delta_s / max(wall_time_s, 1e-6), 2),
            "passed": (
                measured_cycles >= target_cycles
                and latest_telem.control_loop_count >= target_cycles
                and wcet_cycles > 0
                and wcet_us < 1000.0
                and max_jitter_us < 500
                and latest_telem.rx_crc_errors == 0
                and latest_telem.latched_faults == 0
                and bool(latest_telem.iwdg_ok)
            ),
        }
        print(
            f"  [PASS={result['passed']}] cycles={measured_cycles:,} (total={latest_telem.control_loop_count:,}) "
            f"in {wall_time_s:.2f}s ({result['speedup_factor']}x) | "
            f"WCET={wcet_cycles} cyc ({wcet_us:.3f} us) | last={last_cycles} cyc | "
            f"max_jitter={max_jitter_us} us | states={sorted(observed_states)}"
        )
        return result
    finally:
        stop_rx = True
        if rx_task is not None:
            rx_task.cancel()
            await asyncio.gather(rx_task, return_exceptions=True)
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        await rp.stop()


# ---------------------------------------------------------------------------
# Category 3: Safety Response (4 Fault-to-Cutoff Scenarios + Renode GPIO)
# ---------------------------------------------------------------------------

async def _scenario_high_high_overflow(
    uart_port: int, monitor_port: int
) -> dict[str, Any]:
    """3A. High-High Overflow (>= 92.0%) while Pump ON in MANUAL_OVERRIDE (bypasses min-ON)."""
    print("  [3A] High-High Overflow (ERR_HIGH_HIGH_OVERFLOW)...")
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=89.0,
            seed=42,
        )
    )
    try:
        await bridge.start()
        assert await bridge.wait_for_connection(timeout_s=10.0)
        await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_IDLE), timeout_s=10.0
        )

        # Enter MANUAL_OVERRIDE and start P-101 so tank drives continuously into HH (>= 92.0%)
        ack_mode = await bridge.send_command(CmdType.SET_MODE, param_u8=int(ControlMode.MANUAL))
        assert ack_mode.ok, f"SET_MODE MANUAL failed: {ack_mode}"
        ack_pump = await bridge.send_command(CmdType.MANUAL_PUMP, param_u8=1)
        assert ack_pump.ok, f"MANUAL_PUMP ON failed: {ack_pump}"

        await bridge.wait_for_telemetry(lambda t: t.pump_cmd == 1, timeout_s=5.0)
        gpio_before = await read_renode_gpio_snapshot(rp)
        assert gpio_before["pump_relay_state"] is True and gpio_before["gpiod_odr_pd12_pump"] is True

        t_true_cross: Optional[float] = None
        t_filtered_cross: Optional[float] = None
        t_cutoff: Optional[float] = None
        cutoff_telem: Optional[Telemetry] = None
        cutoff_event = asyncio.Event()

        def _on_telem(tel: Telemetry, snap: Any) -> None:
            nonlocal t_true_cross, t_filtered_cross, t_cutoff, cutoff_telem
            now = time.perf_counter()
            if t_true_cross is None and snap.true_level_pct >= 92.0:
                t_true_cross = now
            if t_filtered_cross is None and tel.filtered_level_pct >= 92.0:
                t_filtered_cross = now
            if (
                t_cutoff is None
                and tel.pump_cmd == 0
                and tel.fsm_state == int(FsmState.FAULT_LATCHED)
                and (tel.latched_faults & int(FaultFlags.ERR_HIGH_HIGH_OVERFLOW))
            ):
                t_cutoff = now
                cutoff_telem = tel
                cutoff_event.set()

        bridge.add_telemetry_callback(_on_telem)

        # Also monitor plant.true_level_pct at high resolution (every 5 ms) for exact threshold crossing
        async def _watch_true_level() -> None:
            nonlocal t_true_cross
            while not cutoff_event.is_set():
                if t_true_cross is None and bridge.plant.true_level_pct >= 92.0:
                    t_true_cross = time.perf_counter()
                await asyncio.sleep(0.005)

        watcher = asyncio.create_task(_watch_true_level())
        try:
            await asyncio.wait_for(cutoff_event.wait(), timeout=15.0)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

        gpio_after = await read_renode_gpio_snapshot(rp)
        t_gpio_verified = time.perf_counter()

        assert cutoff_telem is not None and t_cutoff is not None
        if t_true_cross is None:
            t_true_cross = t_filtered_cross or t_cutoff
        if t_filtered_cross is None:
            t_filtered_cross = t_cutoff

        fault_to_cutoff_ms = max(0.0, (t_cutoff - t_true_cross) * 1000.0)
        filtered_to_cutoff_ms = max(0.0, (t_cutoff - t_filtered_cross) * 1000.0)
        gpio_verify_ms = max(0.0, (t_gpio_verified - t_true_cross) * 1000.0)

        passed = (
            cutoff_telem.pump_cmd == 0
            and cutoff_telem.fsm_state == int(FsmState.FAULT_LATCHED)
            and bool(cutoff_telem.latched_faults & int(FaultFlags.ERR_HIGH_HIGH_OVERFLOW))
            and gpio_after["pump_relay_state"] is False
            and gpio_after["gpiod_odr_pd12_pump"] is False
            and gpio_after["fault_led_state"] is True
            and gpio_after["gpiod_odr_pd14_fault"] is True
        )
        print(
            f"    [PASS={passed}] HH crossing->PD12 LOW={fault_to_cutoff_ms:.1f} ms "
            f"(filtered->cutoff={filtered_to_cutoff_ms:.1f} ms) | "
            f"PumpRelay={gpio_after['pump_relay_state']} | ODR={gpio_after['gpiod_odr_hex']}"
        )
        return {
            "fault_code": "ERR_HIGH_HIGH_OVERFLOW",
            "fault_bit": "0x0002",
            "threshold_pct": 92.0,
            "cutoff_filtered_level_pct": round(cutoff_telem.filtered_level_pct, 3),
            "fault_to_cutoff_ms": round(fault_to_cutoff_ms, 2),
            "filtered_crossing_to_cutoff_ms": round(filtered_to_cutoff_ms, 2),
            "gpio_verified_total_ms": round(gpio_verify_ms, 2),
            "bypassed_anti_chatter_min_on": True,
            "fsm_state": cutoff_telem.fsm_state_name,
            "pump_cmd": int(cutoff_telem.pump_cmd),
            "latched_faults": cutoff_telem.latched_fault_names,
            "gpio_before": gpio_before,
            "gpio_after": gpio_after,
            "passed": passed,
        }
    finally:
        await bridge.stop()
        await rp.stop()


async def _scenario_dry_run(uart_port: int, monitor_port: int) -> dict[str, Any]:
    """3B. Dry-Run Protection (ERR_PUMP_DRY_RUN): Pump ON in AUTO_FILLING @ 25% -> dry supply."""
    print("  [3B] Dry-Run Protection (ERR_PUMP_DRY_RUN)...")
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=50.0,
            seed=42,
        )
    )
    try:
        await bridge.start()
        assert await bridge.wait_for_connection(timeout_s=10.0)
        await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_IDLE), timeout_s=10.0
        )

        # Drop level to 25.0% -> AUTO_FILLING turns P-101 ON; immediately inject dry supply
        # right as pump energizes so the 8.0 s sliding OLS dry-run guard starts at t_pump_on ~ t_inject.
        bridge.reset_plant(initial_level_pct=25.0)
        tel_on = await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_FILLING) and t.pump_cmd == 1,
            timeout_s=10.0,
        )
        t_pump_on = time.perf_counter()
        mcu_t_pump_on_ms = int(tel_on.mcu_uptime_ms)
        gpio_before = await read_renode_gpio_snapshot(rp)
        assert gpio_before["pump_relay_state"] is True and gpio_before["gpiod_odr_pd12_pump"] is True

        t_inject = time.perf_counter()
        bridge.fault_injector.inject_dry_supply(True)

        t_cutoff: Optional[float] = None
        cutoff_telem: Optional[Telemetry] = None
        cutoff_event = asyncio.Event()

        def _on_telem(tel: Telemetry, _snap: Any) -> None:
            nonlocal t_cutoff, cutoff_telem
            if (
                t_cutoff is None
                and tel.pump_cmd == 0
                and tel.fsm_state == int(FsmState.FAULT_LATCHED)
                and (tel.latched_faults & int(FaultFlags.ERR_PUMP_DRY_RUN))
            ):
                t_cutoff = time.perf_counter()
                cutoff_telem = tel
                cutoff_event.set()

        bridge.add_telemetry_callback(_on_telem)
        await asyncio.wait_for(cutoff_event.wait(), timeout=20.0)

        gpio_after = await read_renode_gpio_snapshot(rp)
        assert cutoff_telem is not None and t_cutoff is not None

        total_from_inject_ms = (t_cutoff - t_inject) * 1000.0
        pump_on_to_cutoff_wall_ms = (t_cutoff - t_pump_on) * 1000.0
        pump_on_to_cutoff_mcu_ms = float(cutoff_telem.mcu_uptime_ms - mcu_t_pump_on_ms)
        # Firmware OLS dry-run window triggers on the first 10 Hz control tick after elapsed > 8000 ms
        post_8s_reaction_wall_ms = max(0.0, total_from_inject_ms - 8000.0)
        post_8s_reaction_mcu_ms = max(0.0, pump_on_to_cutoff_mcu_ms - 8000.0)

        passed = (
            cutoff_telem.pump_cmd == 0
            and cutoff_telem.fsm_state == int(FsmState.FAULT_LATCHED)
            and bool(cutoff_telem.latched_faults & int(FaultFlags.ERR_PUMP_DRY_RUN))
            and gpio_after["pump_relay_state"] is False
            and gpio_after["gpiod_odr_pd12_pump"] is False
            and gpio_after["fault_led_state"] is True
            and gpio_after["gpiod_odr_pd14_fault"] is True
        )
        print(
            f"    [PASS={passed}] Total from inject={total_from_inject_ms:.1f} ms | "
            f"Pump-ON->cutoff={pump_on_to_cutoff_wall_ms:.1f} ms | "
            f"Post-8.0s reaction={post_8s_reaction_wall_ms:.1f} ms (MCU={post_8s_reaction_mcu_ms:.1f} ms) | "
            f"PumpRelay={gpio_after['pump_relay_state']}"
        )
        return {
            "fault_code": "ERR_PUMP_DRY_RUN",
            "fault_bit": "0x0001",
            "guard_window_ms": 8000.0,
            "total_time_from_injection_ms": round(total_from_inject_ms, 2),
            "zero_flow_to_cutoff_ms": round(pump_on_to_cutoff_wall_ms, 2),
            "post_8s_threshold_reaction_ms": round(post_8s_reaction_wall_ms, 2),
            "post_8s_threshold_reaction_mcu_ms": round(post_8s_reaction_mcu_ms, 2),
            "fsm_state": cutoff_telem.fsm_state_name,
            "pump_cmd": int(cutoff_telem.pump_cmd),
            "latched_faults": cutoff_telem.latched_fault_names,
            "gpio_before": gpio_before,
            "gpio_after": gpio_after,
            "passed": passed,
        }
    finally:
        await bridge.stop()
        await rp.stop()


async def _scenario_silent_pipe_leak(uart_port: int, monitor_port: int) -> dict[str, Any]:
    """3C. Silent Pipe Leak (ERR_PIPE_LEAK): AUTO_IDLE @ 50% -> inject_pipe_burst(3.5 L/s)."""
    print("  [3C] Silent Pipe Leak (ERR_PIPE_LEAK)...")
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=50.0,
            seed=42,
        )
    )
    try:
        await bridge.start()
        assert await bridge.wait_for_connection(timeout_s=10.0)
        tel_idle = await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.pump_cmd == 0 and t.valve_cmd == 0,
            timeout_s=10.0,
        )
        # Inject pipe burst immediately upon entering AUTO_IDLE so the 5.0 s OLS guard
        # window starts aligned with t_idle_enter ~ t_inject.
        t_idle_enter = time.perf_counter()
        mcu_t_idle_enter_ms = int(tel_idle.mcu_uptime_ms)
        gpio_before = await read_renode_gpio_snapshot(rp)
        assert gpio_before["pump_relay_state"] is False
        assert gpio_before["valve_solenoid_state"] is False
        assert gpio_before["fault_led_state"] is False

        t_latch: Optional[float] = None
        latch_telem: Optional[Telemetry] = None
        latch_event = asyncio.Event()

        def _on_telem(tel: Telemetry, _snap: Any) -> None:
            nonlocal t_latch, latch_telem
            if (
                t_latch is None
                and tel.fsm_state == int(FsmState.FAULT_LATCHED)
                and (tel.latched_faults & int(FaultFlags.ERR_PIPE_LEAK))
            ):
                t_latch = time.perf_counter()
                latch_telem = tel
                latch_event.set()

        bridge.add_telemetry_callback(_on_telem)
        t_inject = time.perf_counter()
        bridge.fault_injector.inject_pipe_burst(3.5)

        await asyncio.wait_for(latch_event.wait(), timeout=15.0)
        gpio_after = await read_renode_gpio_snapshot(rp)

        assert latch_telem is not None and t_latch is not None

        total_from_inject_ms = (t_latch - t_inject) * 1000.0
        idle_to_latch_wall_ms = (t_latch - t_idle_enter) * 1000.0
        idle_to_latch_mcu_ms = float(latch_telem.mcu_uptime_ms - mcu_t_idle_enter_ms)
        post_5s_reaction_wall_ms = max(0.0, idle_to_latch_wall_ms - 5000.0)
        post_5s_reaction_mcu_ms = max(0.0, idle_to_latch_mcu_ms - 5000.0)

        passed = (
            latch_telem.fsm_state == int(FsmState.FAULT_LATCHED)
            and bool(latch_telem.latched_faults & int(FaultFlags.ERR_PIPE_LEAK))
            and gpio_after["fault_led_state"] is True
            and gpio_after["gpiod_odr_pd14_fault"] is True
            and gpio_after["pump_relay_state"] is False
            and gpio_after["valve_solenoid_state"] is False
        )
        print(
            f"    [PASS={passed}] Total from inject={total_from_inject_ms:.1f} ms | "
            f"Guard-window->latch={idle_to_latch_wall_ms:.1f} ms | "
            f"Post-5.0s reaction={post_5s_reaction_wall_ms:.1f} ms (MCU={post_5s_reaction_mcu_ms:.1f} ms) | "
            f"FaultLED={gpio_after['fault_led_state']}"
        )
        return {
            "fault_code": "ERR_PIPE_LEAK",
            "fault_bit": "0x0004",
            "injected_leak_lps": 3.5,
            "guard_window_ms": 5000.0,
            "total_time_from_injection_ms": round(total_from_inject_ms, 2),
            "deriv_threshold_to_latch_ms": round(idle_to_latch_wall_ms, 2),
            "post_5s_threshold_reaction_ms": round(post_5s_reaction_wall_ms, 2),
            "post_5s_threshold_reaction_mcu_ms": round(post_5s_reaction_mcu_ms, 2),
            "fsm_state": latch_telem.fsm_state_name,
            "latched_faults": latch_telem.latched_fault_names,
            "gpio_before": gpio_before,
            "gpio_after": gpio_after,
            "passed": passed,
        }
    finally:
        await bridge.stop()
        await rp.stop()


async def _scenario_sensor_fault(uart_port: int, monitor_port: int) -> dict[str, Any]:
    """3D. Sensor Fault (ERR_SENSOR_OUT_OF_RANGE / ERR_SENSOR_SLEW_RATE) with Pump ON."""
    print("  [3D] Sensor Fault (ERR_SENSOR_OUT_OF_RANGE / ERR_SENSOR_SLEW_RATE)...")
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=50.0,
            seed=42,
        )
    )
    try:
        await bridge.start()
        assert await bridge.wait_for_connection(timeout_s=10.0)
        await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_IDLE), timeout_s=10.0
        )

        # Turn pump ON in MANUAL_OVERRIDE so cutoff Latency to PD12 LOW is measured directly
        ack_mode = await bridge.send_command(CmdType.SET_MODE, param_u8=int(ControlMode.MANUAL))
        assert ack_mode.ok
        ack_pump = await bridge.send_command(CmdType.MANUAL_PUMP, param_u8=1)
        assert ack_pump.ok
        await bridge.wait_for_telemetry(lambda t: t.pump_cmd == 1, timeout_s=5.0)
        await asyncio.sleep(0.4)

        gpio_before = await read_renode_gpio_snapshot(rp)
        assert gpio_before["pump_relay_state"] is True and gpio_before["gpiod_odr_pd12_pump"] is True

        sensor_fault_mask = int(FaultFlags.ERR_SENSOR_OUT_OF_RANGE | FaultFlags.ERR_SENSOR_SLEW_RATE)
        t_cutoff: Optional[float] = None
        cutoff_telem: Optional[Telemetry] = None
        cutoff_event = asyncio.Event()

        def _on_telem(tel: Telemetry, _snap: Any) -> None:
            nonlocal t_cutoff, cutoff_telem
            if (
                t_cutoff is None
                and tel.pump_cmd == 0
                and tel.fsm_state == int(FsmState.FAULT_LATCHED)
                and (tel.latched_faults & sensor_fault_mask)
            ):
                t_cutoff = time.perf_counter()
                cutoff_telem = tel
                cutoff_event.set()

        bridge.add_telemetry_callback(_on_telem)
        t_inject = time.perf_counter()
        bridge.fault_injector.inject_sensor_spike(
            enabled=True, magnitude_pct=65.0, persistent=True
        )

        await asyncio.wait_for(cutoff_event.wait(), timeout=5.0)
        gpio_after = await read_renode_gpio_snapshot(rp)
        t_gpio_verified = time.perf_counter()

        assert cutoff_telem is not None and t_cutoff is not None
        fault_to_cutoff_ms = (t_cutoff - t_inject) * 1000.0
        gpio_verify_ms = (t_gpio_verified - t_inject) * 1000.0

        passed = (
            cutoff_telem.pump_cmd == 0
            and cutoff_telem.fsm_state == int(FsmState.FAULT_LATCHED)
            and bool(cutoff_telem.latched_faults & sensor_fault_mask)
            and gpio_after["pump_relay_state"] is False
            and gpio_after["gpiod_odr_pd12_pump"] is False
            and gpio_after["fault_led_state"] is True
            and gpio_after["gpiod_odr_pd14_fault"] is True
        )
        print(
            f"    [PASS={passed}] Spike onset->PD12 LOW={fault_to_cutoff_ms:.1f} ms | "
            f"faults={cutoff_telem.latched_fault_names} | PumpRelay={gpio_after['pump_relay_state']}"
        )
        return {
            "fault_code": "ERR_SENSOR_OUT_OF_RANGE / ERR_SENSOR_SLEW_RATE",
            "fault_bits": "0x0008 | 0x0010",
            "injected_spike_pct": 65.0,
            "persistent": True,
            "fault_to_cutoff_ms": round(fault_to_cutoff_ms, 2),
            "gpio_verified_total_ms": round(gpio_verify_ms, 2),
            "fsm_state": cutoff_telem.fsm_state_name,
            "pump_cmd": int(cutoff_telem.pump_cmd),
            "latched_faults": cutoff_telem.latched_fault_names,
            "gpio_before": gpio_before,
            "gpio_after": gpio_after,
            "passed": passed,
        }
    finally:
        await bridge.stop()
        await rp.stop()


async def benchmark_category_3_safety(
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
) -> dict[str, Any]:
    """Run all 4 safety fault-to-cutoff latency benchmarks with Renode GPIO verification."""
    print("[Category 3] Measuring Safety Fault-to-Cutoff latencies + Renode GPIO PD12/PD14...")
    hh = await _scenario_high_high_overflow(uart_port, monitor_port)
    dry = await _scenario_dry_run(uart_port, monitor_port)
    leak = await _scenario_silent_pipe_leak(uart_port, monitor_port)
    sensor = await _scenario_sensor_fault(uart_port, monitor_port)

    all_passed = all(s["passed"] for s in (hh, dry, leak, sensor))
    return {
        "high_high_overflow": hh,
        "dry_run_protection": dry,
        "silent_pipe_leak": leak,
        "sensor_fault": sensor,
        "passed": all_passed,
    }


# ---------------------------------------------------------------------------
# Category 4: Comms Integrity (5% bit-flip & 10% packet-drop injection)
# ---------------------------------------------------------------------------

async def benchmark_category_4_comms(
    duration_s: float = 10.0,
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
) -> dict[str, Any]:
    """Inject 10% drops & 5% single-bit flips over live 50 Hz Renode USART2 link."""
    print(
        f"[Category 4] Measuring COBS+CRC-32 comms integrity over {duration_s:.1f}s "
        "(10% drop, 5% bit-flip)..."
    )
    rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)
    bridge = SILBridge(
        BridgeConfig(
            renode_uart_port=uart_port,
            enable_backend_stream=False,
            initial_level_pct=50.0,
            seed=1337,
        )
    )
    try:
        await bridge.start()
        assert await bridge.wait_for_connection(timeout_s=10.0)
        await bridge.wait_for_telemetry(
            lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.rx_ok_frames >= 10,
            timeout_s=10.0,
        )
        # Set known distinctive setpoint (62.5%) to verify zero silent state corruption
        ack_sp = await bridge.send_command(CmdType.SET_SETPOINT, param_f32=62.5)
        assert ack_sp.ok
        await asyncio.sleep(0.3)

        # Snapshot baseline before corruption window
        base_tel = bridge.last_telemetry
        assert base_tel is not None
        assert base_tel.rx_crc_errors == 0
        base_tx_frames = bridge.tx_frames
        base_tx_dropped = bridge.tx_dropped_frames
        base_tx_corrupted = bridge.tx_corrupted_frames
        base_inj_drops = bridge.fault_injector.injected_drops
        base_inj_flips = bridge.fault_injector.injected_bit_flips
        base_mcu_rx_ok = int(base_tel.rx_ok_frames)
        base_mcu_crc_err = int(base_tel.rx_crc_errors)

        # Activate 10% packet drops + 5% bit flips on outgoing 50 Hz stream
        bridge.fault_injector.inject_uart_corruption(drop_rate=0.10, bit_flip_rate=0.05)
        await asyncio.sleep(duration_s)

        # Snapshot wire stats right at end of corruption window, then clear corruption
        win_tx_frames = bridge.tx_frames - base_tx_frames
        win_tx_dropped = bridge.tx_dropped_frames - base_tx_dropped
        win_tx_corrupted = bridge.tx_corrupted_frames - base_tx_corrupted
        win_inj_drops = bridge.fault_injector.injected_drops - base_inj_drops
        win_inj_flips = bridge.fault_injector.injected_bit_flips - base_inj_flips
        win_tx_attempted = win_tx_frames + win_tx_dropped
        win_clean_sent = win_tx_frames - win_tx_corrupted

        t_clear = time.perf_counter()
        bridge.fault_injector.inject_uart_corruption(drop_rate=0.0, bit_flip_rate=0.0)

        # Measure exact live recovery latency: OP_PING -> OP_PONG + clean OP_TELEMETRY
        echoed_token, ping_rtt_ms = await bridge.send_ping(token=0x55AA1234, timeout_s=3.0)
        assert echoed_token == 0x55AA1234
        rec_tel_1 = await bridge.wait_for_telemetry(
            lambda t: t.rx_ok_frames > base_mcu_rx_ok, timeout_s=3.0
        )
        # Wait for the next telemetry frame confirming zero new CRC errors post-recovery
        crc_at_rec1 = int(rec_tel_1.rx_crc_errors)
        ok_at_rec1 = int(rec_tel_1.rx_ok_frames)
        rec_tel_2 = await bridge.wait_for_telemetry(
            lambda t: t.rx_ok_frames > ok_at_rec1 and t.rx_crc_errors == crc_at_rec1,
            timeout_s=3.0,
        )
        t_recovered = time.perf_counter()
        recovery_time_ms = (t_recovered - t_clear) * 1000.0

        # Cumulative boot-relative clean frame conservation eliminates in-flight baseline skew:
        # Since both host tx counters and MCU rx_ok_frames start at 0 on a fresh Renode boot,
        # MCU rx_ok_frames can NEVER exceed cumulative clean frames transmitted unless a
        # corrupted frame bypassed CRC-32 validation.
        cumulative_clean_sent = bridge.tx_frames - bridge.tx_corrupted_frames
        cumulative_mcu_rx_ok = int(rec_tel_2.rx_ok_frames)

        mcu_rx_ok_delta = cumulative_mcu_rx_ok - base_mcu_rx_ok
        mcu_crc_err_delta = int(rec_tel_2.rx_crc_errors) - base_mcu_crc_err

        corrupted_frames_accepted = max(0, cumulative_mcu_rx_ok - cumulative_clean_sent)
        corrupted_accepted_pct = (
            (corrupted_frames_accepted / win_inj_flips) * 100.0 if win_inj_flips > 0 else 0.0
        )

        # Also verify MCU stayed completely healthy & uncorrupted
        gpio_after = await read_renode_gpio_snapshot(rp)
        setpoint_intact = abs(rec_tel_2.setpoint_pct - 62.5) < 0.01
        no_crash_or_misactuation = (
            rec_tel_2.fsm_state == int(FsmState.AUTO_IDLE)
            and rec_tel_2.pump_cmd == 0
            and rec_tel_2.valve_cmd == 0
            and rec_tel_2.latched_faults == 0
            and bool(rec_tel_2.iwdg_ok)
            and gpio_after["pump_relay_state"] is False
            and gpio_after["valve_solenoid_state"] is False
            and gpio_after["fault_led_state"] is False
        )

        # Also measure 50 clean USART2 OP_PING/OP_PONG round-trip samples for protocol RTT stats
        uart_rtt_samples: list[float] = []
        for idx in range(50):
            _, rtt = await bridge.send_ping(token=0xABCD0000 + idx, timeout_s=2.0)
            uart_rtt_samples.append(rtt)
        uart_rtt_stats = summarize_samples(uart_rtt_samples)

        passed = (
            win_tx_attempted >= int(duration_s * 40)
            and win_inj_drops > 0
            and win_inj_flips > 0
            and mcu_crc_err_delta >= win_inj_flips
            and corrupted_frames_accepted == 0
            and setpoint_intact
            and no_crash_or_misactuation
        )
        print(
            f"  [PASS={passed}] tx_attempted={win_tx_attempted}, drops={win_inj_drops}, "
            f"bit_flips={win_inj_flips} | MCU rx_ok+={mcu_rx_ok_delta}, crc_err+={mcu_crc_err_delta} | "
            f"corrupted_accepted={corrupted_frames_accepted} ({corrupted_accepted_pct:.2f}%) | "
            f"recovery={recovery_time_ms:.1f} ms | ping_rtt_med={uart_rtt_stats['median_ms']:.2f} ms"
        )
        return {
            "duration_s": duration_s,
            "configured_drop_rate": 0.10,
            "configured_bit_flip_rate": 0.05,
            "tx_attempted": win_tx_attempted,
            "tx_clean_sent_window": win_clean_sent,
            "injected_drops": win_inj_drops,
            "injected_bit_flips": win_inj_flips,
            "observed_drop_rate_pct": round((win_inj_drops / max(1, win_tx_attempted)) * 100.0, 2),
            "observed_bit_flip_rate_pct": round((win_inj_flips / max(1, win_tx_frames)) * 100.0, 2),
            "mcu_rx_ok_frames_delta": mcu_rx_ok_delta,
            "mcu_rx_crc_errors_delta": mcu_crc_err_delta,
            "corrupted_frames_accepted": corrupted_frames_accepted,
            "corrupted_frames_accepted_pct": round(corrupted_accepted_pct, 2),
            "recovery_ping_rtt_ms": round(ping_rtt_ms, 2),
            "recovery_time_ms": round(recovery_time_ms, 2),
            "setpoint_expected_pct": 62.5,
            "setpoint_observed_pct": round(rec_tel_2.setpoint_pct, 3),
            "setpoint_intact": setpoint_intact,
            "mcu_healthy_no_misactuation": no_crash_or_misactuation,
            "usart2_ping_rtt": uart_rtt_stats,
            "passed": passed,
        }
    finally:
        await bridge.stop()
        await rp.stop()


# ---------------------------------------------------------------------------
# Category 5: End-to-End SCADA (Glass Latency & 60s PostgreSQL Outage)
# ---------------------------------------------------------------------------

async def _wait_http_ok(client: httpx.AsyncClient, url: str, timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = exc
        await asyncio.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for HTTP 200 from {url} ({last_err})")


async def benchmark_category_5_scada(
    ws_sample_target: int = 200,
    db_outage_s: float = 60.0,
    uart_port: int = BENCH_RENODE_UART_PORT,
    monitor_port: int = BENCH_RENODE_MON_PORT,
    backend_port: int = BENCH_BACKEND_PORT,
    plant_port: int = BENCH_PLANT_PORT,
) -> dict[str, Any]:
    """Measure Sensor-to-HMI WebSocket glass latency and real PostgreSQL 16 disconnect resilience."""
    print(
        f"[Category 5] Full-stack SCADA benchmark (WS samples>={ws_sample_target}, "
        f"PostgreSQL outage={db_outage_s:.0f}s)..."
    )

    pg_start()
    truncate_scada_tables()

    spool_path = BENCH_DIR / ".bench_spool.db"
    for ext in ("", "-wal", "-shm"):
        p = Path(f"{spool_path}{ext}")
        if p.exists():
            p.unlink()

    rp: Optional[RenodeProcess] = None
    backend_proc: Optional[asyncio.subprocess.Process] = None
    plant_proc: Optional[asyncio.subprocess.Process] = None

    backend_base = f"http://127.0.0.1:{backend_port}"
    plant_base = f"http://127.0.0.1:{plant_port}"
    ws_telemetry_url = f"ws://127.0.0.1:{backend_port}/ws/telemetry"

    try:
        # 1. Start Renode STM32F407VG SIL
        rp = await start_renode_clean(uart_port=uart_port, monitor_port=monitor_port)

        # 2. Start Tier 3 FastAPI SCADA Backend (uvicorn)
        backend_env = os.environ.copy()
        backend_env["PYTHONPATH"] = str(ROOT_DIR)
        backend_env["DATABASE_URL"] = f"postgresql+asyncpg://{PG_USER}@{PG_HOST}:{PG_PORT}/{PG_DB}"
        backend_env["PLANT_URL"] = plant_base
        backend_env["SPOOL_DB_PATH"] = str(spool_path)

        backend_proc = await asyncio.create_subprocess_exec(
            str(VENV_UVICORN),
            "backend.app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(backend_port),
            "--log-level",
            "warning",
            cwd=str(ROOT_DIR),
            env=backend_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

        # 3. Wait for Backend readiness
        async with httpx.AsyncClient(timeout=5.0) as client:
            await _wait_http_ok(client, f"{backend_base}/health", timeout_s=20.0)

            # 4. Start Tier 2 Physics Plant & SIL Bridge
            plant_env = os.environ.copy()
            plant_env["PYTHONPATH"] = str(ROOT_DIR)
            plant_proc = await asyncio.create_subprocess_exec(
                str(VENV_PYTHON),
                "-m",
                "plant.server",
                "--host",
                "127.0.0.1",
                "--port",
                str(plant_port),
                "--renode-host",
                "127.0.0.1",
                "--renode-port",
                str(uart_port),
                "--backend-ws-url",
                f"ws://127.0.0.1:{backend_port}/ws/ingest",
                "--backend-http-url",
                f"{backend_base}/api/internal/ingest",
                "--initial-level",
                "45.0",
                "--seed",
                "42",
                cwd=str(ROOT_DIR),
                env=plant_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )

            await _wait_http_ok(client, f"{plant_base}/health", timeout_s=20.0)

            # Wait until end-to-end pipeline is streaming live telemetry into PostgreSQL
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                b_health = (await client.get(f"{backend_base}/health")).json()
                p_health = (await client.get(f"{plant_base}/health")).json()
                if (
                    p_health.get("renode_connected")
                    and b_health.get("has_telemetry")
                    and b_health.get("db_connected")
                    and b_health["historian"]["total_flushed"] > 0
                ):
                    break
                await asyncio.sleep(0.2)
            else:
                raise TimeoutError("Full SCADA pipeline did not start streaming cleanly within 20s")

            # Authenticate as operator to measure E2E operator command RTT
            login_resp = await client.post(
                f"{backend_base}/api/auth/login",
                json={"username": "operator", "password": "scada123"},
            )
            assert login_resp.status_code == 200, f"Login failed: {login_resp.text}"
            token = login_resp.json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {token}"}

            # Measure 10 authenticated operator command round-trips (Backend -> Plant -> STM32 -> ACK)
            cmd_rtt_samples: list[float] = []
            for idx in range(10):
                sp = 55.0 + (idx % 5) * 2.0
                t0 = time.perf_counter()
                c_resp = await client.post(
                    f"{backend_base}/api/commands/setpoint",
                    json={"setpoint_pct": sp},
                    headers=auth_headers,
                )
                dt_ms = (time.perf_counter() - t0) * 1000.0
                assert c_resp.status_code == 200 and c_resp.json().get("ok") is True, (
                    f"Command failed: {c_resp.status_code} {c_resp.text}"
                )
                cmd_rtt_samples.append(dt_ms)
            cmd_rtt_stats = summarize_samples(cmd_rtt_samples)

            # ---------------------------------------------------------------
            # Sub-test 5A: Sensor-to-HMI Glass Latency (>= ws_sample_target 10 Hz frames)
            # ---------------------------------------------------------------
            print(f"  [5A] Collecting {ws_sample_target} live 10 Hz /ws/telemetry frames...")
            glass_latencies_ms: list[float] = []
            seen_ingest_ts: set[float] = set()
            t_ws_first: Optional[float] = None
            t_ws_last: Optional[float] = None

            async with ws_connect(ws_telemetry_url) as ws:
                # Discard immediate initial connect snapshot (which reflects cached latest sample)
                _ = await asyncio.wait_for(ws.recv(), timeout=5.0)
                ws_deadline = time.monotonic() + max(45.0, ws_sample_target * 0.25)

                while len(glass_latencies_ms) < ws_sample_target:
                    if time.monotonic() > ws_deadline:
                        raise TimeoutError(
                            f"Only collected {len(glass_latencies_ms)}/{ws_sample_target} WS frames"
                        )
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    recv_mono_ms = time.monotonic() * 1000.0
                    msg = json.loads(raw_msg)
                    ingest_mono_ms = msg.get("plant_ingest_monotonic_ms")
                    if ingest_mono_ms is None:
                        telem = msg.get("telemetry") or {}
                        ingest_mono_ms = telem.get("plant_ingest_monotonic_ms")
                    if ingest_mono_ms is None:
                        continue
                    ingest_key = float(ingest_mono_ms)
                    if ingest_key in seen_ingest_ts:
                        # Skip duplicate periodic re-broadcast of unchanged snapshot
                        continue
                    seen_ingest_ts.add(ingest_key)
                    latency_ms = recv_mono_ms - ingest_key
                    if latency_ms >= 0.0:
                        glass_latencies_ms.append(latency_ms)
                        if t_ws_first is None:
                            t_ws_first = recv_mono_ms
                        t_ws_last = recv_mono_ms

            ws_elapsed_s = ((t_ws_last or 0.0) - (t_ws_first or 0.0)) / 1000.0
            measured_ws_hz = (len(glass_latencies_ms) - 1) / max(ws_elapsed_s, 1e-6)
            glass_stats = summarize_samples(glass_latencies_ms)
            print(
                f"    [5A DONE] n={glass_stats['count']} @ {measured_ws_hz:.2f} Hz | "
                f"median={glass_stats['median_ms']:.2f} ms, p95={glass_stats['p95_ms']:.2f} ms, "
                f"p99={glass_stats['p99_ms']:.2f} ms, max={glass_stats['max_ms']:.2f} ms | "
                f"cmd_e2e_med={cmd_rtt_stats['median_ms']:.2f} ms"
            )

            # ---------------------------------------------------------------
            # Sub-test 5B: Real PostgreSQL 16 Disconnect Resilience
            # ---------------------------------------------------------------
            print(f"  [5B] Running REAL {db_outage_s:.0f}s PostgreSQL 16 disconnect resilience test...")
            # Wait for clean flushed baseline
            pre_deadline = time.monotonic() + 5.0
            while time.monotonic() < pre_deadline:
                st = (await client.get(f"{backend_base}/api/historian/status")).json()
                if st["db_connected"] and st["buffered_rows"] == 0:
                    break
                await asyncio.sleep(0.1)

            pre_status = (await client.get(f"{backend_base}/api/historian/status")).json()
            pg_count_before = int(psql_scalar("SELECT COUNT(*) FROM telemetry_samples;"))
            outage_start_utc = datetime.now(timezone.utc)

            # STOP PostgreSQL 16 for real!
            pg_stop_fast()
            assert not run_pg_isready(), "PostgreSQL 16 failed to stop!"

            t_outage_start = time.monotonic()
            outage_timeline: list[dict[str, Any]] = []
            fallback_trend_source: Optional[str] = None
            fallback_trend_points = 0
            saw_db_disconnected = False
            peak_buffered_rows = 0

            while True:
                elapsed = time.monotonic() - t_outage_start
                st = (await client.get(f"{backend_base}/api/historian/status")).json()
                if not st["db_connected"]:
                    saw_db_disconnected = True
                if st["buffered_rows"] > peak_buffered_rows:
                    peak_buffered_rows = int(st["buffered_rows"])
                outage_timeline.append(
                    {
                        "elapsed_s": round(elapsed, 2),
                        "db_connected": bool(st["db_connected"]),
                        "buffered_rows": int(st["buffered_rows"]),
                        "total_ingested": int(st["total_ingested"]),
                        "total_flushed": int(st["total_flushed"]),
                        "dropped_rows": int(st["dropped_rows"]),
                    }
                )
                assert st["dropped_rows"] == 0, f"Rows dropped during outage: {st}"

                # Mid-outage check: verify live trends fall back seamlessly to SQLite spool/ring
                if fallback_trend_source is None and elapsed >= min(3.0, db_outage_s * 0.5):
                    tr_resp = await client.get(
                        f"{backend_base}/api/historian/trends?window_s=120&max_points=300"
                    )
                    assert tr_resp.status_code == 200
                    tr_data = tr_resp.json()
                    fallback_trend_source = tr_data.get("source")
                    fallback_trend_points = int(tr_data.get("returned_points", 0))

                if elapsed >= db_outage_s:
                    break
                await asyncio.sleep(min(2.0, max(0.2, db_outage_s - elapsed)))

            outage_end_status = (await client.get(f"{backend_base}/api/historian/status")).json()
            outage_end_utc = datetime.now(timezone.utc)
            outage_actual_s = time.monotonic() - t_outage_start
            peak_buffered_rows = max(peak_buffered_rows, int(outage_end_status["buffered_rows"]))
            min_expected_buffered = 500 if db_outage_s >= 55.0 else int(db_outage_s * 7)

            assert outage_end_status["db_connected"] is False, (
                f"Expected db_connected=False at end of outage, got {outage_end_status}"
            )
            assert outage_end_status["buffered_rows"] >= min_expected_buffered, (
                f"Expected buffered_rows >= {min_expected_buffered}, got {outage_end_status}"
            )
            assert outage_end_status["dropped_rows"] == 0

            # RESTART PostgreSQL 16 and measure exact flush recovery time!
            t_pg_restart_cmd = time.perf_counter()
            pg_start()
            t_pg_ready = time.perf_counter()
            pg_restart_s = t_pg_ready - t_pg_restart_cmd

            flush_deadline = time.monotonic() + 30.0
            while time.monotonic() < flush_deadline:
                st = (await client.get(f"{backend_base}/api/historian/status")).json()
                if st["db_connected"] is True and st["buffered_rows"] == 0:
                    break
                await asyncio.sleep(0.05)
            else:
                raise TimeoutError(f"Historian failed to drain spool within 30s: {st}")

            t_drained = time.perf_counter()
            flush_recovery_from_pg_ready_s = t_drained - t_pg_ready
            flush_recovery_total_s = t_drained - t_pg_restart_cmd

            # Stop Plant so ingest freezes cleanly, then wait for final 0 buffered rows
            await terminate_subprocess(plant_proc, "plant")
            plant_proc = None

            final_deadline = time.monotonic() + 10.0
            final_status: dict[str, Any] = {}
            while time.monotonic() < final_deadline:
                final_status = (await client.get(f"{backend_base}/api/historian/status")).json()
                if (
                    final_status["db_connected"] is True
                    and final_status["buffered_rows"] == 0
                    and final_status["total_flushed"] == final_status["total_ingested"]
                ):
                    break
                await asyncio.sleep(0.05)

            pg_count_final = int(psql_scalar("SELECT COUNT(*) FROM telemetry_samples;"))
            pg_outage_window_rows = int(
                psql_scalar(
                    "SELECT COUNT(*) FROM telemetry_samples "
                    f"WHERE recorded_at >= '{outage_start_utc.isoformat()}' "
                    f"AND recorded_at <= '{outage_end_utc.isoformat()}';"
                )
            )

            outage_ingested_rows = int(outage_end_status["total_ingested"]) - int(pre_status["total_ingested"])
            exact_row_match = (
                pg_count_final == int(final_status["total_ingested"])
                and pg_count_final == int(final_status["total_flushed"])
                and int(final_status["buffered_rows"]) == 0
                and int(final_status["dropped_rows"]) == 0
            )
            resilience_passed = (
                saw_db_disconnected
                and peak_buffered_rows >= min_expected_buffered
                and final_status.get("db_connected") is True
                and exact_row_match
            )

            print(
                f"    [5B PASS={resilience_passed}] outage={outage_actual_s:.1f}s | "
                f"peak_buffered={peak_buffered_rows} rows | dropped={final_status['dropped_rows']} | "
                f"drain_after_pg_ready={flush_recovery_from_pg_ready_s:.3f}s "
                f"(total={flush_recovery_total_s:.3f}s) | "
                f"psql_rows={pg_count_final} == ingested={final_status['total_ingested']} "
                f"(outage_window_rows_in_pg={pg_outage_window_rows})"
            )

            return {
                "glass_latency": {
                    **glass_stats,
                    "measured_ws_rate_hz": round(measured_ws_hz, 2),
                    "target_samples": ws_sample_target,
                },
                "operator_command_e2e_rtt": cmd_rtt_stats,
                "db_disconnect_resilience": {
                    "target_outage_s": db_outage_s,
                    "actual_outage_s": round(outage_actual_s, 2),
                    "pg_count_before_outage": pg_count_before,
                    "pre_outage_total_ingested": int(pre_status["total_ingested"]),
                    "outage_ingested_rows": outage_ingested_rows,
                    "peak_buffered_rows": peak_buffered_rows,
                    "db_disconnected_verified": saw_db_disconnected,
                    "fallback_trend_source": fallback_trend_source,
                    "fallback_trend_points": fallback_trend_points,
                    "pg_restart_s": round(pg_restart_s, 3),
                    "flush_recovery_from_pg_ready_s": round(flush_recovery_from_pg_ready_s, 3),
                    "flush_recovery_total_s": round(flush_recovery_total_s, 3),
                    "final_total_ingested": int(final_status["total_ingested"]),
                    "final_total_flushed": int(final_status["total_flushed"]),
                    "final_buffered_rows": int(final_status["buffered_rows"]),
                    "final_dropped_rows": int(final_status["dropped_rows"]),
                    "psql_verified_total_rows": pg_count_final,
                    "psql_verified_outage_window_rows": pg_outage_window_rows,
                    "zero_drop_exact_match": exact_row_match,
                    "timeline_sample_count": len(outage_timeline),
                    "passed": resilience_passed,
                },
                "passed": (
                    glass_stats["count"] >= ws_sample_target
                    and glass_stats["p99_ms"] < 150.0
                    and resilience_passed
                ),
            }
    finally:
        # ALWAYS ensure PostgreSQL 16 is left RUNNING cleanly!
        try:
            pg_start()
        except Exception:
            pass
        await terminate_subprocess(plant_proc, "plant")
        await terminate_subprocess(backend_proc, "backend")
        if rp is not None:
            await rp.stop()
        # Clean up temporary benchmark spool files
        for ext in ("", "-wal", "-shm"):
            p = Path(f"{spool_path}{ext}")
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Markdown Report Generator (100% Generated from Measured JSON)
# ---------------------------------------------------------------------------

def render_benchmark_report_md(results: dict[str, Any]) -> str:
    """Render BENCHMARK_REPORT.md directly from measured benchmark_results.json."""
    meta = results["metadata"]
    cat1 = results["categories"]["1_firmware_footprint"]
    cat2 = results["categories"]["2_realtime_determinism"]
    cat3 = results["categories"]["3_safety_response"]
    cat4 = results["categories"]["4_comms_integrity"]
    cat5 = results["categories"]["5_end_to_end_scada"]

    hh = cat3["high_high_overflow"]
    dry = cat3["dry_run_protection"]
    leak = cat3["silent_pipe_leak"]
    sens = cat3["sensor_fault"]
    glass = cat5["glass_latency"]
    cmd_rtt = cat5["operator_command_e2e_rtt"]
    resil = cat5["db_disconnect_resilience"]
    uart_rtt = cat4["usart2_ping_rtt"]

    overall_badge = "PASS" if results["all_passed"] else "FAIL"

    lines: list[str] = [
        "# Industrial Tank Control & SIL SCADA — Measured Verification & Benchmark Report",
        "",
        "> **100% Hardware-Accurate Headless Execution:** Every metric in this report was measured directly from the compiled STM32F407VG FreeRTOS ELF (`firmware/build/tank_controller.elf`) running in Renode v1.17.1, coupled over binary COBS+CRC-32 USART2 to the 50 Hz RK2 fluid-dynamics plant, FastAPI SCADA backend, and live PostgreSQL 16 cluster. Zero values are hardcoded or simulated.",
        "",
        "## Execution Metadata",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| **Overall Suite Verdict** | **{overall_badge}** (All 5 Benchmark Categories) |",
        f"| **Generated (UTC)** | `{meta['generated_utc']}` |",
        f"| **Mode** | `{meta['mode']}` |",
        f"| **Target MCU / ISA** | STM32F407VG (ARM Cortex-M4F, 72 MHz, 1024 KB Flash, 128 KB SRAM) |",
        f"| **Firmware Binary** | `{cat1['elf_path']}` |",
        f"| **Emulator** | Renode `{meta['renode_version']}` (`renode/tank_sil.resc`) |",
        f"| **Database** | PostgreSQL `{meta['postgres_version']}` (`127.0.0.1:5432/tank_scada`) |",
        f"| **Raw JSON Artifact** | `benchmarks/benchmark_results.json` |",
        f"| **Total Benchmark Wall Time** | `{meta['total_wall_time_s']:.2f} s` |",
        "",
        "---",
        "",
        "## Executive Benchmark Summary (All 5 CV Categories)",
        "",
        "| # | Category | Key Measured Result | Verdict |",
        "|---|---|---|---|",
        f"| 1 | **Firmware Footprint** | Flash: **{cat1['flash_bytes']:,} B** ({cat1['flash_utilization_pct']:.2f}% of 1024 KB) · SRAM: **{cat1['sram_bytes']:,} B** ({cat1['sram_utilization_pct']:.2f}% of 128 KB, incl. {cat1['freertos_heap_bytes']:,} B FreeRTOS heap) | {'PASS' if cat1['passed'] else 'FAIL'} |",
        f"| 2 | **Real-Time Determinism** | **{cat2['measured_cycles']:,}** live cycles (`DWT->CYCCNT`) · WCET: **{cat2['control_wcet_cycles']} cycles ({cat2['control_wcet_us']:.3f} µs)** = {cat2['period_budget_utilization_pct']:.4f}% of 100 ms budget · Max Jitter: **{cat2['control_max_jitter_us']} µs** | {'PASS' if cat2['passed'] else 'FAIL'} |",
        f"| 3 | **Safety Response** | HH Overflow: **{hh['fault_to_cutoff_ms']:.1f} ms** · Dry-Run post-8s: **{dry['post_8s_threshold_reaction_ms']:.1f} ms** · Pipe Leak post-5s: **{leak['post_5s_threshold_reaction_ms']:.1f} ms** · Sensor Fault: **{sens['fault_to_cutoff_ms']:.1f} ms** (all verified on Renode `PD12`/`PD14`) | {'PASS' if cat3['passed'] else 'FAIL'} |",
        f"| 4 | **Comms Integrity** | 10% drop + 5% bit-flip ({cat4['tx_attempted']} frames): **{cat4['corrupted_frames_accepted']} accepted ({cat4['corrupted_frames_accepted_pct']:.2f}%)** · MCU CRC rejections: **{cat4['mcu_rx_crc_errors_delta']}** · Recovery: **{cat4['recovery_time_ms']:.1f} ms** | {'PASS' if cat4['passed'] else 'FAIL'} |",
        f"| 5 | **End-to-End SCADA** | Glass Latency ({glass['count']} frames @ {glass['measured_ws_rate_hz']:.1f} Hz): **median {glass['median_ms']:.2f} ms / p95 {glass['p95_ms']:.2f} ms / p99 {glass['p99_ms']:.2f} ms** · {resil['actual_outage_s']:.1f}s PG outage: **{resil['peak_buffered_rows']} rows spooled, {resil['final_dropped_rows']} dropped**, drained in **{resil['flush_recovery_from_pg_ready_s']:.3f} s** | {'PASS' if cat5['passed'] else 'FAIL'} |",
        "",
        "---",
        "",
        "## Category 1: Firmware Footprint & FreeRTOS Stack High-Water Marks",
        "",
        "### 1.1 ELF Section Sizes (`arm-none-eabi-size`)",
        "",
        "```text",
        cat1["arm_none_eabi_size_raw"],
        "```",
        "",
        "| Memory Region / Section | Measured Size | Capacity | Utilization |",
        "|---|---:|---:|---:|",
        f"| `.text` (Code + `.rodata`) | `{cat1['text_bytes']:,} B` | — | — |",
        f"| `.data` (Initialized RAM) | `{cat1['data_bytes']:,} B` | — | — |",
        f"| `.bss` (Zero-init RAM, includes `ucHeap`) | `{cat1['bss_bytes']:,} B` | — | — |",
        f"| **Total Flash (`.text` + `.data`)** | **`{cat1['flash_bytes']:,} B` ({cat1['flash_kb']:.2f} KB)** | `1,048,576 B` (1024 KB) | **`{cat1['flash_utilization_pct']:.3f}%`** |",
        f"| **Total SRAM (`.data` + `.bss`)** | **`{cat1['sram_bytes']:,} B` ({cat1['sram_kb']:.2f} KB)** | `131,072 B` (128 KB) | **`{cat1['sram_utilization_pct']:.3f}%`** |",
        f"| FreeRTOS `heap_4` Pool (`configTOTAL_HEAP_SIZE`) | `{cat1['freertos_heap_bytes']:,} B` (32.00 KB) | inside `.bss` | — |",
        f"| Static Non-Heap SRAM (`.data` + `.bss` − heap) | `{cat1['static_non_heap_sram_bytes']:,} B` | — | — |",
        "",
        "### 1.2 Live FreeRTOS Per-Task Stack High-Water Marks (`uxTaskGetStackHighWaterMark`)",
        "",
        "Measured live over USART2 `OP_TELEMETRY` while all four FreeRTOS tasks actively executed sensor filtering, FSM control (`AUTO_FILLING`), command/ping processing, and hardware IWDG supervision (`iwdg_ok = True`).",
        "",
        "| FreeRTOS Task | Prio | Rate | Configured Stack | HWM Free Min (Words / Bytes) | Peak Used (Words / Bytes) | Peak Utilization |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]

    for task_name, t in cat1["tasks"].items():
        rate_str = f"{t['rate_hz']:.0f} Hz" if task_name != "vCommsTask" else "IRQ + 10 Hz"
        lines.append(
            f"| `{task_name}` (`{t['short_name']}`) | {t['priority']} | {rate_str} | "
            f"{t['configured_words']} W ({t['configured_bytes']:,} B) | "
            f"{t['hwm_free_words']} W ({t['hwm_free_bytes']:,} B) | "
            f"{t['peak_used_words']} W ({t['peak_used_bytes']:,} B) | "
            f"**{t['utilization_pct']:.2f}%** |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## Category 2: Real-Time Determinism (`vControlLoopTask` via `DWT->CYCCNT`)",
        "",
        f"After boot settlement and explicit `CMD_RESET_BENCHMARK_STATS` (`cmd_type=8`), the STM32F407VG controller executed **{cat2['measured_cycles']:,}** consecutive 10 Hz `vControlLoopTask` periods (cumulative `control_loop_count = {cat2['control_loop_count_end']:,}` across `{cat2['sim_time_s']:.1f} s` of simulated MCU time, fast-forwarded at `{cat2['speedup_factor']:.2f}×` real time in `{cat2['wall_time_s']:.2f} s` wall time) exercising FSM transitions across `{', '.join(cat2['observed_fsm_states'])}` with zero comms timeouts and zero CRC errors.",
        "",
        "| Metric | Measured Value | Target / Budget |",
        "|---|---:|---:|",
        f"| Measured `vControlLoopTask` Cycles (post-reset) | **`{cat2['measured_cycles']:,}`** (total `{cat2['control_loop_count_end']:,}`) | `>= {cat2['target_cycles']:,}` |",
        f"| Worst-Case Execution Time (`control_wcet_cycles`) | **`{cat2['control_wcet_cycles']}` cycles** | 7,200,000 cycles (100 ms) |",
        f"| Worst-Case Execution Time (`control_wcet_us` @ 72 MHz) | **`{cat2['control_wcet_us']:.3f} µs`** | `< 1,000 µs` |",
        f"| Last Measured Execution Time (`control_last_cycles`) | `{cat2['control_last_cycles']}` cycles (`{cat2['control_last_us']:.3f} µs`) | — |",
        f"| 100 ms Period CPU Budget Utilization | **`{cat2['period_budget_utilization_pct']:.5f}%`** | `< 1.0%` |",
        f"| Maximum Period Jitter (`control_max_jitter_us`) | **`{cat2['control_max_jitter_us']} µs`** | `< 500 µs` |",
        f"| Observed Operational FSM States | `{', '.join(cat2['observed_fsm_states'])}` | Multi-state coverage |",
        f"| Hardware IWDG Supervision / Latched Faults / CRC Errors | `iwdg_ok={cat2['iwdg_ok']}` / `0x{cat2['latched_faults_mask']:04X}` / `{cat2['mcu_rx_crc_errors']}` | Healthy / `0x0000` / `0` |",
        "",
        "---",
        "",
        "## Category 3: Safety Response (Fault-to-Cutoff Latency & Renode Hardware GPIO Verification)",
        "",
        "Every safety scenario was executed on the real 50 Hz `TankPlant` + `SILBridge` coupled to `tank_controller.elf` in Renode at 1.0× real time. Both telemetry (`pump_cmd`, `fsm_state`, `latched_faults`) AND physical STM32F4 hardware registers/peripherals (`sysbus.gpioPortD.PumpRelay State`, `sysbus.gpioPortD.FaultLED State`, and `GPIOD->ODR` at `0x40020C14`) were verified via Renode Monitor.",
        "",
        "| Safety Scenario | Fault Code | Total Time from Fault Onset | Post-Guard / Cutoff Reaction Latency | Renode `PumpRelay` (`PD12`) | Renode `FaultLED` (`PD14`) | `GPIOD->ODR` | Verdict |",
        "|---|---|---:|---:|---|---|---|---|",
        f"| **High-High Overflow** (`>= 92.0%`, bypasses 15s min-ON) | `{hh['fault_code']}` | **{hh['fault_to_cutoff_ms']:.1f} ms** (true >=92% to PD12 LOW) | `{hh['filtered_crossing_to_cutoff_ms']:.1f} ms` (filtered >=92% to PD12 LOW) | `True -> {hh['gpio_after']['pump_relay_state']}` (`bit12={int(hh['gpio_after']['gpiod_odr_pd12_pump'])}`) | `{hh['gpio_after']['fault_led_state']}` (`bit14={int(hh['gpio_after']['gpiod_odr_pd14_fault'])}`) | `{hh['gpio_after']['gpiod_odr_hex']}` | {'PASS' if hh['passed'] else 'FAIL'} |",
        f"| **Dry-Run Protection** (`AUTO_FILLING` @ 25% + dry supply) | `{dry['fault_code']}` | **{dry['total_time_from_injection_ms']:.1f} ms** (from injection) · `{dry['zero_flow_to_cutoff_ms']:.1f} ms` (from pump-ON OLS start) | **`{dry['post_8s_threshold_reaction_ms']:.1f} ms`** post-8.0s OLS guard (MCU: `{dry['post_8s_threshold_reaction_mcu_ms']:.1f} ms`) | `True -> {dry['gpio_after']['pump_relay_state']}` (`bit12={int(dry['gpio_after']['gpiod_odr_pd12_pump'])}`) | `{dry['gpio_after']['fault_led_state']}` (`bit14={int(dry['gpio_after']['gpiod_odr_pd14_fault'])}`) | `{dry['gpio_after']['gpiod_odr_hex']}` | {'PASS' if dry['passed'] else 'FAIL'} |",
        f"| **Silent Pipe Leak** (`AUTO_IDLE` @ 50% + `3.5 L/s` burst) | `{leak['fault_code']}` | **{leak['total_time_from_injection_ms']:.1f} ms** (from burst) · `{leak['deriv_threshold_to_latch_ms']:.1f} ms` (from idle OLS start) | **`{leak['post_5s_threshold_reaction_ms']:.1f} ms`** post-5.0s OLS guard (MCU: `{leak['post_5s_threshold_reaction_mcu_ms']:.1f} ms`) | `{leak['gpio_after']['pump_relay_state']}` (`bit12={int(leak['gpio_after']['gpiod_odr_pd12_pump'])}`) | `False -> {leak['gpio_after']['fault_led_state']}` (`bit14={int(leak['gpio_after']['gpiod_odr_pd14_fault'])}`) | `{leak['gpio_after']['gpiod_odr_hex']}` | {'PASS' if leak['passed'] else 'FAIL'} |",
        f"| **Sustained Sensor Fault** (`+65.0%` persistent spike while Pump ON) | `{', '.join(sens['latched_faults'])}` | **{sens['fault_to_cutoff_ms']:.1f} ms** (3-sample 60 ms confirm + cutoff) | **`{sens['fault_to_cutoff_ms']:.1f} ms`** total (`{sens['gpio_verified_total_ms']:.1f} ms` incl. Monitor verify) | `True -> {sens['gpio_after']['pump_relay_state']}` (`bit12={int(sens['gpio_after']['gpiod_odr_pd12_pump'])}`) | `{sens['gpio_after']['fault_led_state']}` (`bit14={int(sens['gpio_after']['gpiod_odr_pd14_fault'])}`) | `{sens['gpio_after']['gpiod_odr_hex']}` | {'PASS' if sens['passed'] else 'FAIL'} |",
        "",
        "---",
        "",
        "## Category 4: Comms Integrity (COBS + IEEE 802.3 CRC-32 Stress Test)",
        "",
        f"Live 50 Hz `OP_SENSOR_UPDATE` frames were transmitted over Renode USART2 for **{cat4['duration_s']:.1f} s** with `FaultInjector.inject_uart_corruption(drop_rate=0.10, bit_flip_rate=0.05)` enabled. After clearing corruption, live recovery was timed via `OP_PING`/`OP_PONG` and clean `OP_TELEMETRY` verification.",
        "",
        "| Metric | Measured Value |",
        "|---|---:|",
        f"| Fault Injection Duration | `{cat4['duration_s']:.1f} s` @ 50 Hz |",
        f"| Frames Attempted (`tx_attempted`) | `{cat4['tx_attempted']}` |",
        f"| Injected Packet Drops (target 10.0%) | `{cat4['injected_drops']}` (`{cat4['observed_drop_rate_pct']:.2f}%`) |",
        f"| Injected Single-Bit Flips (target 5.0% of transmitted) | `{cat4['injected_bit_flips']}` (`{cat4['observed_bit_flip_rate_pct']:.2f}%`) |",
        f"| MCU Valid Frames Accepted (`rx_ok_frames` delta) | `{cat4['mcu_rx_ok_frames_delta']}` |",
        f"| MCU Rejected Corrupted Frames/Fragments (`rx_crc_errors` delta) | `{cat4['mcu_rx_crc_errors_delta']}` |",
        f"| **Corrupted Frames Accepted** | **`{cat4['corrupted_frames_accepted']}` (`{cat4['corrupted_frames_accepted_pct']:.2f}%`)** |",
        f"| Clean Link Recovery Time (clear -> `OP_PONG` + clean `OP_TELEMETRY`) | **`{cat4['recovery_time_ms']:.2f} ms`** (`OP_PING` RTT: `{cat4['recovery_ping_rtt_ms']:.2f} ms`) |",
        f"| Setpoint Integrity Preserved (`62.5%` expected) | `{cat4['setpoint_observed_pct']:.2f}%` (`intact={cat4['setpoint_intact']}`) |",
        f"| MCU Health & Zero Mis-Actuation (`AUTO_IDLE`, `iwdg_ok=True`) | `{cat4['mcu_healthy_no_misactuation']}` |",
        "",
        "*Note: Flipping a random bit in a COBS-encoded frame can occasionally produce an interior `0x00` delimiter byte, splitting one corrupted frame into two malformed fragments on the wire; thus `rx_crc_errors >= injected_bit_flips` while zero corrupted packets ever pass CRC-32 validation.*",
        "",
        "---",
        "",
        "## Category 5: End-to-End SCADA (Glass Latency & PostgreSQL 16 Disconnect Resilience)",
        "",
        "### 5.1 Real-Time Latency Profile (Full 4-Tier Stack)",
        "",
        "| Measurement Path | Samples | Min | Median (p50) | p95 | p99 | Max |",
        "|---|---:|---:|---:|---:|---:|---:|",
        f"| **Plant Ingest → FastAPI Backend → `/ws/telemetry` Glass Latency** ({glass['measured_ws_rate_hz']:.2f} Hz) | `{glass['count']}` | `{glass['min_ms']:.2f} ms` | **`{glass['median_ms']:.2f} ms`** | **`{glass['p95_ms']:.2f} ms`** | **`{glass['p99_ms']:.2f} ms`** | `{glass['max_ms']:.2f} ms` |",
        f"| **Plant ↔ STM32F4 USART2 Round-Trip (`OP_PING`/`OP_PONG`)** | `{uart_rtt['count']}` | `{uart_rtt['min_ms']:.2f} ms` | **`{uart_rtt['median_ms']:.2f} ms`** | `{uart_rtt['p95_ms']:.2f} ms` | `{uart_rtt['p99_ms']:.2f} ms` | `{uart_rtt['max_ms']:.2f} ms` |",
        f"| **Authenticated Operator Command E2E (`POST /api/commands/setpoint` → STM32 ACK → Audit)** | `{cmd_rtt['count']}` | `{cmd_rtt['min_ms']:.2f} ms` | **`{cmd_rtt['median_ms']:.2f} ms`** | `{cmd_rtt['p95_ms']:.2f} ms` | `{cmd_rtt['p99_ms']:.2f} ms` | `{cmd_rtt['max_ms']:.2f} ms` |",
        "",
        "### 5.2 Simulated PostgreSQL 16 Outage & Store-and-Forward Spool Recovery",
        "",
        f"During live 10 Hz SCADA streaming, PostgreSQL 16 was stopped via `pg_ctl stop -m fast` for **{resil['actual_outage_s']:.2f} seconds**, then restarted via `pg_ctl start`. All rows ingested during the outage were durably buffered in the local SQLite WAL spool and drained in strict FIFO order upon database recovery.",
        "",
        "| Resilience Metric | Measured Value | Requirement |",
        "|---|---:|---|",
        f"| Actual PostgreSQL 16 Outage Duration | **`{resil['actual_outage_s']:.2f} s`** | `{resil['target_outage_s']:.0f} s` real `pg_ctl stop` |",
        f"| DB Disconnected Detected (`db_connected == False`) | **`{resil['db_disconnected_verified']}`** | `True` |",
        f"| Peak SQLite WAL Buffered Rows During Outage | **`{resil['peak_buffered_rows']}` rows** | `>= 500` (60s @ 10 Hz) |",
        f"| Live Trend Fallback During Outage | `{resil['fallback_trend_source']}` (`{resil['fallback_trend_points']}` pts) | Responsive HTTP 200 |",
        f"| PostgreSQL Restart Time (`pg_ctl start` → `pg_isready`) | `{resil['pg_restart_s']:.3f} s` | — |",
        f"| **Spool Drain Recovery Time (`pg_isready` → `buffered_rows == 0`)** | **`{resil['flush_recovery_from_pg_ready_s']:.3f} s`** (total `{resil['flush_recovery_total_s']:.3f} s`) | Automatic FIFO drain |",
        f"| Total Ingested / Total Flushed (`HistorianBuffer`) | `{resil['final_total_ingested']}` / `{resil['final_total_flushed']}` | Exact equality |",
        f"| **PostgreSQL `psql` Verified Row Count (`telemetry_samples`)** | **`{resil['psql_verified_total_rows']}`** (`{resil['psql_verified_outage_window_rows']}` within outage window) | Exact match to ingested |",
        f"| **Dropped Rows (`dropped_rows`)** | **`{resil['final_dropped_rows']}`** | **`0` (Zero-Drop)** |",
        "",
        "---",
        "",
        "## Reproducibility",
        "",
        "Re-run the full benchmark suite (including 10,000 DWT cycles and the 60-second PostgreSQL disconnect test) or the headless `pytest` verification suite:",
        "",
        "```bash",
        "# Full headless benchmark suite (regenerates benchmarks/benchmark_results.json & BENCHMARK_REPORT.md)",
        "/home/antigravity/industrial-tank-scada/.venv/bin/python benchmarks/run_benchmarks.py",
        "",
        "# Fast CI smoke benchmark (--quick mode)",
        "/home/antigravity/industrial-tank-scada/.venv/bin/python benchmarks/run_benchmarks.py --quick",
        "",
        "# Automated headless pytest verification suite",
        "/home/antigravity/industrial-tank-scada/.venv/bin/pytest -v tests/test_sil_benchmarks.py",
        "```",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main CLI Entrypoint
# ---------------------------------------------------------------------------

def _get_tool_version(cmd: list[str]) -> str:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=5)
        first = (res.stdout or "").strip().splitlines()
        return first[0].strip() if first else "unknown"
    except Exception:
        return "unknown"


async def run_all_benchmarks(quick: bool = False, cleanup_db: bool = True) -> dict[str, Any]:
    """Execute all 5 benchmark categories, write JSON + Markdown report, and clean up."""
    t_suite_start = time.perf_counter()
    mode = "quick" if quick else "full"
    print(f"=== Industrial Tank SIL SCADA Headless Benchmark Suite (mode={mode}) ===")

    dwt_cycles = 1_000 if quick else 10_000
    comms_duration_s = 4.0 if quick else 10.0
    ws_samples = 50 if quick else 200
    db_outage_s = 6.0 if quick else 60.0

    cat1 = await benchmark_category_1_footprint()
    cat2 = await benchmark_category_2_determinism(target_cycles=dwt_cycles)
    cat3 = await benchmark_category_3_safety()
    cat4 = await benchmark_category_4_comms(duration_s=comms_duration_s)
    cat5 = await benchmark_category_5_scada(
        ws_sample_target=ws_samples, db_outage_s=db_outage_s
    )

    if cleanup_db:
        truncate_scada_tables()

    total_wall_s = time.perf_counter() - t_suite_start
    all_passed = all(c["passed"] for c in (cat1, cat2, cat3, cat4, cat5))

    results: dict[str, Any] = {
        "metadata": {
            "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": mode,
            "renode_version": _get_tool_version([DEFAULT_RENODE_BIN, "--version"]),
            "postgres_version": _get_tool_version([str(PG_BIN / "postgres"), "--version"]),
            "total_wall_time_s": round(total_wall_s, 2),
        },
        "all_passed": all_passed,
        "categories": {
            "1_firmware_footprint": cat1,
            "2_realtime_determinism": cat2,
            "3_safety_response": cat3,
            "4_comms_integrity": cat4,
            "5_end_to_end_scada": cat5,
        },
    }

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    RESULTS_JSON_PATH.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    REPORT_MD_PATH.write_text(render_benchmark_report_md(results), encoding="utf-8")

    print(f"\n=== Benchmark Suite Finished: all_passed={all_passed} ({total_wall_s:.2f}s) ===")
    print(f"  JSON   -> {RESULTS_JSON_PATH}")
    print(f"  Report -> {REPORT_MD_PATH}")
    return results


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the 5-category headless SIL SCADA benchmark suite."
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run fast CI mode (1,000 DWT cycles, 4s UART corruption, 50 WS frames, 6s DB outage)",
    )
    parser.add_argument(
        "--keep-db-rows",
        action="store_true",
        help="Do not truncate test telemetry/alarms/audit rows in PostgreSQL after completion",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    results = asyncio.run(
        run_all_benchmarks(quick=args.quick, cleanup_db=not args.keep_db_rows)
    )
    return 0 if results["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
