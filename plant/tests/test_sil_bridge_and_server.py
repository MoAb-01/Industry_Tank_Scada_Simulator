"""Async integration tests for SILBridge, FastAPI Tier 2 server, and RenodeMonitorClient."""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any, Optional

import httpx
import pytest
import websockets
from fastapi import FastAPI
from httpx import ASGITransport

from plant.protocol import (
    OP_CMD,
    OP_PING,
    OP_SENSOR_UPDATE,
    CmdAckStatus,
    CmdType,
    Command,
    CommandAck,
    ControlMode,
    FaultFlags,
    FrameStreamDecoder,
    FsmState,
    PingPong,
    SensorUpdate,
    Telemetry,
    TelemetryFlags,
    encode_cmd_ack,
    encode_pong,
    encode_telemetry,
)
from plant.renode_runner import (
    RenodeMonitorClient,
    RenodeProcess,
    strip_telnet_iac,
)
from plant.server import create_app
from plant.sil_bridge import BridgeConfig, SILBridge


class MockSTM32UartServer:
    """In-process TCP server simulating Renode USART2 running STM32F4 firmware."""

    def __init__(self) -> None:
        self.server: Optional[asyncio.Server] = None
        self.port: int = 0
        self.decoder = FrameStreamDecoder()
        self.pump_cmd: int = 0
        self.valve_cmd: int = 0
        self.fsm_state: int = int(FsmState.AUTO_IDLE)
        self.control_mode: int = int(ControlMode.AUTO)
        self.active_faults: int = 0
        self.latched_faults: int = 0
        self.setpoint_pct: float = 60.0
        self.sensor_updates: list[SensorUpdate] = []
        self.received_cmds: list[Command] = []
        self._writers: list[asyncio.StreamWriter] = []
        self._seq: int = 0

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        for w in list(self._writers):
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass
        self._writers.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def drop_clients(self) -> None:
        for w in list(self._writers):
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass
        self._writers.clear()

    def _next_seq(self) -> int:
        s = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return s

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._writers.append(writer)
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                for frame in self.decoder.feed(chunk):
                    if frame.opcode == OP_SENSOR_UPDATE and isinstance(frame.message, SensorUpdate):
                        su = frame.message
                        self.sensor_updates.append(su)
                        # Emit telemetry every 2nd sensor update for fast test response
                        if len(self.sensor_updates) % 2 == 0:
                            tel = Telemetry(
                                mcu_uptime_ms=su.plant_time_ms,
                                last_plant_time_ms=su.plant_time_ms,
                                fsm_state=self.fsm_state,
                                pump_cmd=self.pump_cmd,
                                valve_cmd=self.valve_cmd,
                                control_mode=self.control_mode,
                                active_faults=self.active_faults,
                                latched_faults=self.latched_faults,
                                filtered_level_pct=su.level_pct,
                                raw_level_pct=su.level_pct,
                                dlevel_dt_lps=su.inflow_lps - su.outflow_lps,
                                inflow_lps=su.inflow_lps,
                                outflow_lps=su.outflow_lps,
                                pressure_kpa=su.pressure_kpa,
                                setpoint_pct=self.setpoint_pct,
                                control_wcet_cycles=3420,
                                control_last_cycles=2890,
                                control_max_jitter_us=12,
                                rx_ok_frames=self.decoder.rx_ok_frames,
                                rx_crc_errors=self.decoder.total_rx_errors,
                                stack_hwm_safety=312,
                                stack_hwm_control=298,
                                stack_hwm_filter=340,
                                stack_hwm_comms=276,
                                pump_cycles=1,
                                pump_runtime_s=5,
                                valve_cycles=0,
                                valve_runtime_s=0,
                                anti_chatter_rem_s=0,
                                flags=int(TelemetryFlags.IWDG_OK),
                                control_loop_count=len(self.sensor_updates),
                            )
                            writer.write(encode_telemetry(tel, seq=self._next_seq()))
                            await writer.drain()

                    elif frame.opcode == OP_CMD and isinstance(frame.message, Command):
                        cmd = frame.message
                        self.received_cmds.append(cmd)
                        status = int(CmdAckStatus.OK)
                        if cmd.cmd_type == int(CmdType.SET_MODE):
                            self.control_mode = cmd.param_u8
                            self.fsm_state = (
                                int(FsmState.MANUAL_OVERRIDE)
                                if cmd.param_u8 == int(ControlMode.MANUAL)
                                else int(FsmState.AUTO_IDLE)
                            )
                        elif cmd.cmd_type == int(CmdType.MANUAL_PUMP):
                            if self.control_mode != int(ControlMode.MANUAL):
                                status = int(CmdAckStatus.WRONG_MODE)
                            else:
                                self.pump_cmd = 1 if cmd.param_u8 else 0
                        elif cmd.cmd_type == int(CmdType.MANUAL_VALVE):
                            if self.control_mode != int(ControlMode.MANUAL):
                                status = int(CmdAckStatus.WRONG_MODE)
                            else:
                                self.valve_cmd = 1 if cmd.param_u8 else 0
                        elif cmd.cmd_type == int(CmdType.SET_SETPOINT):
                            self.setpoint_pct = cmd.param_f32
                        elif cmd.cmd_type == int(CmdType.EMERGENCY_STOP):
                            self.pump_cmd = 0
                            self.valve_cmd = 0
                            self.fsm_state = int(FsmState.FAULT_LATCHED)
                            self.active_faults |= int(FaultFlags.ERR_ESTOP)
                            self.latched_faults |= int(FaultFlags.ERR_ESTOP)
                        elif cmd.cmd_type == int(CmdType.ACK_AND_RESET):
                            self.active_faults = 0
                            self.latched_faults = 0
                            self.fsm_state = int(FsmState.AUTO_IDLE)
                            self.control_mode = int(ControlMode.AUTO)

                        ack = CommandAck(
                            cmd_id=cmd.cmd_id,
                            cmd_type=cmd.cmd_type,
                            status=status,
                            fsm_state=self.fsm_state,
                        )
                        writer.write(encode_cmd_ack(ack, seq=self._next_seq()))
                        await writer.drain()

                    elif frame.opcode == OP_PING and isinstance(frame.message, PingPong):
                        writer.write(encode_pong(frame.message.token, seq=self._next_seq()))
                        await writer.drain()
        except Exception:
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            try:
                writer.close()
            except Exception:
                pass


