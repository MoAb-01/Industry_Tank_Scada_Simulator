"""Async 50 Hz closed-loop SIL Bridge between TankPlant, Renode USART2, and SCADA Backend.

Architecture:
- 50 Hz physics & TX loop: steps TankPlant every 20 ms, applies FaultInjector sensor
  and UART wire faults, sends COBS+CRC-32 OP_SENSOR_UPDATE over TCP to Renode USART2.
- Async RX loop: maintains auto-reconnecting TCP link to Renode USART2, decodes
  OP_TELEMETRY / OP_CMD_ACK / OP_PONG via FrameStreamDecoder, drives TankPlant
  actuators (`pump_cmd`, `valve_cmd`) directly from STM32F4 telemetry.
- Command RPC: `send_command()` transmits OP_CMD and awaits matching OP_CMD_ACK.
- 10 Hz + on-change telemetry stream: pushes JSON schema (docs/INTERFACE_CONTRACT.md)
  to SCADA Backend `ws://127.0.0.1:8010/ws/ingest` with automatic HTTP
  `POST /api/internal/ingest` fallback and auto-reconnect.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx
from websockets.asyncio.client import ClientConnection, connect as ws_connect

from .fault_injector import FaultInjector, SensorReading
from .ota_client import OtaConfig, OtaManager
from .physics import PlantConfig, PlantSnapshot, TankPlant
from .protocol import (
    OP_CMD_ACK,
    OP_OTA_ACK,
    OP_PONG,
    OP_TELEMETRY,
    CmdAckStatus,
    CmdType,
    Command,
    CommandAck,
    ControlMode,
    DecodedFrame,
    FrameStreamDecoder,
    FsmState,
    OtaAck,
    PingPong,
    SensorUpdate,
    Telemetry,
    TelemetryFlags,
    control_mode_name,
    decode_fault_flags,
    encode_cmd,
    encode_ping,
    encode_sensor_update,
    fsm_state_name,
)

logger = logging.getLogger(__name__)

THRESHOLD_INDEX_TO_KEY: dict[int, str] = {
    0: "ll",
    1: "l",
    2: "h",
    3: "hh",
}


@dataclass(slots=True)
class BridgeConfig:
    """Configuration for SILBridge."""

    renode_host: str = "127.0.0.1"
    renode_uart_port: int = 3456
    connect_renode: bool = True
    reconnect_interval_s: float = 0.5
    tick_hz: float = 50.0
    telemetry_stream_hz: float = 10.0
    backend_ws_url: Optional[str] = "ws://127.0.0.1:8010/ws/ingest"
    backend_http_url: Optional[str] = "http://127.0.0.1:8010/api/internal/ingest"
    enable_backend_stream: bool = True
    backend_reconnect_interval_s: float = 2.0
    initial_level_pct: float = 50.0
    seed: Optional[int] = None
    plant_config: Optional[PlantConfig] = None
    ota_config: Optional[OtaConfig] = None


TelemetryCallback = Callable[[Telemetry, PlantSnapshot], Any]


class SILBridge:
    """Real-time 50 Hz Software-in-the-Loop plant engine and Renode USART2 bridge."""

    def __init__(
        self,
        config: Optional[BridgeConfig] = None,
        *,
        plant: Optional[TankPlant] = None,
        fault_injector: Optional[FaultInjector] = None,
    ) -> None:
        self.config = config or BridgeConfig()
        self.dt_s: float = 1.0 / self.config.tick_hz
        self.dt_ms: int = int(round(self.dt_s * 1000.0))

        self.plant = plant or TankPlant(
            initial_level_pct=self.config.initial_level_pct,
            config=self.config.plant_config,
            seed=self.config.seed,
        )
        self.fault_injector = fault_injector or FaultInjector(seed=self.config.seed)
        self.decoder = FrameStreamDecoder()

        # Actuator commands driven by STM32F4 OP_TELEMETRY
        self.current_pump_cmd: bool = False
        self.current_valve_cmd: bool = False

        # Latest telemetry & sensor reading
        self.last_telemetry: Optional[Telemetry] = None
        self.last_telemetry_monotonic_ms: float = 0.0
        self.last_sensor_reading = SensorReading(
            level_pct=self.plant.true_level_pct,
            inflow_lps=0.0,
            outflow_lps=0.0,
            pressure_kpa=self.plant.true_pressure_kpa,
        )

        # Cached level thresholds (defaults match docs/INTERFACE_CONTRACT.md Section 1)
        self.thresholds: dict[str, float] = {
            "ll": 10.0,
            "l": 30.0,
            "h": 80.0,
            "hh": 92.0,
        }

        # Protocol TX/RX & timing stats
        self._seq: int = 0
        self._next_cmd_id: int = 1
        self.tx_frames: int = 0
        self.tx_dropped_frames: int = 0
        self.tx_corrupted_frames: int = 0
        self.measured_tick_hz: float = self.config.tick_hz

        # Renode TCP connection state
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._tx_lock = asyncio.Lock()
        self._connected_event = asyncio.Event()
        self._telemetry_event = asyncio.Event()
        self._immediate_ingest_event = asyncio.Event()

        # Pending RPC futures
        self._pending_acks: dict[int, asyncio.Future[CommandAck]] = {}
        self._pending_pongs: dict[int, asyncio.Future[int]] = {}
        self._telemetry_callbacks: list[TelemetryCallback] = []

        # Backend streaming state
        self._ws_conn: Optional[ClientConnection] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self.backend_ws_connected: bool = False
        self.backend_tx_ws_count: int = 0
        self.backend_tx_http_count: int = 0
        self.backend_tx_errors: int = 0

        # Task lifecycle
        self._running: bool = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._last_change_signature: Optional[tuple[int, int, int, int, int]] = None

        # Chunked wireless/remote OTA manager sharing live USART2 link
        self.ota_manager = OtaManager(self, config=self.config.ota_config)

    @property
    def renode_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def is_running(self) -> bool:
        return self._running

    def add_telemetry_callback(self, callback: TelemetryCallback) -> None:
        """Register callback invoked whenever a valid OP_TELEMETRY frame arrives."""
        self._telemetry_callbacks.append(callback)

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return seq

    def _alloc_cmd_id(self) -> int:
        cmd_id = self._next_cmd_id
        self._next_cmd_id = (self._next_cmd_id + 1) & 0xFFFFFFFF
        if self._next_cmd_id == 0:
            self._next_cmd_id = 1
        return cmd_id

    async def start(self) -> None:
        """Start background physics, Renode UART RX/reconnect, and backend ingestion tasks."""
        if self._running:
            return
        self._running = True

        if self.config.enable_backend_stream and self.config.backend_http_url:
            self._http_client = httpx.AsyncClient(timeout=0.5)

        self._tasks = [
            asyncio.create_task(self._physics_tx_loop(), name="sil_physics_tx_50hz"),
        ]
        if self.config.connect_renode:
            self._tasks.append(
                asyncio.create_task(self._uart_rx_loop(), name="sil_renode_uart_rx")
            )
        if self.config.enable_backend_stream and (
            self.config.backend_ws_url or self.config.backend_http_url
        ):
            self._tasks.append(
                asyncio.create_task(self._backend_stream_loop(), name="sil_backend_ingest")
            )

    async def stop(self) -> None:
        """Stop all background tasks and cleanly release sockets and HTTP clients."""
        if not self._running:
            return
        self._running = False

        await self.ota_manager.stop()

        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        await self._disconnect_renode("SILBridge stopping")
        await self._close_backend_ws()
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def __aenter__(self) -> "SILBridge":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()

    async def wait_for_connection(self, timeout_s: float = 10.0) -> bool:
        """Wait until connected to Renode USART2 TCP server."""
        if self.renode_connected:
            return True
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            return False

    async def wait_for_telemetry(
        self,
        predicate: Optional[Callable[[Telemetry], bool]] = None,
        timeout_s: float = 10.0,
    ) -> Telemetry:
        """Wait until an OP_TELEMETRY frame arrives satisfying `predicate` (if provided)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        while True:
            tel = self.last_telemetry
            if tel is not None and (predicate is None or predicate(tel)):
                return tel

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for matching OP_TELEMETRY frame")

            self._telemetry_event.clear()
            await asyncio.wait_for(self._telemetry_event.wait(), timeout=remaining)

    def reset_plant(
        self,
        initial_level_pct: float = 50.0,
        *,
        reset_clock: bool = False,
    ) -> PlantSnapshot:
        """Reset TankPlant volume and actuator flows."""
        snap = self.plant.reset(initial_level_pct=initial_level_pct, reset_clock=reset_clock)
        self.last_sensor_reading = SensorReading(
            level_pct=snap.measured_level_pct,
            inflow_lps=snap.measured_inflow_lps,
            outflow_lps=snap.measured_outflow_lps,
            pressure_kpa=snap.measured_pressure_kpa,
        )
        self._immediate_ingest_event.set()
        return snap

    def notify_state_change(self) -> None:
        """Trigger an immediate telemetry push to SCADA Backend on fault or state change."""
        self._immediate_ingest_event.set()

    async def _write_raw(self, data: bytes, timeout_s: float = 0.25) -> bool:
        """Thread/task-safe raw TCP write to Renode USART2."""
        async with self._tx_lock:
            writer = self._writer
            if writer is None or writer.is_closing():
                return False
            try:
                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=timeout_s)
                return True
            except Exception as exc:
                logger.warning("Renode UART write failed: %s", exc)
                await self._disconnect_renode(f"Write error: {exc}", hold_lock=True)
                return False

    async def _disconnect_renode(self, reason: str, *, hold_lock: bool = False) -> None:
        """Close Renode TCP socket and fail any pending command/ping futures."""
        self._connected_event.clear()
        self.current_pump_cmd = False
        self.current_valve_cmd = False
        self.decoder.reset_buffer()

        writer = self._writer
        self._writer = None
        self._reader = None

        if writer is not None:
            try:
                writer.close()
                if not hold_lock:
                    await writer.wait_closed()
            except Exception:
                pass

        err = ConnectionError(f"Renode UART disconnected: {reason}")
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.set_exception(err)
        self._pending_acks.clear()

        for fut in list(self._pending_pongs.values()):
            if not fut.done():
                fut.set_exception(err)
        self._pending_pongs.clear()

    async def _physics_tx_loop(self) -> None:
        """Drift-compensated 50 Hz physics solver and OP_SENSOR_UPDATE transmitter."""
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        last_step_t = next_tick

        while self._running:
            now = loop.time()
            actual_dt = now - last_step_t
            if actual_dt > 1e-4:
                inst_hz = 1.0 / actual_dt
                self.measured_tick_hz = 0.9 * self.measured_tick_hz + 0.1 * inst_hz
            last_step_t = now

            snap = self.plant.step(
                pump_cmd=self.current_pump_cmd,
                valve_cmd=self.current_valve_cmd,
                dry_supply=self.fault_injector.dry_supply,
                pipe_burst_lps=self.fault_injector.pipe_burst_lps,
                dt_s=self.dt_s,
            )

            reading = self.fault_injector.apply_sensor_faults(
                measured_level_pct=snap.measured_level_pct,
                measured_inflow_lps=snap.measured_inflow_lps,
                measured_outflow_lps=snap.measured_outflow_lps,
                measured_pressure_kpa=snap.measured_pressure_kpa,
                dt_ms=self.dt_ms,
            )
            self.last_sensor_reading = reading

            if self.renode_connected:
                update = SensorUpdate(
                    plant_time_ms=snap.plant_time_ms,
                    level_pct=reading.level_pct,
                    inflow_lps=reading.inflow_lps,
                    outflow_lps=reading.outflow_lps,
                    pressure_kpa=reading.pressure_kpa,
                    plant_flags=0,
                )
                clean_frame = encode_sensor_update(update, seq=self._next_seq())
                flips_before = self.fault_injector.injected_bit_flips
                wire_frame = self.fault_injector.apply_wire_faults(clean_frame)

                if wire_frame is None:
                    self.tx_dropped_frames += 1
                else:
                    if self.fault_injector.injected_bit_flips > flips_before:
                        self.tx_corrupted_frames += 1
                    sent = await self._write_raw(wire_frame)
                    if sent:
                        self.tx_frames += 1

            next_tick += self.dt_s
            sleep_s = next_tick - loop.time()
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)
            else:
                # Avoid burst catch-up if system paused for > 5 ticks
                if -sleep_s > 5.0 * self.dt_s:
                    next_tick = loop.time()
                await asyncio.sleep(0)

    async def _uart_rx_loop(self) -> None:
        """Auto-reconnecting TCP client reading STM32F4 frames from Renode USART2."""
        while self._running:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.config.renode_host, self.config.renode_uart_port),
                    timeout=2.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "Waiting for Renode USART2 at %s:%d (%s)",
                    self.config.renode_host,
                    self.config.renode_uart_port,
                    exc,
                )
                await asyncio.sleep(self.config.reconnect_interval_s)
                continue

            self._reader = reader
            self._writer = writer
            self.decoder.reset_buffer()
            self._connected_event.set()
            logger.info(
                "Connected to Renode USART2 at %s:%d",
                self.config.renode_host,
                self.config.renode_uart_port,
            )

            try:
                while self._running:
                    chunk = await reader.read(4096)
                    if not chunk:
                        logger.warning("Renode USART2 TCP connection closed by peer")
                        break
                    frames = self.decoder.feed(chunk)
                    for frame in frames:
                        self._handle_decoded_frame(frame)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Renode USART2 RX error: %s", exc)
            finally:
                await self._disconnect_renode("RX loop ended")

            if self._running:
                await asyncio.sleep(self.config.reconnect_interval_s)

    def _handle_decoded_frame(self, frame: DecodedFrame) -> None:
        """Dispatch validated STM32F4 frame."""
        if frame.opcode == OP_TELEMETRY and isinstance(frame.message, Telemetry):
            tel = frame.message
            self.last_telemetry = tel
            self.last_telemetry_monotonic_ms = time.monotonic() * 1000.0

            # Drive physics plant directly from STM32F4 hardware-mirrored actuator commands
            self.current_pump_cmd = bool(tel.pump_cmd)
            self.current_valve_cmd = bool(tel.valve_cmd)

            self._telemetry_event.set()

            sig = (
                tel.fsm_state,
                tel.active_faults,
                tel.latched_faults,
                tel.pump_cmd,
                tel.valve_cmd,
            )
            if sig != self._last_change_signature:
                self._last_change_signature = sig
                self._immediate_ingest_event.set()

            for cb in self._telemetry_callbacks:
                try:
                    cb(tel, self.plant.last_snapshot)
                except Exception:
                    logger.exception("Telemetry callback raised exception")

        elif frame.opcode == OP_CMD_ACK and isinstance(frame.message, CommandAck):
            ack = frame.message
            fut = self._pending_acks.get(ack.cmd_id)
            if fut is not None and not fut.done():
                fut.set_result(ack)

        elif frame.opcode == OP_PONG and isinstance(frame.message, PingPong):
            token = frame.message.token
            fut = self._pending_pongs.get(token)
            if fut is not None and not fut.done():
                fut.set_result(token)

        elif frame.opcode == OP_OTA_ACK and isinstance(frame.message, OtaAck):
            self.ota_manager.on_ota_ack(frame.message)

    async def send_ota_frame(
        self,
        wire_frame: bytes,
        *,
        apply_wire_faults: bool = True,
    ) -> str:
        """Transmit an encoded COBS+CRC-32 OTA frame over USART2.

        Applies FaultInjector wire corruption when `apply_wire_faults=True` so
        chunk retransmission can be verified under realistic noisy UART links.
        Returns 'sent', 'dropped', or 'error'.
        """
        if not self.renode_connected:
            return "error"

        frame_to_send: Optional[bytes] = wire_frame
        if apply_wire_faults:
            flips_before = self.fault_injector.injected_bit_flips
            frame_to_send = self.fault_injector.apply_wire_faults(wire_frame)
            if frame_to_send is None:
                self.tx_dropped_frames += 1
                return "dropped"
            if self.fault_injector.injected_bit_flips > flips_before:
                self.tx_corrupted_frames += 1

        sent = await self._write_raw(frame_to_send)
        if sent:
            self.tx_frames += 1
            return "sent"
        return "error"

    async def send_command(
        self,
        cmd_type: int,
        param_u8: int = 0,
        param_f32: float = 0.0,
        timeout_s: float = 2.0,
    ) -> CommandAck:
        """Send OP_CMD to STM32F4 and await matching OP_CMD_ACK."""
        if not self.renode_connected:
            raise ConnectionError("Not connected to Renode USART2")

        cmd_id = self._alloc_cmd_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[CommandAck] = loop.create_future()
        self._pending_acks[cmd_id] = fut

        cmd = Command(
            cmd_type=int(cmd_type),
            param_u8=int(param_u8),
            param_f32=float(param_f32),
            cmd_id=cmd_id,
        )
        wire_frame = encode_cmd(cmd, seq=self._next_seq())

        try:
            sent = await self._write_raw(wire_frame)
            if not sent:
                raise ConnectionError("Failed to transmit OP_CMD to Renode USART2")
            self.tx_frames += 1

            ack = await asyncio.wait_for(fut, timeout=timeout_s)

            # Mirror accepted threshold changes locally for JSON telemetry
            if (
                int(cmd_type) == int(CmdType.SET_THRESHOLDS)
                and ack.status == int(CmdAckStatus.OK)
            ):
                key = THRESHOLD_INDEX_TO_KEY.get(int(param_u8))
                if key is not None:
                    self.thresholds[key] = float(param_f32)

            return ack
        finally:
            self._pending_acks.pop(cmd_id, None)

    async def send_ping(
        self,
        token: Optional[int] = None,
        timeout_s: float = 2.0,
    ) -> tuple[int, float]:
        """Send OP_PING and wait for matching OP_PONG, returning (token, rtt_ms)."""
        if not self.renode_connected:
            raise ConnectionError("Not connected to Renode USART2")

        ping_token = (
            int(token) & 0xFFFFFFFF
            if token is not None
            else (int(time.monotonic() * 1_000_000) & 0xFFFFFFFF)
        )
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[int] = loop.create_future()
        self._pending_pongs[ping_token] = fut

        wire_frame = encode_ping(ping_token, seq=self._next_seq())
        t0 = time.perf_counter()
        try:
            sent = await self._write_raw(wire_frame)
            if not sent:
                raise ConnectionError("Failed to transmit OP_PING to Renode USART2")
            self.tx_frames += 1
            echoed = await asyncio.wait_for(fut, timeout=timeout_s)
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            return echoed, rtt_ms
        finally:
            self._pending_pongs.pop(ping_token, None)

    async def _close_backend_ws(self) -> None:
        self.backend_ws_connected = False
        ws = self._ws_conn
        self._ws_conn = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _backend_stream_loop(self) -> None:
        """Stream JSON telemetry at 10 Hz (+ immediate on state/fault change) to SCADA Backend."""
        stream_period_s = 1.0 / self.config.telemetry_stream_hz
        last_ws_attempt = -self.config.backend_reconnect_interval_s

        while self._running:
            try:
                await asyncio.wait_for(
                    self._immediate_ingest_event.wait(),
                    timeout=stream_period_s,
                )
                self._immediate_ingest_event.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

            if not self._running:
                break

            payload = self.build_ingest_payload()

            # 1. Try primary WebSocket ingest
            ws_sent = False
            if self.config.backend_ws_url:
                now = time.monotonic()
                if self._ws_conn is None and (
                    now - last_ws_attempt >= self.config.backend_reconnect_interval_s
                ):
                    last_ws_attempt = now
                    try:
                        self._ws_conn = await asyncio.wait_for(
                            ws_connect(self.config.backend_ws_url),
                            timeout=1.0,
                        )
                        self.backend_ws_connected = True
                        logger.info("Connected to SCADA Backend WS %s", self.config.backend_ws_url)
                    except Exception:
                        self._ws_conn = None
                        self.backend_ws_connected = False

                if self._ws_conn is not None:
                    try:
                        await asyncio.wait_for(
                            self._ws_conn.send(json.dumps(payload)),
                            timeout=0.5,
                        )
                        self.backend_tx_ws_count += 1
                        ws_sent = True
                    except Exception:
                        await self._close_backend_ws()

            # 2. Automatic HTTP POST fallback when WS unavailable
            if not ws_sent and self.config.backend_http_url and self._http_client is not None:
                try:
                    resp = await self._http_client.post(
                        self.config.backend_http_url,
                        json=payload,
                    )
                    if resp.status_code < 400:
                        self.backend_tx_http_count += 1
                    else:
                        self.backend_tx_errors += 1
                except Exception:
                    self.backend_tx_errors += 1

    def get_protocol_stats(self) -> dict[str, int]:
        """Return host & MCU protocol counters."""
        tel = self.last_telemetry
        return {
            "rx_ok_frames": self.decoder.rx_ok_frames,
            "rx_crc_errors": self.decoder.rx_crc_errors,
            "rx_cobs_errors": self.decoder.rx_cobs_errors,
            "host_rx_ok_frames": self.decoder.rx_ok_frames,
            "host_rx_crc_errors": self.decoder.total_rx_errors,
            "tx_frames": self.tx_frames,
            "tx_dropped_frames": self.tx_dropped_frames,
            "tx_corrupted_frames": self.tx_corrupted_frames,
            "injected_drops": self.fault_injector.injected_drops,
            "injected_bit_flips": self.fault_injector.injected_bit_flips,
            "mcu_rx_ok_frames": tel.rx_ok_frames if tel else 0,
            "mcu_rx_crc_errors": tel.rx_crc_errors if tel else 0,
        }

    def build_ingest_payload(self) -> dict[str, Any]:
        """Build exact Tier 2 -> Tier 3 JSON telemetry payload matching docs/INTERFACE_CONTRACT.md."""
        snap = self.plant.last_snapshot
        tel = self.last_telemetry
        reading = self.last_sensor_reading

        return {
            "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "plant_ingest_monotonic_ms": round(time.monotonic() * 1000.0, 3),
            "plant_time_ms": snap.plant_time_ms,
            "mcu_uptime_ms": tel.mcu_uptime_ms if tel else 0,
            "fsm_state": fsm_state_name(tel.fsm_state) if tel else FsmState.INIT.name,
            "control_mode": control_mode_name(tel.control_mode) if tel else ControlMode.AUTO.name,
            "pump_cmd": bool(tel.pump_cmd) if tel else self.current_pump_cmd,
            "valve_cmd": bool(tel.valve_cmd) if tel else self.current_valve_cmd,
            "pump_actual_flow_lps": round(snap.q_in_lps, 4),
            "level_pct": round(tel.filtered_level_pct, 4) if tel else round(snap.true_level_pct, 4),
            "raw_level_pct": round(tel.raw_level_pct, 4) if tel else round(reading.level_pct, 4),
            "volume_l": round(snap.volume_l, 4),
            "dlevel_dt_lps": round(tel.dlevel_dt_lps, 4) if tel else round(snap.net_flow_lps, 4),
            "inflow_lps": round(tel.inflow_lps, 4) if tel else round(reading.inflow_lps, 4),
            "outflow_lps": round(tel.outflow_lps, 4) if tel else round(reading.outflow_lps, 4),
            "pressure_kpa": round(tel.pressure_kpa, 4) if tel else round(reading.pressure_kpa, 4),
            "setpoint_pct": round(tel.setpoint_pct, 4) if tel else 60.0,
            "thresholds": dict(self.thresholds),
            "active_faults": decode_fault_flags(tel.active_faults) if tel else [],
            "latched_faults": decode_fault_flags(tel.latched_faults) if tel else [],
            "active_fault_mask": tel.active_faults if tel else 0,
            "latched_fault_mask": tel.latched_faults if tel else 0,
            "pump_cycles": tel.pump_cycles if tel else 0,
            "pump_runtime_s": tel.pump_runtime_s if tel else 0,
            "valve_cycles": tel.valve_cycles if tel else 0,
            "valve_runtime_s": tel.valve_runtime_s if tel else 0,
            "anti_chatter_rem_s": tel.anti_chatter_rem_s if tel else 0,
            "diagnostics": {
                "control_wcet_cycles": tel.control_wcet_cycles if tel else 0,
                "control_last_cycles": tel.control_last_cycles if tel else 0,
                "control_wcet_us": round(tel.control_wcet_us, 3) if tel else 0.0,
                "control_max_jitter_us": tel.control_max_jitter_us if tel else 0,
                "control_loop_count": tel.control_loop_count if tel else 0,
                "rx_ok_frames": tel.rx_ok_frames if tel else 0,
                "rx_crc_errors": tel.rx_crc_errors if tel else 0,
                "host_rx_ok_frames": self.decoder.rx_ok_frames,
                "host_rx_crc_errors": self.decoder.total_rx_errors,
                "stack_hwm_safety": tel.stack_hwm_safety if tel else 0,
                "stack_hwm_control": tel.stack_hwm_control if tel else 0,
                "stack_hwm_filter": tel.stack_hwm_filter if tel else 0,
                "stack_hwm_comms": tel.stack_hwm_comms if tel else 0,
                "iwdg_ok": bool(tel.flags & int(TelemetryFlags.IWDG_OK)) if tel else False,
                "renode_connected": self.renode_connected,
            },
            "injected_faults": self.fault_injector.get_ingest_faults(),
        }

    def get_health(self) -> dict[str, Any]:
        """Payload for GET /health matching docs/INTERFACE_CONTRACT.md."""
        return {
            "status": "ok",
            "renode_connected": self.renode_connected,
            "sim_time_s": round(self.plant.sim_time_s, 4),
            "tick_hz": round(self.measured_tick_hz, 2),
            "active_faults": self.fault_injector.get_status(),
            "protocol_stats": self.get_protocol_stats(),
        }

    def get_state(self) -> dict[str, Any]:
        """Payload for GET /state matching docs/INTERFACE_CONTRACT.md."""
        return {
            "plant": self.plant.last_snapshot.to_dict(),
            "telemetry": self.build_ingest_payload(),
            "active_faults": self.fault_injector.get_status(),
            "protocol_stats": self.get_protocol_stats(),
        }
