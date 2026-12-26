"""Comprehensive Headless Firmware Optimization Audit & Real-Hardware Renode OTA Test Suite.

Verifies all optimization & wireless OTA deliverables directly against the real
compiled STM32F407VG binaries executing inside Renode v1.17.1:
  - Firmware Build Artifacts:
      * firmware/build/bootloader.elf          (Sector 0 @ 0x08000000)
      * firmware/build/tank_controller.elf     (Sector 5 @ 0x08020000, default v1.0.0)
      * firmware/build/releases/tank_controller_v1.0.0.bin
      * firmware/build/releases/tank_controller_v1.1.0.bin
      * firmware/build/releases/tank_controller_bad_rollback.bin
  - Real 50 Hz RK2 TankPlant + SILBridge + OtaManager over COBS+CRC-32 USART2
  - Non-conflicting Renode ports: uart_port=3470, monitor_port=1250

Run with:
    /home/antigravity/industrial-tank-scada/.venv/bin/pytest -v -s tests/test_ota_and_optimization.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import pytest
import pytest_asyncio

ROOT_DIR = Path("/home/antigravity/industrial-tank-scada")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from plant.ota_client import OtaConfig
from plant.physics import TankPlant
from plant.protocol import (
    CmdAckStatus,
    CmdType,
    FaultFlags,
    FsmState,
    OtaState,
    OtaStatus,
    Telemetry,
    crc32_ieee,
    validate_arm_image,
)
from plant.renode_runner import DEFAULT_RENODE_BIN, DEFAULT_RESC_PATH, RenodeProcess
from plant.sil_bridge import BridgeConfig, SILBridge

# Non-conflicting Renode ports dedicated to this OTA/optimization test suite
OTA_TEST_UART_PORT = 3470
OTA_TEST_MON_PORT = 1250

MCU_CLOCK_HZ = 72_000_000
CYCLES_PER_US = MCU_CLOCK_HZ / 1_000_000.0

FW_BUILD_DIR = ROOT_DIR / "firmware" / "build"
BOOTLOADER_ELF = FW_BUILD_DIR / "bootloader.elf"
APP_ELF = FW_BUILD_DIR / "tank_controller.elf"
FOOTPRINT_JSON = FW_BUILD_DIR / "footprint.json"
RELEASES_DIR = FW_BUILD_DIR / "releases"
REL_V100_BIN = RELEASES_DIR / "tank_controller_v1.0.0.bin"
REL_V110_BIN = RELEASES_DIR / "tank_controller_v1.1.0.bin"
REL_BAD_ROLLBACK_BIN = RELEASES_DIR / "tank_controller_bad_rollback.bin"
HOST_TESTS_BUILD_DIR = ROOT_DIR / "firmware" / "tests" / "build"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_arm_size(elf_path: Path) -> dict[str, int]:
    """Run arm-none-eabi-size and return text, data, bss, dec, flash_bytes, sram_bytes."""
    proc = subprocess.run(
        ["arm-none-eabi-size", str(elf_path)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines = [ln.strip() for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert len(lines) >= 2, f"Unexpected arm-none-eabi-size output: {proc.stdout!r}"
    parts = lines[1].split()
    text_b, data_b, bss_b, dec_b = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
    return {
        "text": text_b,
        "data": data_b,
        "bss": bss_b,
        "dec": dec_b,
        "flash_bytes": text_b + data_b,
        "sram_bytes": data_b + bss_b,
    }


def list_elf_symbols(elf_path: Path) -> str:
    """Return full arm-none-eabi-nm -S output for an ELF."""
    proc = subprocess.run(
        ["arm-none-eabi-nm", "-S", str(elf_path)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.stdout


async def wait_for_tcp_port(host: str, port: int, timeout_s: float = 20.0) -> None:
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


async def wait_for_telemetry(
    bridge: SILBridge,
    predicate: Callable[[Telemetry], bool],
    *,
    timeout_s: float = 15.0,
    desc: str = "telemetry condition",
) -> Telemetry:
    """Wait until bridge.last_telemetry satisfies predicate."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        tel = bridge.last_telemetry
        if tel is not None and predicate(tel):
            return tel
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"Timed out after {timeout_s:.1f}s waiting for {desc}; "
        f"last_telemetry={bridge.last_telemetry}"
    )