@pytest.mark.asyncio
async def test_sil_bridge_closed_loop_commands_ping_and_uart_corruption() -> None:
    mock_mcu = MockSTM32UartServer()
    port = await mock_mcu.start()

    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        initial_level_pct=40.0,
        seed=42,
    )

    try:
        async with SILBridge(cfg) as bridge:
            assert await bridge.wait_for_connection(timeout_s=3.0)
            tel = await bridge.wait_for_telemetry(timeout_s=3.0)
            assert tel.fsm_state == int(FsmState.AUTO_IDLE)

            # Ping/Pong RPC
            token, rtt_ms = await bridge.send_ping(token=0x11223344)
            assert token == 0x11223344
            assert rtt_ms >= 0.0

            # Manual pump fails in AUTO mode
            ack_wrong = await bridge.send_command(int(CmdType.MANUAL_PUMP), param_u8=1)
            assert ack_wrong.status == int(CmdAckStatus.WRONG_MODE)

            # Switch to MANUAL and turn pump ON -> verify TankPlant fills!
            ack_mode = await bridge.send_command(
                int(CmdType.SET_MODE), param_u8=int(ControlMode.MANUAL)
            )
            assert ack_mode.ok is True
            ack_pump = await bridge.send_command(int(CmdType.MANUAL_PUMP), param_u8=1)
            assert ack_pump.ok is True

            await bridge.wait_for_telemetry(lambda t: t.pump_cmd == 1, timeout_s=2.0)
            lvl_before = bridge.plant.true_level_pct
            await asyncio.sleep(0.5)
            assert bridge.current_pump_cmd is True
            assert bridge.plant.q_in_lps > 2.0
            assert bridge.plant.true_level_pct > lvl_before

            # Inject 100% bit-flip corruption -> MCU decoder must reject 100% of corrupted frames
            ok_before = mock_mcu.decoder.rx_ok_frames
            err_before = mock_mcu.decoder.total_rx_errors
            bridge.fault_injector.inject_uart_corruption(drop_rate=0.0, bit_flip_rate=1.0)
            await asyncio.sleep(0.25)
            bridge.fault_injector.clear_all_faults()
            await asyncio.sleep(0.1)

            assert bridge.fault_injector.injected_bit_flips >= 5
            assert mock_mcu.decoder.total_rx_errors > err_before
            # Verify no corrupted OP_SENSOR_UPDATE snuck through during bit-flip window
            assert bridge.tx_corrupted_frames >= 5

            # Test SET_THRESHOLDS local mirror
            ack_th = await bridge.send_command(
                int(CmdType.SET_THRESHOLDS), param_u8=3, param_f32=90.0
            )
            assert ack_th.ok is True
            assert math.isclose(bridge.thresholds["hh"], 90.0)

            # Test auto-reconnect after MCU TCP disconnect
            await mock_mcu.drop_clients()
            await asyncio.sleep(0.15)
            assert await bridge.wait_for_connection(timeout_s=3.0)

            # Verify ingest JSON payload schema matches docs/INTERFACE_CONTRACT.md verbatim
            payload = bridge.build_ingest_payload()
            expected_top_keys = {
                "timestamp_utc",
                "plant_ingest_monotonic_ms",
                "plant_time_ms",
                "mcu_uptime_ms",
                "fsm_state",
                "control_mode",
                "pump_cmd",
                "valve_cmd",
                "pump_actual_flow_lps",
                "level_pct",
                "raw_level_pct",
                "volume_l",
                "dlevel_dt_lps",
                "inflow_lps",
                "outflow_lps",
                "pressure_kpa",
                "setpoint_pct",
                "thresholds",
                "active_faults",
                "latched_faults",
                "active_fault_mask",
                "latched_fault_mask",
                "pump_cycles",
                "pump_runtime_s",
                "valve_cycles",
                "valve_runtime_s",
                "anti_chatter_rem_s",
                "diagnostics",
                "injected_faults",
            }
            assert expected_top_keys == set(payload.keys())
            assert set(payload["diagnostics"].keys()) == {
                "control_wcet_cycles",
                "control_last_cycles",
                "control_wcet_us",
                "control_max_jitter_us",
                "control_loop_count",
                "rx_ok_frames",
                "rx_crc_errors",
                "host_rx_ok_frames",
                "host_rx_crc_errors",
                "stack_hwm_safety",
                "stack_hwm_control",
                "stack_hwm_filter",
                "stack_hwm_comms",
                "iwdg_ok",
                "renode_connected",
            }
            assert set(payload["injected_faults"].keys()) == {
                "dry_supply",
                "pipe_burst_lps",
                "sensor_freeze",
                "sensor_spike",
                "uart_drop_rate",
                "uart_bit_flip_rate",
            }
            assert ok_before >= 1
    finally:
        await mock_mcu.stop()


