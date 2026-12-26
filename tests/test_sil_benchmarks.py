"""Headless end-to-end SIL Verification & Benchmark pytest Suite.

Exercises all 5 CV benchmark categories directly against:
  - Real compiled STM32F407VG FreeRTOS ELF (firmware/build/tank_controller.elf) in Renode v1.17.1
  - Real 50 Hz RK2 fluid-dynamics physics plant & COBS+CRC-32 SIL Bridge
  - Real FastAPI SCADA backend & SQLite WAL store-and-forward Historian
  - Real PostgreSQL 16 database cluster

Run with:
    /home/antigravity/industrial-tank-scada/.venv/bin/pytest -v tests/test_sil_benchmarks.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path("/home/antigravity/industrial-tank-scada")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from benchmarks.run_benchmarks import (
    BENCH_BACKEND_PORT,
    BENCH_PLANT_PORT,
    BENCH_RENODE_MON_PORT,
    BENCH_RENODE_UART_PORT,
    REPORT_MD_PATH,
    RESULTS_JSON_PATH,
    _scenario_dry_run,
    _scenario_high_high_overflow,
    _scenario_sensor_fault,
    _scenario_silent_pipe_leak,
    benchmark_category_1_footprint,
    benchmark_category_2_determinism,
    benchmark_category_4_comms,
    benchmark_category_5_scada,
    pg_start,
    run_pg_isready,
    truncate_scada_tables,
)

# Use offset ports for pytest so it never collides with any active dev stack
PYTEST_UART_PORT = BENCH_RENODE_UART_PORT + 10
PYTEST_MON_PORT = BENCH_RENODE_MON_PORT + 10
PYTEST_BACKEND_PORT = BENCH_BACKEND_PORT + 10
PYTEST_PLANT_PORT = BENCH_PLANT_PORT + 10


@pytest.fixture(scope="session", autouse=True)
def ensure_pg_running_and_clean():
    """Ensure PostgreSQL 16 is running before tests and left clean & running afterward."""
    pg_start()
    yield
    pg_start()
    truncate_scada_tables()
    assert run_pg_isready(), "PostgreSQL 16 must remain running after pytest suite"


@pytest.mark.asyncio
async def test_cat1_firmware_footprint_and_live_stack_hwm():
    """Category 1: Verify ELF Flash/SRAM footprint and live Renode FreeRTOS task stack HWMs."""
    res = await benchmark_category_1_footprint(
        uart_port=PYTEST_UART_PORT,
        monitor_port=PYTEST_MON_PORT,
    )
    assert res["passed"] is True
    assert 0 < res["flash_bytes"] < 1024 * 1024
    assert 0 < res["sram_bytes"] < 128 * 1024
    assert res["freertos_heap_bytes"] == 16384
    assert res["iwdg_ok"] is True
    assert res["gpio_during_fill"]["pump_relay_state"] is True
    assert res["gpio_during_fill"]["gpiod_odr_pd12_pump"] is True

    expected_tasks = {
        "vSafetyWatchdogTask": 256,
        "vControlLoopTask": 256,
        "vSensorFilterTask": 256,
        "vCommsTask": 576,
    }
    for task_name, cfg_words in expected_tasks.items():
        t = res["tasks"][task_name]
        assert t["configured_words"] == cfg_words
        assert t["hwm_free_words"] > 64, f"Low stack headroom on {task_name}: {t}"
        assert 0.0 < t["utilization_pct"] < 80.0


@pytest.mark.asyncio
async def test_cat2_realtime_determinism_dwt_cyccnt():
    """Category 2: Measure vControlLoopTask DWT->CYCCNT WCET & period jitter in Renode."""
    cycles = int(os.getenv("SIL_BENCH_DWT_CYCLES", "1000"))
    res = await benchmark_category_2_determinism(
        target_cycles=cycles,
        uart_port=PYTEST_UART_PORT,
        monitor_port=PYTEST_MON_PORT,
    )
    assert res["passed"] is True, f"Determinism benchmark failed: {res}"
    assert res["measured_cycles"] >= cycles
    assert res["control_loop_count_end"] >= cycles
    assert res["control_wcet_cycles"] > 0
    assert res["control_wcet_us"] < 1000.0
    assert res["control_max_jitter_us"] < 500
    assert res["mcu_rx_crc_errors"] == 0
    assert res["latched_faults_mask"] == 0
    assert res["iwdg_ok"] is True
    # Confirm multi-state FSM exercise across the run
    assert "AUTO_FILLING" in res["observed_fsm_states"]
    assert "AUTO_IDLE" in res["observed_fsm_states"]


@pytest.mark.asyncio
async def test_cat3a_safety_high_high_overflow():
    """Category 3A: High-High Overflow (>=92%) cuts PD12 PumpRelay LOW bypassing 15s min-ON."""
    res = await _scenario_high_high_overflow(PYTEST_UART_PORT, PYTEST_MON_PORT)
    assert res["passed"] is True, f"HH Overflow failed: {res}"
    assert res["pump_cmd"] == 0
    assert res["fsm_state"] == "FAULT_LATCHED"
    assert "ERR_HIGH_HIGH_OVERFLOW" in res["latched_faults"]
    assert res["gpio_before"]["pump_relay_state"] is True
    assert res["gpio_after"]["pump_relay_state"] is False
    assert res["gpio_after"]["gpiod_odr_pd12_pump"] is False
    assert res["gpio_after"]["fault_led_state"] is True
    assert res["fault_to_cutoff_ms"] < 1000.0


@pytest.mark.asyncio
async def test_cat3b_safety_dry_run_protection():
    """Category 3B: Dry-Run Protection (>8.0s no rise) cuts PD12 PumpRelay LOW & latches fault."""
    res = await _scenario_dry_run(PYTEST_UART_PORT, PYTEST_MON_PORT)
    assert res["passed"] is True, f"Dry-Run failed: {res}"
    assert res["pump_cmd"] == 0
    assert res["fsm_state"] == "FAULT_LATCHED"
    assert "ERR_PUMP_DRY_RUN" in res["latched_faults"]
    assert res["gpio_before"]["pump_relay_state"] is True
    assert res["gpio_after"]["pump_relay_state"] is False
    assert res["gpio_after"]["gpiod_odr_pd12_pump"] is False
    assert res["gpio_after"]["fault_led_state"] is True
    assert res["post_8s_threshold_reaction_ms"] < 1500.0


@pytest.mark.asyncio
async def test_cat3c_safety_silent_pipe_leak():
    """Category 3C: Silent Pipe Leak (3.5 L/s in AUTO_IDLE) latches ERR_PIPE_LEAK & PD14 HIGH."""
    res = await _scenario_silent_pipe_leak(PYTEST_UART_PORT, PYTEST_MON_PORT)
    assert res["passed"] is True, f"Silent Pipe Leak failed: {res}"
    assert res["fsm_state"] == "FAULT_LATCHED"
    assert "ERR_PIPE_LEAK" in res["latched_faults"]
    assert res["gpio_after"]["fault_led_state"] is True
    assert res["gpio_after"]["gpiod_odr_pd14_fault"] is True
    assert res["gpio_after"]["pump_relay_state"] is False
    assert res["post_5s_threshold_reaction_ms"] < 1500.0


@pytest.mark.asyncio
async def test_cat3d_safety_sensor_fault():
    """Category 3D: Sustained +65% Sensor Spike cuts PD12 PumpRelay LOW within 500 ms."""
    res = await _scenario_sensor_fault(PYTEST_UART_PORT, PYTEST_MON_PORT)
    assert res["passed"] is True, f"Sensor Fault failed: {res}"
    assert res["pump_cmd"] == 0
    assert res["fsm_state"] == "FAULT_LATCHED"
    assert any(
        f in res["latched_faults"]
        for f in ("ERR_SENSOR_OUT_OF_RANGE", "ERR_SENSOR_SLEW_RATE")
    )
    assert res["gpio_before"]["pump_relay_state"] is True
    assert res["gpio_after"]["pump_relay_state"] is False
    assert res["gpio_after"]["gpiod_odr_pd12_pump"] is False
    assert res["gpio_after"]["fault_led_state"] is True
    assert res["fault_to_cutoff_ms"] < 500.0


@pytest.mark.asyncio
async def test_cat4_comms_integrity_bitflip_and_drop():
    """Category 4: 10% drops + 5% bit-flips over live Renode USART2 -> 0.00% corrupted accepted."""
    duration_s = float(os.getenv("SIL_BENCH_COMMS_DURATION_S", "5.0"))
    res = await benchmark_category_4_comms(
        duration_s=duration_s,
        uart_port=PYTEST_UART_PORT,
        monitor_port=PYTEST_MON_PORT,
    )
    assert res["passed"] is True, f"Comms integrity failed: {res}"
    assert res["injected_drops"] > 0
    assert res["injected_bit_flips"] > 0
    assert res["mcu_rx_crc_errors_delta"] >= res["injected_bit_flips"]
    assert res["corrupted_frames_accepted"] == 0
    assert res["corrupted_frames_accepted_pct"] == 0.0
    assert res["setpoint_intact"] is True
    assert res["mcu_healthy_no_misactuation"] is True
    assert res["recovery_time_ms"] < 1000.0


@pytest.mark.asyncio
async def test_cat5_scada_glass_latency_and_pg_disconnect_resilience():
    """Category 5: Full-stack WS glass latency & real PostgreSQL 16 disconnect zero-drop recovery."""
    ws_samples = int(os.getenv("SIL_BENCH_WS_SAMPLES", "50"))
    outage_s = float(os.getenv("SIL_BENCH_PG_OUTAGE_S", "6.0"))
    res = await benchmark_category_5_scada(
        ws_sample_target=ws_samples,
        db_outage_s=outage_s,
        uart_port=PYTEST_UART_PORT,
        monitor_port=PYTEST_MON_PORT,
        backend_port=PYTEST_BACKEND_PORT,
        plant_port=PYTEST_PLANT_PORT,
    )
    assert res["passed"] is True, f"SCADA E2E benchmark failed: {res}"
    assert res["glass_latency"]["count"] >= ws_samples
    assert res["glass_latency"]["p99_ms"] < 150.0
    resil = res["db_disconnect_resilience"]
    assert resil["db_disconnected_verified"] is True
    assert resil["final_dropped_rows"] == 0
    assert resil["final_buffered_rows"] == 0
    assert resil["zero_drop_exact_match"] is True
    assert resil["psql_verified_total_rows"] == resil["final_total_ingested"]


def test_benchmark_report_consistency_if_generated():
    """Verify generated benchmark_results.json and BENCHMARK_REPORT.md match measured figures."""
    if not RESULTS_JSON_PATH.is_file() or not REPORT_MD_PATH.is_file():
        pytest.skip("Full benchmark artifacts not yet generated")

    data = json.loads(RESULTS_JSON_PATH.read_text(encoding="utf-8"))
    report = REPORT_MD_PATH.read_text(encoding="utf-8")

    assert data["all_passed"] is True
    cat1 = data["categories"]["1_firmware_footprint"]
    cat2 = data["categories"]["2_realtime_determinism"]
    cat4 = data["categories"]["4_comms_integrity"]
    cat5 = data["categories"]["5_end_to_end_scada"]

    # Confirm key measured numbers from JSON appear verbatim in BENCHMARK_REPORT.md
    assert f"{cat1['flash_bytes']:,}" in report
    assert f"{cat1['sram_bytes']:,}" in report
    assert f"{cat2['measured_cycles']:,}" in report
    assert f"{cat2['control_wcet_cycles']} cycles" in report
    assert f"{cat4['corrupted_frames_accepted_pct']:.2f}%" in report
    assert f"{cat5['db_disconnect_resilience']['psql_verified_total_rows']}" in report