async def wait_for_fresh_telemetry(
    bridge: SILBridge,
    *,
    min_frames_delta: int = 3,
    timeout_s: float = 10.0,
) -> Telemetry:
    """Wait until at least min_frames_delta new telemetry frames arrive from STM32."""
    start_frames = bridge.decoder.rx_ok_frames
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if (
            bridge.last_telemetry is not None
            and (bridge.decoder.rx_ok_frames - start_frames) >= min_frames_delta
        ):
            return bridge.last_telemetry
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"Timed out waiting for {min_frames_delta} fresh telemetry frames "
        f"(delta={bridge.decoder.rx_ok_frames - start_frames})"
    )


async def smooth_set_level(
    plant: TankPlant,
    bridge: SILBridge,
    target_pct: float,
    *,
    max_step_pct: float = 25.0,
) -> None:
    """Move tank level to target_pct in <=25% steps so the 40% slew-rate guard is not tripped."""
    cur = (
        float(bridge.last_telemetry.filtered_level_pct)
        if bridge.last_telemetry is not None
        else float(plant.level_pct)
    )
    while abs(target_pct - cur) > max_step_pct:
        step = max_step_pct if target_pct > cur else -max_step_pct
        cur = round(cur + step, 2)
        plant.reset(initial_level_pct=cur)
        await wait_for_telemetry(
            bridge,
            lambda t, c=cur: abs(t.filtered_level_pct - c) < 5.0,
            timeout_s=5.0,
            desc=f"filtered level tracking step {cur:.1f}%",
        )
    plant.reset(initial_level_pct=target_pct)
    await asyncio.sleep(0.25)


@dataclass
class OtaSilHarness:
    renode: RenodeProcess
    plant: TankPlant
    bridge: SILBridge
    metrics: dict[str, Any]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def ota_sil_harness() -> OtaSilHarness:
    """Launch real STM32F407VG Bootloader + App v1.0.0 in Renode with live 50 Hz SILBridge.

    Shared across sequential OTA lifecycle tests (1 -> 5) so real Flash sectors
    (Sector 1 metadata, Sector 5 active, Sector 6 staging, Sector 7 backup) persist
    across NVIC_SystemReset() and 3x IWDG rollback cycles exactly as on hardware.
    """
    rp = RenodeProcess(
        resc_path=DEFAULT_RESC_PATH,
        uart_port=OTA_TEST_UART_PORT,
        monitor_port=OTA_TEST_MON_PORT,
        renode_bin=DEFAULT_RENODE_BIN,
        elf_path=APP_ELF,
        startup_timeout_s=25.0,
    )
    plant = TankPlant(initial_level_pct=55.0, seed=42)
    # Generous timeouts & retry headroom for noisy UART + real Flash copy in Renode
    ota_cfg = OtaConfig(
        max_retries=12,
        begin_timeout_s=4.0,
        chunk_timeout_s=0.45,
        finalize_timeout_s=6.0,
        query_timeout_s=1.0,
        abort_timeout_s=1.0,
        reboot_initial_delay_s=0.30,
        reboot_poll_interval_s=0.25,
        reboot_timeout_s=40.0,
    )
    bridge = SILBridge(
        config=BridgeConfig(
            renode_host="127.0.0.1",
            renode_uart_port=OTA_TEST_UART_PORT,
            tick_hz=50.0,
            telemetry_stream_hz=10.0,
            enable_backend_stream=False,
            initial_level_pct=55.0,
            seed=42,
            ota_config=ota_cfg,
        ),
        plant=plant,
    )

    try:
        await rp.start()
        await wait_for_tcp_port("127.0.0.1", OTA_TEST_UART_PORT, timeout_s=20.0)
        await asyncio.sleep(0.15)
        await rp.monitor.connect(timeout_s=5.0)
        await rp.execute("sysbus.gpioPortD.PumpRelay State", timeout_s=5.0)

        await bridge.start()
        connected = await bridge.wait_for_connection(timeout_s=10.0)
        assert connected, f"SILBridge failed to connect to Renode USART2 :{OTA_TEST_UART_PORT}"

        harness = OtaSilHarness(renode=rp, plant=plant, bridge=bridge, metrics={})
        yield harness
    finally:
        bridge.fault_injector.clear_all_faults()
        await bridge.stop()
        await rp.stop()


# ---------------------------------------------------------------------------
# Test 0: Firmware Max-Optimization & Dual-Slot ELF Audit
# ---------------------------------------------------------------------------