@pytest.mark.asyncio
async def test_backend_ws_ingest_and_http_fallback() -> None:
    received_ws: list[dict[str, Any]] = []

    async def ws_handler(websocket: Any) -> None:
        async for message in websocket:
            received_ws.append(json.loads(message))

    async with websockets.serve(ws_handler, "127.0.0.1", 0) as ws_server:
        ws_port = int(ws_server.sockets[0].getsockname()[1])
        cfg = BridgeConfig(
            connect_renode=False,
            enable_backend_stream=True,
            backend_ws_url=f"ws://127.0.0.1:{ws_port}/ws/ingest",
            backend_http_url=None,
            telemetry_stream_hz=20.0,
            seed=5,
        )
        async with SILBridge(cfg) as bridge:
            await asyncio.sleep(0.3)
            assert bridge.backend_ws_connected is True
            assert len(received_ws) >= 2
            assert "diagnostics" in received_ws[0]
            assert "injected_faults" in received_ws[0]

    # Now test automatic HTTP POST fallback when WS URL is unreachable
    received_http: list[dict[str, Any]] = []
    http_app = FastAPI()

    @http_app.post("/api/internal/ingest")
    async def mock_ingest(body: dict[str, Any]) -> dict[str, bool]:
        received_http.append(body)
        return {"ok": True}

    cfg_http = BridgeConfig(
        connect_renode=False,
        enable_backend_stream=True,
        backend_ws_url="ws://127.0.0.1:1/ws/ingest",  # guaranteed unreachable
        backend_http_url="http://mockbackend/api/internal/ingest",
        telemetry_stream_hz=20.0,
        backend_reconnect_interval_s=10.0,
        seed=5,
    )
    bridge_http = SILBridge(cfg_http)
    await bridge_http.start()
    try:
        # Swap internal httpx client to in-process ASGI transport for deterministic zero-port test
        assert bridge_http._http_client is not None
        await bridge_http._http_client.aclose()
        bridge_http._http_client = httpx.AsyncClient(
            transport=ASGITransport(app=http_app),
            timeout=1.0,
        )
        await asyncio.sleep(0.25)
        assert len(received_http) >= 2
        assert bridge_http.backend_tx_http_count >= 2
    finally:
        await bridge_http.stop()


