#!/usr/bin/env python3
"""End-to-end Renode SIL smoke test for STM32F407VG FreeRTOS tank_controller.elf.

Verifies:
1. Booting tank_controller.elf in Renode with tank_sil.resc
2. Raw binary COBS + IEEE 802.3 CRC-32 framing over TCP port 3456 (USART2)
3. OP_PING / OP_PONG echo
4. OP_TELEMETRY live FreeRTOS metrics (DWT WCET cycles, jitter, stack HWM, IWDG)
5. AUTO_FILLING when level <= 30% and verifying PumpRelay GPIO (PD12) HIGH in Renode
6. High-High Overflow (>= 92%) immediate pump kill bypassing min-ON and FaultLED (PD14) HIGH
7. Manual reset rejection while fault active, then clean reset once level clears
"""

from __future__ import annotations

import os
import signal
import socket
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

RENODE_BIN = Path("/home/antigravity/tools/renode/renode")
RESC_PATH = Path("/home/antigravity/industrial-tank-scada/renode/tank_sil.resc")

PROTO_VERSION = 0x01
OP_SENSOR_UPDATE = 0x01
OP_TELEMETRY = 0x02
OP_CMD = 0x03
OP_CMD_ACK = 0x04
OP_PING = 0x05
OP_PONG = 0x06

FMT_HEADER = "<BBBB"
FMT_SENSOR_UPDATE = "<IffffI"
FMT_TELEMETRY = "<IIBBBBIIfffffffIIIIIHHHHIIIIHHI"
FMT_CMD = "<BBHfI"
FMT_CMD_ACK = "<IBBBB"
FMT_PING = "<I"

assert struct.calcsize(FMT_HEADER) == 4
assert struct.calcsize(FMT_SENSOR_UPDATE) == 24
assert struct.calcsize(FMT_TELEMETRY) == 100
assert struct.calcsize(FMT_CMD) == 12
assert struct.calcsize(FMT_CMD_ACK) == 8
assert struct.calcsize(FMT_PING) == 4

FSM_NAMES = {
    0: "INIT",
    1: "AUTO_IDLE",
    2: "AUTO_FILLING",
    3: "AUTO_DRAINING",
    4: "MANUAL_OVERRIDE",
    5: "FAULT_LATCHED",
}

ERR_HIGH_HIGH_OVERFLOW = 0x0002
CMD_ACK_AND_RESET = 6
ACK_OK = 0
ACK_FAULT_STILL_ACTIVE = 6


def cobs_encode(data: bytes) -> bytes:
    out = bytearray()
    code_idx = 0
    out.append(0)
    code = 1
    for idx, b in enumerate(data):
        if b == 0:
            out[code_idx] = code
            code = 1
            code_idx = len(out)
            out.append(0)
        else:
            out.append(b)
            code += 1
            if code == 0xFF and (idx + 1) < len(data):
                out[code_idx] = code
                code = 1
                code_idx = len(out)
                out.append(0)
    out[code_idx] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        code = data[i]
        if code == 0:
            raise ValueError("Zero byte in COBS data")
        i += 1
        copy_len = code - 1
        if i + copy_len > n:
            raise ValueError("Truncated COBS block")
        chunk = data[i : i + copy_len]
        if 0 in chunk:
            raise ValueError("Unexpected zero in COBS payload")
        out.extend(chunk)
        i += copy_len
        if code < 0xFF and i < n:
            out.append(0)
    return bytes(out)


def encode_frame(opcode: int, seq: int, payload: bytes) -> bytes:
    hdr = struct.pack(FMT_HEADER, PROTO_VERSION, opcode, len(payload), seq & 0xFF)
    body = hdr + payload
    crc = zlib.crc32(body) & 0xFFFFFFFF
    raw = body + struct.pack("<I", crc)
    return cobs_encode(raw) + b"\x00"


class FrameReader:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()

    def poll_frames(self, timeout: float = 0.05) -> list[tuple[int, int, bytes]]:
        self.sock.settimeout(timeout)
        try:
            chunk = self.sock.recv(4096)
            if chunk:
                self.buf.extend(chunk)
        except socket.timeout:
            pass

        frames: list[tuple[int, int, bytes]] = []
        while True:
            idx = self.buf.find(b"\x00")
            if idx < 0:
                break
            enc = bytes(self.buf[:idx])
            del self.buf[: idx + 1]
            if not enc:
                continue
            try:
                raw = cobs_decode(enc)
                if len(raw) < 8:
                    continue
                ver, opcode, plen, seq = struct.unpack_from(FMT_HEADER, raw, 0)
                if ver != PROTO_VERSION or plen != len(raw) - 8:
                    continue
                expected_crc = struct.unpack_from("<I", raw, len(raw) - 4)[0]
                if (zlib.crc32(raw[:-4]) & 0xFFFFFFFF) != expected_crc:
                    continue
                frames.append((opcode, seq, raw[4 : 4 + plen]))
            except Exception:
                continue
        return frames