def test_00_firmware_optimization_and_elf_audit() -> None:
    """Audit bootloader.elf, tank_controller.elf, release binaries, and native host C tests."""
    assert BOOTLOADER_ELF.is_file(), f"Missing {BOOTLOADER_ELF}"
    assert APP_ELF.is_file(), f"Missing {APP_ELF}"
    assert FOOTPRINT_JSON.is_file(), f"Missing {FOOTPRINT_JSON}"

    boot_sz = parse_arm_size(BOOTLOADER_ELF)
    app_sz = parse_arm_size(APP_ELF)

    # Bootloader fits comfortably inside 16 KB Sector 0 (< 8 KB engineering target)
    assert 1024 <= boot_sz["flash_bytes"] < 8192, f"Unexpected bootloader size: {boot_sz}"
    assert boot_sz["data"] == 0

    # Application fits inside 128 KB Sector 5 and SRAM is dramatically reduced from 40,256 B baseline
    assert 1024 <= app_sz["flash_bytes"] <= 131_072, f"App exceeds 128 KB Sector 5: {app_sz}"
    assert app_sz["sram_bytes"] < 30_000, (
        f"Expected optimized SRAM < 30 KB (baseline was 40,256 B), got {app_sz['sram_bytes']}"
    )

    # Verify footprint.json matches exact arm-none-eabi-size & 16 KB heap
    fp = json.loads(FOOTPRINT_JSON.read_text(encoding="utf-8"))
    assert fp["text"] == app_sz["text"]
    assert fp["data"] == app_sz["data"]
    assert fp["bss"] == app_sz["bss"]
    assert fp["flash_bytes"] == app_sz["flash_bytes"]
    assert fp["sram_bytes"] == app_sz["sram_bytes"]
    assert fp["freertos_heap_bytes"] == 16384

    # Verify ZERO soft-double (__aeabi_d*), ZERO 64-bit div (__udivmoddi4), ZERO libm sqrtf
    for label, elf in (("bootloader.elf", BOOTLOADER_ELF), ("tank_controller.elf", APP_ELF)):
        nm_out = list_elf_symbols(elf)
        forbidden = re.findall(r"\b(__aeabi_d\w+|__udivmoddi4|sqrtf)\b", nm_out)
        assert not forbidden, f"Forbidden soft-float/slow symbols in {label}: {forbidden}"

    # Verify ucHeap symbol is exactly 0x4000 (16,384 B)
    app_nm = list_elf_symbols(APP_ELF)
    m_heap = re.search(r"^[0-9a-fA-F]+\s+([0-9a-fA-F]+)\s+\w\s+ucHeap$", app_nm, re.MULTILINE)
    assert m_heap is not None, "ucHeap symbol not found in tank_controller.elf"
    assert int(m_heap.group(1), 16) == 16384

    # Verify Cortex-M4F hardware FMA (vfma.f32) and low-power idle (wfi) instructions
    disasm = subprocess.run(
        ["arm-none-eabi-objdump", "-d", str(APP_ELF)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    assert "vfma.f32" in disasm, "Expected hardware Cortex-M4F vfma.f32 instructions"
    assert re.search(r"\bwfi\b", disasm), "Expected Cortex-M4 wfi instruction in vApplicationIdleHook"

    # Verify all 3 compiled release binaries exist with valid ARM Cortex-M4 vector tables
    for rel_path in (REL_V100_BIN, REL_V110_BIN, REL_BAD_ROLLBACK_BIN):
        assert rel_path.is_file(), f"Missing compiled release binary: {rel_path}"
        raw = rel_path.read_bytes()
        ok, reason = validate_arm_image(raw)
        assert ok, f"Invalid ARM image {rel_path.name}: {reason}"

    v100_bytes = REL_V100_BIN.read_bytes()
    v110_bytes = REL_V110_BIN.read_bytes()
    assert crc32_ieee(v100_bytes) != crc32_ieee(v110_bytes), "v1.0.0 and v1.1.0 must differ"
    assert hashlib.sha256(v100_bytes).digest() != hashlib.sha256(v110_bytes).digest()

    # Run native host C unit tests via ctest and assert 100% pass
    ctest_proc = subprocess.run(
        ["ctest", "--test-dir", str(HOST_TESTS_BUILD_DIR), "--output-on-failure", "-V"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert ctest_proc.returncode == 0, (
        f"Host C unit tests failed:\nSTDOUT:\n{ctest_proc.stdout}\nSTDERR:\n{ctest_proc.stderr}"
    )
    assert "17/17 passed" in ctest_proc.stdout

    print(
        f"\n[AUDIT PASS] bootloader={boot_sz['flash_bytes']}B Flash | "
        f"app={app_sz['flash_bytes']}B Flash, {app_sz['sram_bytes']}B SRAM (heap=16384B) | "
        f"0 soft-double symbols | host C tests=17/17 PASS"
    )


# ---------------------------------------------------------------------------
# Test 1: Bootloader Normal Boot (0x08000000 -> 0x08020000 v1.0.0) & WCET
# ---------------------------------------------------------------------------

@pytest.mark.asyncio(loop_scope="module")
async def test_01_bootloader_normal_boot_v1_0_0_and_wcet(ota_sil_harness: OtaSilHarness) -> None:
    """Bootloader jumps to Sector 5 v1.0.0, confirms boot, runs control loop with optimized WCET."""
    bridge = ota_sil_harness.bridge
    rp = ota_sil_harness.renode
    v100_bytes = REL_V100_BIN.read_bytes()
    expected_crc = crc32_ieee(v100_bytes)
    expected_sha_prefix = hashlib.sha256(v100_bytes).hexdigest()[:16]

    # Wait for STM32F4 to finish self-test & enter healthy AUTO_IDLE
    tel = await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.iwdg_ok,
        timeout_s=15.0,
        desc="AUTO_IDLE & iwdg_ok after bootloader jump",
    )

    # Poll OP_OTA_QUERY until boot self-test confirms CONFIRMED state
    ack = None
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        cand = await bridge.ota_manager.query_mcu(timeout_s=1.0, retries=2)
        if cand is not None and cand.ota_state == int(OtaState.CONFIRMED):
            ack = cand
            break
        await asyncio.sleep(0.15)

    assert ack is not None, f"Expected CONFIRMED from OP_OTA_QUERY, got {bridge.ota_manager.last_ack}"
    assert ack.version_str == "1.0.0"
    assert ack.ota_state == int(OtaState.CONFIRMED)
    assert ack.active_crc32 == expected_crc
    assert ack.active_sha256_hex == expected_sha_prefix
    assert ack.boot_attempts == 0
    assert ack.rollback_count == 0

    # Reset DWT benchmark stats and observe steady-state 10 Hz control loop + OLS window
    cmd_ack = await bridge.send_command(CmdType.RESET_BENCHMARK_STATS)
    assert cmd_ack.status == int(CmdAckStatus.OK)

    await wait_for_telemetry(
        bridge,
        lambda t: t.control_loop_count >= tel.control_loop_count + 55,
        timeout_s=10.0,
        desc="55+ control loop cycles (full 5.0s Leak OLS window)",
    )
    tel_post = bridge.last_telemetry
    assert tel_post is not None
    assert tel_post.iwdg_ok is True
    assert tel_post.latched_faults == 0
    assert tel_post.rx_crc_errors == 0

    wcet_us = tel_post.control_wcet_cycles / CYCLES_PER_US
    assert tel_post.control_wcet_cycles > 0
    assert wcet_us < 20.0, f"Expected optimized WCET < 20 us (baseline 31.01 us), got {wcet_us:.3f} us"
    assert tel_post.control_max_jitter_us < 50

    # Verify >= 50% stack HWM free headroom on all 4 right-sized tasks (256/256/256/576 W)
    assert tel_post.stack_hwm_safety >= 128
    assert tel_post.stack_hwm_control >= 128
    assert tel_post.stack_hwm_filter >= 128
    assert tel_post.stack_hwm_comms >= 288

    # Verify Renode physical GPIOD outputs match idle state
    pins = await rp.get_gpio_port_d_pins(timeout_s=5.0)
    assert pins["pump_relay"] is False
    assert pins["valve_solenoid"] is False
    assert pins["fault_led"] is False

    ota_sil_harness.metrics["test_01"] = {
        "active_version": ack.version_str,
        "ota_state": ack.ota_state_name,
        "control_wcet_cycles": tel_post.control_wcet_cycles,
        "control_wcet_us": round(wcet_us, 3),
        "control_max_jitter_us": tel_post.control_max_jitter_us,
        "stack_hwm": {
            "safety": tel_post.stack_hwm_safety,
            "control": tel_post.stack_hwm_control,
            "filter": tel_post.stack_hwm_filter,
            "comms": tel_post.stack_hwm_comms,
        },
    }
    print(
        f"\n[TEST 1 PASS] Bootloader -> v{ack.version_str} ({ack.ota_state_name}) | "
        f"WCET={tel_post.control_wcet_cycles} cyc ({wcet_us:.3f} us) | "
        f"jitter={tel_post.control_max_jitter_us} us | "
        f"HWM=({tel_post.stack_hwm_safety}/256, {tel_post.stack_hwm_control}/256, "
        f"{tel_post.stack_hwm_filter}/256, {tel_post.stack_hwm_comms}/576 W)"
    )


# ---------------------------------------------------------------------------
# Test 2: Safety Interlock Blocks OTA Apply While Pumping (AUTO_FILLING)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio(loop_scope="module")
async def test_02_safety_interlock_blocks_ota_apply_while_pumping(
    ota_sil_harness: OtaSilHarness,
) -> None:
    """OP_OTA_FINALIZE(apply_now=1) MUST return ERR_UNSAFE_STATE while P-101 is ON."""
    bridge = ota_sil_harness.bridge
    plant = ota_sil_harness.plant
    rp = ota_sil_harness.renode
    v110_bytes = REL_V110_BIN.read_bytes()

    # Raise setpoint to 78% and smoothly move tank level to 18% so AUTO_FILLING stays ON for >45s
    sp_ack = await bridge.send_command(CmdType.SET_SETPOINT, param_f32=78.0)
    assert sp_ack.status == int(CmdAckStatus.OK)
    await smooth_set_level(plant, bridge, 18.0)

    tel_fill = await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_FILLING) and t.pump_cmd == 1,
        timeout_s=10.0,
        desc="AUTO_FILLING with P-101 ON",
    )
    pump_relay_before = await rp.get_pump_relay_state(timeout_s=5.0)
    assert pump_relay_before is True, "Expected physical Renode PD12 PumpRelay ON"
    uptime_before = tel_fill.mcu_uptime_ms

    # Attempt OTA upgrade with apply_now=True while pump is actively running
    res = await bridge.ota_manager.flash_firmware(
        v110_bytes,
        version="1.1.0",
        apply_now=True,
    )

    assert res["phase"] == "FAILED", f"Expected FAILED due to safety interlock, got {res}"
    assert res["last_ack_status"] == int(OtaStatus.OTA_ERR_UNSAFE_STATE), f"Unexpected status: {res}"
    assert "OTA_ERR_UNSAFE_STATE" in (res["error"] or "")
    # Verified staged image remains READY in Sector 6 without rebooting
    assert res["ota_state"] == "READY"

    # Confirm STM32F4 did NOT reboot, pump remained ON safely, and v1.0.0 is still running
    tel_after = await wait_for_fresh_telemetry(bridge, min_frames_delta=3)
    assert tel_after.mcu_uptime_ms > uptime_before, (
        f"MCU appears to have rebooted! before={uptime_before}, after={tel_after.mcu_uptime_ms}"
    )
    assert tel_after.fsm_state == int(FsmState.AUTO_FILLING)
    assert tel_after.pump_cmd == 1
    assert tel_after.iwdg_ok is True
    assert await rp.get_pump_relay_state(timeout_s=5.0) is True

    query_ack = await bridge.ota_manager.query_mcu(timeout_s=1.0, retries=2)
    assert query_ack is not None
    assert query_ack.version_str == "1.0.0"
    assert query_ack.ota_state == int(OtaState.READY)

    # Abort staging session cleanly and restore default setpoint (60%)
    abort_res = await bridge.ota_manager.abort()
    assert abort_res["ota_state"] == "CONFIRMED"

    sp_restore = await bridge.send_command(CmdType.SET_SETPOINT, param_f32=60.0)
    assert sp_restore.status == int(CmdAckStatus.OK)

    ota_sil_harness.metrics["test_02"] = {
        "ack_status": res["last_ack_status_name"],
        "ota_state_after_block": res["ota_state"],
        "uptime_before_ms": uptime_before,
        "uptime_after_ms": tel_after.mcu_uptime_ms,
        "pump_kept_running": True,
    }
    print(
        f"\n[TEST 2 PASS] Safety interlock blocked apply while P-101 ON -> "
        f"{res['last_ack_status_name']} (state={res['ota_state']}) | "
        f"no reboot (uptime {uptime_before} -> {tel_after.mcu_uptime_ms} ms) | PD12 stayed ON"
    )


# ---------------------------------------------------------------------------
# Test 3: Full Wireless/Remote OTA Upgrade Under Noisy UART (10% Drop + 5% Flip)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio(loop_scope="module")
async def test_03_wireless_ota_upgrade_v1_1_0_under_noisy_uart(
    ota_sil_harness: OtaSilHarness,
) -> None:
    """Return to AUTO_IDLE, inject 10% drop + 5% bit-flip, upgrade v1.0.0 -> v1.1.0 & verify FSM."""
    bridge = ota_sil_harness.bridge
    plant = ota_sil_harness.plant
    rp = ota_sil_harness.renode
    v110_bytes = REL_V110_BIN.read_bytes()
    expected_crc = crc32_ieee(v110_bytes)
    expected_sha_prefix = hashlib.sha256(v110_bytes).hexdigest()[:16]

    # Return tank cleanly to AUTO_IDLE (smoothly raise to 65% so pump stops after min-ON)
    await smooth_set_level(plant, bridge, 65.0)
    await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.pump_cmd == 0 and t.valve_cmd == 0,
        timeout_s=22.0,
        desc="AUTO_IDLE with P-101 OFF & XV-101 CLOSED",
    )
    pins_idle = await rp.get_gpio_port_d_pins(timeout_s=5.0)
    assert pins_idle["pump_relay"] is False
    assert pins_idle["valve_solenoid"] is False

    # Enable harsh noisy wireless/UART channel: 10% packet drop + 5% bit-flip
    bridge.fault_injector.inject_uart_corruption(drop_rate=0.10, bit_flip_rate=0.05)
    sim_time_before = plant.sim_time_s
    try:
        res = await bridge.ota_manager.flash_firmware(
            v110_bytes,
            version="1.1.0",
            apply_now=True,
        )
    finally:
        bridge.fault_injector.clear_all_faults()

    sim_time_after = plant.sim_time_s
    assert sim_time_after > sim_time_before + 5.0, "50 Hz physics plant must keep running during OTA"

    assert res["phase"] == "COMPLETE", f"Noisy-UART OTA upgrade failed: {res}"
    assert res["retries"] > 0, f"Expected real ARQ retries under 10% drop + 5% bit-flip, got {res}"
    assert res["active_version"] == "1.1.0"
    assert res["ota_state"] == "CONFIRMED"
    assert res["active_crc32"] == expected_crc
    assert res["active_sha256_prefix"] == expected_sha_prefix
    assert res["rollback_count"] == 0
    assert res["boot_attempts"] == 0
    assert res["reboot_transition_s"] is not None and res["reboot_transition_s"] > 0.0

    # Independent fresh OP_OTA_QUERY on clean channel
    query_ack = await bridge.ota_manager.query_mcu(timeout_s=1.5, retries=3)
    assert query_ack is not None
    assert query_ack.version_str == "1.1.0"
    assert query_ack.ota_state == int(OtaState.CONFIRMED)
    assert query_ack.active_crc32 == expected_crc
    assert query_ack.active_sha256_hex == expected_sha_prefix
    assert query_ack.rollback_count == 0

    # Verify tank FSM & safety interlocks work cleanly on newly booted v1.1.0 firmware!
    await smooth_set_level(plant, bridge, 20.0)
    await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_FILLING) and t.pump_cmd == 1 and t.iwdg_ok,
        timeout_s=10.0,
        desc="AUTO_FILLING on upgraded v1.1.0",
    )
    assert await rp.get_pump_relay_state(timeout_s=5.0) is True

    # Trigger High-High Overflow (>=92%) safety interlock on v1.1.0 (must bypass 15s min-ON!)
    await smooth_set_level(plant, bridge, 94.0)
    tel_hh = await wait_for_telemetry(
        bridge,
        lambda t: (
            t.fsm_state == int(FsmState.FAULT_LATCHED)
            and bool(t.latched_faults & int(FaultFlags.ERR_HIGH_HIGH_OVERFLOW))
            and t.pump_cmd == 0
        ),
        timeout_s=5.0,
        desc="ERR_HIGH_HIGH_OVERFLOW interlock on upgraded v1.1.0",
    )
    assert tel_hh.iwdg_ok is True
    pins_hh = await rp.get_gpio_port_d_pins(timeout_s=5.0)
    assert pins_hh["pump_relay"] is False
    assert pins_hh["fault_led"] is True

    # Clear fault cleanly and return to AUTO_IDLE for subsequent tests
    await smooth_set_level(plant, bridge, 55.0)
    await wait_for_telemetry(
        bridge,
        lambda t: t.filtered_level_pct < 80.0 and not (t.active_faults & int(FaultFlags.ERR_HIGH_HIGH_OVERFLOW)),
        timeout_s=5.0,
        desc="filtered level below HH",
    )
    rst_ack = await bridge.send_command(CmdType.ACK_AND_RESET)
    assert rst_ack.status == int(CmdAckStatus.OK)
    await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.latched_faults == 0 and t.iwdg_ok,
        timeout_s=5.0,
        desc="AUTO_IDLE after ACK_AND_RESET on v1.1.0",
    )

    ota_sil_harness.metrics["test_03"] = {
        "from_version": "1.0.0",
        "to_version": res["active_version"],
        "ota_state": res["ota_state"],
        "bytes_sent": res["bytes_sent"],
        "chunks_sent": res["chunks_sent"],
        "retries": res["retries"],
        "elapsed_s": res["elapsed_s"],
        "reboot_transition_s": res["reboot_transition_s"],
        "active_crc32_hex": res["active_crc32_hex"],
        "active_sha256_prefix": res["active_sha256_prefix"],
        "v110_fsm_and_hh_interlock_verified": True,
    }
    print(
        f"\n[TEST 3 PASS] Noisy UART (10% drop + 5% flip) OTA v1.0.0 -> v{res['active_version']} "
        f"({res['ota_state']}) | {res['bytes_sent']} B in {res['elapsed_s']:.2f}s "
        f"(reboot+install={res['reboot_transition_s']:.2f}s) | retries={res['retries']} | "
        f"v1.1.0 FSM & HH safety interlock PASS"
    )