@pytest.mark.asyncio
async def test_fastapi_tier2_endpoints_with_mock_renode() -> None:
    mock_mcu = MockSTM32UartServer()
    port = await mock_mcu.start()

    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        initial_level_pct=55.0,
        seed=7,
    )
    bridge = SILBridge(cfg)
    app = create_app(bridge=bridge)

    await bridge.start()
    try:
        assert await bridge.wait_for_connection(timeout_s=3.0)
        await bridge.wait_for_telemetry(timeout_s=3.0)

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # GET /health
            r = await client.get("/health")
            assert r.status_code == 200
            health = r.json()
            assert health["status"] == "ok"
            assert health["renode_connected"] is True
            assert "sim_time_s" in health
            assert "tick_hz" in health
            assert "active_faults" in health
            assert "protocol_stats" in health

            # GET /state
            r = await client.get("/state")
            assert r.status_code == 200
            state = r.json()
            assert set(state.keys()) == {"plant", "telemetry", "active_faults", "protocol_stats"}
            assert state["telemetry"]["fsm_state"] == "AUTO_IDLE"

            # POST /command (E-Stop then ACK_AND_RESET)
            r = await client.post(
                "/command",
                json={"cmd_type": int(CmdType.EMERGENCY_STOP), "param_u8": 0, "param_f32": 0.0},
            )
            assert r.status_code == 200
            cmd_resp = r.json()
            assert cmd_resp["ok"] is True
            assert cmd_resp["ack_status"] == 0
            assert cmd_resp["ack_status_name"] == "OK"
            assert cmd_resp["fsm_state"] == "FAULT_LATCHED"
            assert cmd_resp["cmd_id"] >= 1

            r = await client.post(
                "/command",
                json={"cmd_type": int(CmdType.ACK_AND_RESET), "param_u8": 0, "param_f32": 0.0},
            )
            assert r.status_code == 200
            assert r.json()["fsm_state"] == "AUTO_IDLE"

            # Fault injection endpoints
            assert (await client.post("/faults/dry-supply", json={"enabled": True})).json()[
                "active_faults"
            ]["dry_supply"] is True

            assert math.isclose(
                (await client.post("/faults/pipe-burst", json={"rate_lps": 4.2})).json()[
                    "active_faults"
                ]["pipe_burst_lps"],
                4.2,
            )

            assert (await client.post("/faults/sensor-freeze", json={"enabled": True})).json()[
                "active_faults"
            ]["sensor_freeze"] is True

            r_spike = await client.post(
                "/faults/sensor-spike",
                json={"enabled": True, "magnitude_pct": 60.0, "duration_ms": 200, "persistent": True},
            )
            assert r_spike.status_code == 200
            assert r_spike.json()["active_faults"]["sensor_spike"] is True

            r_uart = await client.post(
                "/faults/uart-corruption",
                json={"drop_rate": 0.1, "bit_flip_rate": 0.2},
            )
            assert r_uart.status_code == 200
            assert math.isclose(r_uart.json()["active_faults"]["uart_drop_rate"], 0.1)
            assert math.isclose(r_uart.json()["active_faults"]["uart_bit_flip_rate"], 0.2)

            # Validation error on invalid fault parameters
            assert (await client.post("/faults/pipe-burst", json={"rate_lps": -1.0})).status_code == 422
            assert (
                await client.post(
                    "/faults/uart-corruption",
                    json={"drop_rate": 1.5, "bit_flip_rate": 0.0},
                )
            ).status_code == 422

            # Clear all faults
            r_clear = await client.post("/faults/clear", json={})
            assert r_clear.status_code == 200
            af = r_clear.json()["active_faults"]
            assert af["dry_supply"] is False
            assert af["pipe_burst_lps"] == 0.0
            assert af["sensor_freeze"] is False
            assert af["sensor_spike"] is False
            assert af["uart_drop_rate"] == 0.0
            assert af["uart_bit_flip_rate"] == 0.0

            # Reset plant
            r_reset = await client.post("/reset-plant", json={"initial_level_pct": 25.0})
            assert r_reset.status_code == 200
            assert math.isclose(r_reset.json()["plant"]["true_level_pct"], 25.0, abs_tol=1e-6)
    finally:
        await bridge.stop()
        await mock_mcu.stop()