def decode_telemetry(payload: bytes) -> dict:
    vals = struct.unpack(FMT_TELEMETRY, payload)
    keys = [
        "mcu_uptime_ms", "last_plant_time_ms",
        "fsm_state", "pump_cmd", "valve_cmd", "control_mode",
        "active_faults", "latched_faults",
        "filtered_level_pct", "raw_level_pct", "dlevel_dt_lps",
        "inflow_lps", "outflow_lps", "pressure_kpa", "setpoint_pct",
        "control_wcet_cycles", "control_last_cycles", "control_max_jitter_us",
        "rx_ok_frames", "rx_crc_errors",
        "stack_hwm_safety", "stack_hwm_control", "stack_hwm_filter", "stack_hwm_comms",
        "pump_cycles", "pump_runtime_s", "valve_cycles", "valve_runtime_s",
        "anti_chatter_rem_s", "flags", "control_loop_count",
    ]
    return dict(zip(keys, vals))


def query_renode_monitor(mon_sock: socket.socket, cmd: str, timeout_s: float = 2.0) -> str:
    # Drain any leftover output from prior monitor commands
    mon_sock.settimeout(0.02)
    while True:
        try:
            if not mon_sock.recv(4096):
                break
        except socket.timeout:
            break

    mon_sock.sendall((cmd + "\n").encode("ascii"))
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        mon_sock.settimeout(0.15)
        try:
            data = mon_sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            text = b"".join(chunks).decode("utf-8", errors="replace")
            if ("True" in text or "False" in text) and "(stm32f4_tank)" in text:
                break
        except socket.timeout:
            continue
    return b"".join(chunks).decode("utf-8", errors="replace")