# ---------------------------------------------------------------------------
# Test 4: Corrupted OTA Image Rejection (CRC-32 & SHA-256 Mismatch)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio(loop_scope="module")
async def test_04_corrupted_ota_image_rejected_crc_and_sha256(
    ota_sil_harness: OtaSilHarness,
) -> None:
    """STM32F4 rejects mismatched CRC-32 and SHA-256 images without rebooting v1.1.0."""
    bridge = ota_sil_harness.bridge
    v100_bytes = REL_V100_BIN.read_bytes()
    v110_bytes = REL_V110_BIN.read_bytes()
    v110_crc = crc32_ieee(v110_bytes)
    v110_sha_prefix = hashlib.sha256(v110_bytes).hexdigest()[:16]

    tel_before = await wait_for_fresh_telemetry(bridge, min_frames_delta=2)
    uptime_before = tel_before.mcu_uptime_ms

    # 4a: Corrupted expected CRC-32
    bad_crc = crc32_ieee(v100_bytes) ^ 0xDEAD0001
    res_crc = await bridge.ota_manager.flash_firmware(
        v100_bytes,
        version="1.0.0",
        apply_now=True,
        override_crc32=bad_crc,
    )
    assert res_crc["phase"] == "FAILED"
    assert res_crc["last_ack_status"] == int(OtaStatus.OTA_ERR_CRC_MISMATCH), f"Got: {res_crc}"

    # 4b: Valid CRC-32 but corrupted expected SHA-256
    real_sha = bytearray(hashlib.sha256(v100_bytes).digest())
    real_sha[0] ^= 0xFF
    res_sha = await bridge.ota_manager.flash_firmware(
        v100_bytes,
        version="1.0.0",
        apply_now=True,
        override_sha256=bytes(real_sha),
    )
    assert res_sha["phase"] == "FAILED"
    assert res_sha["last_ack_status"] == int(OtaStatus.OTA_ERR_SHA256_MISMATCH), f"Got: {res_sha}"

    # Confirm MCU did NOT reboot and continues running v1.1.0 uninterrupted
    tel_after = await wait_for_fresh_telemetry(bridge, min_frames_delta=3)
    assert tel_after.mcu_uptime_ms > uptime_before, (
        f"MCU rebooted on corrupt image! before={uptime_before}, after={tel_after.mcu_uptime_ms}"
    )
    assert tel_after.iwdg_ok is True
    assert tel_after.fsm_state == int(FsmState.AUTO_IDLE)

    query_ack = await bridge.ota_manager.query_mcu(timeout_s=1.0, retries=2)
    assert query_ack is not None
    assert query_ack.version_str == "1.1.0"
    assert query_ack.ota_state == int(OtaState.CONFIRMED)
    assert query_ack.active_crc32 == v110_crc
    assert query_ack.active_sha256_hex == v110_sha_prefix
    assert query_ack.rollback_count == 0

    ota_sil_harness.metrics["test_04"] = {
        "crc_mismatch_status": res_crc["last_ack_status_name"],
        "sha256_mismatch_status": res_sha["last_ack_status_name"],
        "uptime_before_ms": uptime_before,
        "uptime_after_ms": tel_after.mcu_uptime_ms,
        "continued_version": query_ack.version_str,
    }
    print(
        f"\n[TEST 4 PASS] Corrupted images rejected: CRC -> {res_crc['last_ack_status_name']}, "
        f"SHA-256 -> {res_sha['last_ack_status_name']} | no reboot "
        f"(uptime {uptime_before} -> {tel_after.mcu_uptime_ms} ms) | v{query_ack.version_str} uninterrupted"
    )