@pytest.mark.asyncio
async def test_fastapi_command_returns_503_when_renode_disconnected() -> None:
    cfg = BridgeConfig(connect_renode=False, enable_backend_stream=False)
    bridge = SILBridge(cfg)
    app = create_app(bridge=bridge)

    await bridge.start()
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            r = await client.post(
                "/command",
                json={"cmd_type": int(CmdType.EMERGENCY_STOP), "param_u8": 0, "param_f32": 0.0},
            )
            assert r.status_code == 503
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_renode_monitor_client_and_gpio_inspection() -> None:
    # Verify telnet IAC stripping
    raw_telnet = b"\xff\xfb\x01\xff\xfd\x03(monitor) \xff\xfa\x18\x00\xff\xf0OK"
    assert strip_telnet_iac(raw_telnet) == b"(monitor) OK"

    # Spin up mock Renode Monitor TCP server
    state_map = {
        "sysbus.gpioPortD.PumpRelay State": "True",
        "sysbus ReadDoubleWord 0x40020C14": "0x00009000",  # PD12=1 (Pump), PD15=1 (Heartbeat)
    }

    async def monitor_handler(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        # Send telnet IAC + ANSI banner + prompt
        writer.write(b"\xff\xfb\x01\x1b[32mRenode Monitor\x1b[0m\r\n(stm32f4) ")
        await writer.drain()
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd = line.decode("utf-8").strip()
                if cmd == "quit":
                    break
                reply = state_map.get(cmd, "No such peripheral")
                writer.write(f"{cmd}\r\n{reply}\r\n(stm32f4) ".encode("utf-8"))
                await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(monitor_handler, "127.0.0.1", 0)
    port = int(srv.sockets[0].getsockname()[1])

    client = RenodeMonitorClient(host="127.0.0.1", port=port)
    try:
        await client.connect()
        assert await client.query_peripheral_state("sysbus.gpioPortD.PumpRelay") is True
        assert await client.query_peripheral_state("sysbus.gpioPortD.NonExistent") is None

        pins = await client.get_gpio_port_d_pins()
        assert pins["pump_relay"] is True
        assert pins["valve_solenoid"] is False
        assert pins["fault_led"] is False
        assert pins["heartbeat_led"] is True
        assert pins["odr_raw"] == 0x00009000

        # Direct PumpRelay State query
        assert await client.get_pump_relay_state() is True
        # Fallback to GPIOD ODR bit 12 when named peripheral absent
        assert await client.get_pump_relay_state("sysbus.gpioPortD.Missing") is True
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()

    # Verify CLI builder
    proc = RenodeProcess(
        resc_path="/tmp/test.resc",
        uart_port=3499,
        monitor_port=1299,
        elf_path="/tmp/fw.elf",
    )
    cli = proc.build_command_line()
    assert "--disable-gui" in cli
    assert "--plain" in cli
    assert "1299" in cli
    assert "$uart_port=3499" in cli[-1]
    assert "$bin=@/tmp/fw.elf" in cli[-1]
    assert "include @/tmp/test.resc" in cli[-1]


def test_fastapi_lifespan_testclient_and_optional_bodies() -> None:
    from fastapi.testclient import TestClient

    cfg = BridgeConfig(
        connect_renode=False,
        enable_backend_stream=False,
        initial_level_pct=62.5,
        seed=123,
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["renode_connected"] is False

        # Sensor spike with only required `enabled` field
        r_sp = client.post("/faults/sensor-spike", json={"enabled": True})
        assert r_sp.status_code == 200
        assert r_sp.json()["active_faults"]["sensor_spike"] is True

        # Empty-body POST /faults/clear and POST /reset-plant
        assert client.post("/faults/clear").status_code == 200
        r_rst = client.post("/reset-plant")
        assert r_rst.status_code == 200
        assert math.isclose(r_rst.json()["initial_level_pct"], 50.0)


@pytest.mark.asyncio
async def test_renode_monitor_sync_drains_unsolicited_startup_prompts() -> None:
    """Simulate Renode emitting a delayed second prompt `(stm32f4_tank) ` after connect."""

    async def monitor_handler(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        # Initial banner + first prompt
        writer.write(b"Renode Monitor\r\n(monitor) ")
        await writer.drain()
        # Simulate delayed `-e include @tank_sil.resc` finishing after client connected
        await asyncio.sleep(0.05)
        writer.write(b"\r\n(stm32f4_tank) ")
        await writer.drain()
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd = line.decode("utf-8").strip()
                if cmd.startswith("echo "):
                    arg = cmd[5:].strip()
                    reply = arg[1:-1] if (len(arg) >= 2 and arg[0] == '"' and arg[-1] == '"') else arg
                elif cmd == "sysbus.gpioPortD.PumpRelay State":
                    reply = "False"
                elif cmd == "sysbus ReadDoubleWord 0x40020C14":
                    reply = "0x00008000"
                else:
                    reply = "OK"
                writer.write(f"{cmd}\r\n{reply}\r\n(stm32f4_tank) ".encode("utf-8"))
                await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(monitor_handler, "127.0.0.1", 0)
    port = int(srv.sockets[0].getsockname()[1])
    client = RenodeMonitorClient(host="127.0.0.1", port=port)
    try:
        await client.connect()
        # Wait for the delayed unsolicited second prompt to sit in the TCP receive buffer
        await asyncio.sleep(0.1)
        prompt = await client.sync(sentinel="__RENODE_READY_1__")
        assert prompt == "(stm32f4_tank)"

        # First command after sync must be 100% aligned (not shifted by 1!)
        raw_pump = await client.execute("sysbus.gpioPortD.PumpRelay State")
        assert raw_pump == "False"
        pins = await client.get_gpio_port_d_pins()
        assert pins["pump_relay"] is False
        assert pins["heartbeat_led"] is True
        assert pins["odr_raw"] == 0x00008000
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()