def wait_for_tcp(port: int, timeout_s: float = 15.0) -> socket.socket:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            return s
        except OSError as exc:
            last_err = exc
            time.sleep(0.15)
    raise RuntimeError(f"Timed out waiting for TCP port {port}: {last_err}")


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Renode SIL smoke test for STM32F407VG tank controller")
    parser.add_argument("--uart-port", type=int, default=3456, help="USART2 TCP port (default: 3456)")
    parser.add_argument("--mon-port", type=int, default=1234, help="Renode monitor port (default: 1234)")
    parser.add_argument("--bin", type=Path, default=None, help="Optional override path to ELF binary")
    args = parser.parse_args()

    uart_port = args.uart_port
    mon_port = args.mon_port

    renode_cmds = [f"$uart_port={uart_port}"]
    if args.bin is not None:
        renode_cmds.append(f"$bin=@{args.bin.resolve()}")
    renode_cmds.append(f"i @{RESC_PATH}")

    cmd = [
        str(RENODE_BIN),
        "--disable-xwt",
        "--port", str(mon_port),
        "-e", "; ".join(renode_cmds),
    ]
    print(f"Starting Renode: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    uart_sock = None
    mon_sock = None
    try:
        mon_sock = wait_for_tcp(mon_port, timeout_s=20.0)
        uart_sock = wait_for_tcp(uart_port, timeout_s=20.0)
        # Drain initial monitor banner
        time.sleep(0.3)
        mon_sock.settimeout(0.2)
        try:
            mon_sock.recv(4096)
        except socket.timeout:
            pass

        reader = FrameReader(uart_sock)
        seq = 0
        plant_ms = 0

        def send_sensor(level: float, inflow: float = 0.0, outflow: float = 0.0, steps: int = 12) -> dict | None:
            nonlocal seq, plant_ms
            latest_telem = None
            for _ in range(steps):
                plant_ms += 20
                payload = struct.pack(
                    FMT_SENSOR_UPDATE,
                    plant_ms,
                    level,
                    inflow,
                    outflow,
                    level * 0.1962,
                    0,
                )
                uart_sock.sendall(encode_frame(OP_SENSOR_UPDATE, seq, payload))
                seq += 1
                time.sleep(0.025)
                for op, _, pl in reader.poll_frames(timeout=0.01):
                    if op == OP_TELEMETRY and len(pl) == 100:
                        latest_telem = decode_telemetry(pl)
            # Drain any trailing telemetry
            deadline = time.monotonic() + 0.35
            while time.monotonic() < deadline:
                for op, _, pl in reader.poll_frames(timeout=0.03):
                    if op == OP_TELEMETRY and len(pl) == 100:
                        latest_telem = decode_telemetry(pl)
            return latest_telem

        # 1. Test OP_PING -> OP_PONG (retry while Renode loads bootloader + app and boots)
        token = 0xDEADBEEF
        got_pong = False
        got_telem = None
        deadline = time.monotonic() + 8.0
        last_ping_tx = 0.0
        while time.monotonic() < deadline and (not got_pong or got_telem is None):
            now = time.monotonic()
            if not got_pong and (now - last_ping_tx) >= 0.3:
                uart_sock.sendall(encode_frame(OP_PING, seq, struct.pack(FMT_PING, token)))
                seq = (seq + 1) & 0xFF
                last_ping_tx = now
            for op, _, pl in reader.poll_frames(timeout=0.05):
                if op == OP_PONG and len(pl) == 4:
                    rx_tok = struct.unpack(FMT_PING, pl)[0]
                    assert rx_tok == token, f"Bad PONG token: {rx_tok:#x}"
                    got_pong = True
                elif op == OP_TELEMETRY and len(pl) == 100:
                    got_telem = decode_telemetry(pl)
        assert got_pong, "Did not receive OP_PONG"
        assert got_telem is not None, "Did not receive initial OP_TELEMETRY"
        print(f"[PASS] OP_PING/OP_PONG OK (token=0x{token:08X})")

        # 2. Send steady 50% sensor updates -> expect AUTO_IDLE, live DWT WCET & stack HWM
        telem = send_sensor(50.0, steps=20)
        assert telem is not None
        print(
            f"[INFO] 50% Telemetry: state={FSM_NAMES[telem['fsm_state']]} "
            f"level={telem['filtered_level_pct']:.2f}% pump={telem['pump_cmd']} "
            f"wcet={telem['control_wcet_cycles']} cyc last={telem['control_last_cycles']} cyc "
            f"jitter={telem['control_max_jitter_us']} us loops={telem['control_loop_count']} "
            f"rx_ok={telem['rx_ok_frames']} rx_err={telem['rx_crc_errors']} "
            f"hwm=({telem['stack_hwm_safety']},{telem['stack_hwm_control']},"
            f"{telem['stack_hwm_filter']},{telem['stack_hwm_comms']}) flags=0x{telem['flags']:04X}"
        )
        assert telem["fsm_state"] == 1, f"Expected AUTO_IDLE, got {telem['fsm_state']}"
        assert telem["pump_cmd"] == 0
        assert telem["rx_crc_errors"] == 0, f"Unexpected CRC errors: {telem['rx_crc_errors']}"
        assert telem["control_wcet_cycles"] > 0, "DWT control_wcet_cycles was 0!"
        assert telem["control_loop_count"] > 0, "control_loop_count was 0!"
        assert telem["stack_hwm_safety"] > 0 and telem["stack_hwm_control"] > 0
        assert telem["stack_hwm_filter"] > 0 and telem["stack_hwm_comms"] > 0
        assert (telem["flags"] & 0x0001) != 0, "iwdg_ok flag not set!"
        print("[PASS] Initial AUTO_IDLE, DWT WCET, Stack HWM, and IWDG verified")

        # 3. Drop level to 25% -> expect AUTO_FILLING & PumpRelay GPIO HIGH!
        telem = send_sensor(25.0, steps=25)
        assert telem is not None
        print(
            f"[INFO] 25% Telemetry: state={FSM_NAMES[telem['fsm_state']]} "
            f"level={telem['filtered_level_pct']:.2f}% pump={telem['pump_cmd']} "
            f"cycles={telem['pump_cycles']}"
        )
        assert telem["fsm_state"] == 2, f"Expected AUTO_FILLING (2), got {telem['fsm_state']}"
        assert telem["pump_cmd"] == 1, "Expected pump_cmd == 1"
        pump_gpio = query_renode_monitor(mon_sock, "sysbus.gpioPortD.PumpRelay State")
        assert "True" in pump_gpio, f"Expected PumpRelay State True in Renode, got: {pump_gpio!r}"
        print(f"[PASS] PumpRelay GPIO (PD12) verified HIGH in Renode ({pump_gpio.strip().splitlines()[-1]})")

        # 4. Ramp smoothly to HH overflow (>= 92%) -> expect immediate pump kill & FAULT_LATCHED!
        send_sensor(55.0, inflow=12.0, steps=8)
        send_sensor(82.0, inflow=12.0, steps=8)
        telem = send_sensor(93.5, inflow=12.0, steps=25)
        assert telem is not None
        print(
            f"[INFO] 93.5% Telemetry: state={FSM_NAMES[telem['fsm_state']]} "
            f"level={telem['filtered_level_pct']:.2f}% pump={telem['pump_cmd']} "
            f"active=0x{telem['active_faults']:04X} latched=0x{telem['latched_faults']:04X}"
        )
        assert telem["fsm_state"] == 5, f"Expected FAULT_LATCHED (5), got {telem['fsm_state']}"
        assert telem["pump_cmd"] == 0, "Pump did NOT turn off on HH overflow!"
        assert (telem["latched_faults"] & ERR_HIGH_HIGH_OVERFLOW) != 0
        pump_gpio = query_renode_monitor(mon_sock, "sysbus.gpioPortD.PumpRelay State")
        fault_gpio = query_renode_monitor(mon_sock, "sysbus.gpioPortD.FaultLED State")
        assert "False" in pump_gpio, f"Expected PumpRelay State False, got: {pump_gpio!r}"
        assert "True" in fault_gpio, f"Expected FaultLED State True, got: {fault_gpio!r}"
        print("[PASS] HH Overflow verified: PumpRelay LOW, FaultLED HIGH, FAULT_LATCHED")

        # 5. Send CMD_ACK_AND_RESET while still >= 92% -> expect ACK_FAULT_STILL_ACTIVE (6)
        cmd_payload = struct.pack(FMT_CMD, CMD_ACK_AND_RESET, 0, 0, 0.0, 101)
        uart_sock.sendall(encode_frame(OP_CMD, seq, cmd_payload))
        seq += 1
        ack1 = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and ack1 is None:
            for op, _, pl in reader.poll_frames(timeout=0.05):
                if op == OP_CMD_ACK and len(pl) == 8:
                    ack1 = struct.unpack(FMT_CMD_ACK, pl)
        assert ack1 is not None and ack1[0] == 101 and ack1[2] == ACK_FAULT_STILL_ACTIVE, f"Unexpected ACK1: {ack1}"
        print(f"[PASS] Reset rejected while HH active: ack={ack1}")

        # 6. Lower level smoothly to 50% and reset -> expect ACK_OK & AUTO_IDLE
        send_sensor(65.0, steps=10)
        telem = send_sensor(50.0, steps=20)
        assert telem is not None and telem["fsm_state"] == 5  # Must stay latched!
        cmd_payload = struct.pack(FMT_CMD, CMD_ACK_AND_RESET, 0, 0, 0.0, 102)
        uart_sock.sendall(encode_frame(OP_CMD, seq, cmd_payload))
        seq += 1
        ack2 = None
        telem_after = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (ack2 is None or telem_after is None):
            for op, _, pl in reader.poll_frames(timeout=0.05):
                if op == OP_CMD_ACK and len(pl) == 8:
                    ack2 = struct.unpack(FMT_CMD_ACK, pl)
                elif op == OP_TELEMETRY and len(pl) == 100:
                    t = decode_telemetry(pl)
                    if t["fsm_state"] == 1:
                        telem_after = t
        assert ack2 is not None and ack2[0] == 102 and ack2[2] == ACK_OK, f"Unexpected ACK2: {ack2}"
        assert telem_after is not None and telem_after["latched_faults"] == 0
        fault_gpio = query_renode_monitor(mon_sock, "sysbus.gpioPortD.FaultLED State")
        assert "False" in fault_gpio, f"Expected FaultLED False after reset, got: {fault_gpio!r}"
        print("[PASS] Manual reset verified: ACK_OK, AUTO_IDLE, FaultLED LOW")
        print("=== ALL RENODE SIL SMOKE TESTS PASSED ===")
        return 0
    finally:
        for s in (uart_sock, mon_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
            proc.wait(timeout=5.0)


if __name__ == "__main__":
    raise SystemExit(main())