# ---------------------------------------------------------------------------
# Test 5: Automatic Bootloader Rollback on Bad Firmware (3x IWDG -> Sector 7)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio(loop_scope="module")
async def test_05_automatic_bootloader_rollback_from_sector_7(
    ota_sil_harness: OtaSilHarness,
) -> None:
    """Flash unconfirming bad_rollback.bin -> 3 failed boots -> auto-restore v1.1.0 from Sector 7."""
    bridge = ota_sil_harness.bridge
    v110_bytes = REL_V110_BIN.read_bytes()
    v110_crc = crc32_ieee(v110_bytes)
    v110_sha_prefix = hashlib.sha256(v110_bytes).hexdigest()[:16]
    bad_bytes = REL_BAD_ROLLBACK_BIN.read_bytes()

    # Ensure AUTO_IDLE safe state before flashing bad candidate firmware
    await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.pump_cmd == 0 and t.valve_cmd == 0,
        timeout_s=5.0,
        desc="AUTO_IDLE prior to rollback test",
    )

    res = await bridge.ota_manager.flash_firmware(
        bad_bytes,
        version="9.9.9",
        apply_now=True,
    )

    # OtaManager reports FAILED because bootloader automatically rolled back to v1.1.0!
    assert res["ota_state"] == "ROLLED_BACK", f"Expected ROLLED_BACK, got {res}"
    assert res["rollback_count"] >= 1
    assert res["active_version"] == "1.1.0"
    assert res["active_crc32"] == v110_crc
    assert res["active_sha256_prefix"] == v110_sha_prefix
    assert res["reboot_transition_s"] is not None and res["reboot_transition_s"] > 0.0

    # Independent OP_OTA_QUERY confirms ROLLED_BACK + restored v1.1.0 metadata
    query_ack = await bridge.ota_manager.query_mcu(timeout_s=1.5, retries=3)
    assert query_ack is not None
    assert query_ack.ota_state == int(OtaState.ROLLED_BACK)
    assert query_ack.rollback_count >= 1
    assert query_ack.version_str == "1.1.0"
    assert query_ack.active_crc32 == v110_crc
    assert query_ack.active_sha256_hex == v110_sha_prefix
    assert query_ack.boot_attempts == 0

    # Verify restored v1.1.0 telemetry & IWDG supervision resumed cleanly
    tel_restored = await wait_for_telemetry(
        bridge,
        lambda t: t.fsm_state == int(FsmState.AUTO_IDLE) and t.iwdg_ok and t.latched_faults == 0,
        timeout_s=10.0,
        desc="healthy AUTO_IDLE & iwdg_ok after Sector 7 rollback",
    )
    assert tel_restored.iwdg_ok is True

    ota_sil_harness.metrics["test_05"] = {
        "bad_image_bytes": len(bad_bytes),
        "ota_state": query_ack.ota_state_name,
        "rollback_count": query_ack.rollback_count,
        "restored_version": query_ack.version_str,
        "restored_crc32_hex": f"0x{query_ack.active_crc32:08X}",
        "restored_sha256_prefix": query_ack.active_sha256_hex,
        "rollback_recovery_s": res["reboot_transition_s"],
    }
    print(
        f"\n[TEST 5 PASS] Bad firmware ({len(bad_bytes)} B) triggered 3x failed boots -> "
        f"Bootloader AUTOMATIC ROLLBACK from Sector 7 -> v{query_ack.version_str} "
        f"({query_ack.ota_state_name}, rollback_count={query_ack.rollback_count}) "
        f"in {res['reboot_transition_s']:.2f}s | iwdg_ok=True"
    )
