"""Comprehensive tests for Tier 2 OTA wire protocol, OtaManager retransmission, and server routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import random
import struct
from typing import Optional

import httpx
import pytest
from httpx import ASGITransport

from plant.ota_client import OtaConfig
from plant.protocol import (
    OP_OTA_ABORT,
    OP_OTA_ACK,
    OP_OTA_BEGIN,
    OP_OTA_CHUNK,
    OP_OTA_FINALIZE,
    OP_OTA_QUERY,
    OP_SENSOR_UPDATE,
    OTA_CHUNK_MAX_DATA,
    OTA_SLOT_MAX_SIZE,
    STRUCT_OTA_ACK,
    STRUCT_OTA_BEGIN,
    STRUCT_OTA_CHUNK_HDR,
    STRUCT_OTA_FINALIZE,
    ControlMode,
    FrameStreamDecoder,
    FrameValidationError,
    FsmState,
    OtaAbort,
    OtaAck,
    OtaBegin,
    OtaChunk,
    OtaFinalize,
    OtaQuery,
    OtaState,
    OtaStatus,
    SensorUpdate,
    Telemetry,
    TelemetryFlags,
    crc32_ieee,
    encode_ota_abort,
    encode_ota_ack,
    encode_ota_begin,
    encode_ota_chunk,
    encode_ota_finalize,
    encode_ota_query,
    encode_telemetry,
    pack_ota_ack,
    pack_ota_begin,
    pack_ota_chunk,
    pack_ota_finalize,
    parse_semver,
    unpack_ota_ack,
    unpack_ota_begin,
    unpack_ota_chunk,
    unpack_ota_finalize,
    validate_arm_image,
)
from plant.server import create_app
from plant.sil_bridge import BridgeConfig, SILBridge


def make_valid_arm_firmware(size: int = 3072, seed_byte: int = 0xA5) -> bytes:
    """Build a synthetic STM32F407VG firmware binary with valid Active Slot vector table."""
    assert 256 <= size <= OTA_SLOT_MAX_SIZE
    buf = bytearray(size)
    # Word 0: Initial MSP = 0x20020000 (top of 128 KB SRAM, 4-byte aligned)
    # Word 1: Reset_Handler = 0x08020101 (inside Sector 5 0x08020000..0x08040000, Thumb bit set)
    struct.pack_into("<II", buf, 0, 0x2002_0000, 0x0802_0101)
    for i in range(8, size):
        buf[i] = (seed_byte + i * 31) & 0xFF
    return bytes(buf)


class MockOtaSTM32Server:
    """In-process TCP mock simulating STM32F407VG dual-slot bootloader + OTA over USART2."""

    def __init__(
        self,
        *,
        initial_version: tuple[int, int, int] = (1, 0, 0),
        ack_drop_rate: float = 0.0,
        chunk_delay_s: float = 0.0,
        seed: int = 1234,
    ) -> None:
        self.server: Optional[asyncio.Server] = None
        self.port: int = 0
        self.decoder = FrameStreamDecoder()
        self._writers: list[asyncio.StreamWriter] = []
        self._seq: int = 0
        self._rng = random.Random(seed)

        # Simulated Tank FSM & actuators
        self.fsm_state: int = int(FsmState.AUTO_IDLE)
        self.pump_cmd: int = 0
        self.valve_cmd: int = 0
        self.sensor_updates_rx: int = 0
        self.uptime_ms: int = 10_000

        # Dual-slot Flash & Bootloader state
        init_img = make_valid_arm_firmware(1024, seed_byte=0x10)
        self.active_image: bytes = init_img
        self.active_version: tuple[int, int, int] = initial_version
        self.active_crc32: int = crc32_ieee(init_img)
        self.active_sha256: bytes = hashlib.sha256(init_img).digest()

        self.backup_image: Optional[bytes] = None
        self.backup_version: Optional[tuple[int, int, int]] = None

        self.ota_state: int = int(OtaState.CONFIRMED)
        self.boot_attempts: int = 0
        self.rollback_count: int = 0

        # Active staging session
        self._staging_buf: bytearray = bytearray()
        self._expected_size: int = 0
        self._expected_crc: int = 0
        self._expected_sha: bytes = b""
        self._target_ver: tuple[int, int, int] = (0, 0, 0)
        self._next_offset: int = 0
        self._prior_state: int = int(OtaState.CONFIRMED)

        # Fault & test hooks
        self.ack_drop_rate: float = ack_drop_rate
        self.chunk_delay_s: float = chunk_delay_s
        self.simulate_bad_boot: bool = False
        self.reboot_delay_s: float = 0.08
        self.abort_frames_rx: int = 0
        self.duplicate_chunks_rx: int = 0
        self.reboot_count: int = 0
        self._rebooting: bool = False

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        self.port = int(self.server.sockets[0].getsockname()[1])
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

    def _next_seq(self) -> int:
        s = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return s

    def _build_ack(self, req_opcode: int, status: int) -> OtaAck:
        return OtaAck(
            req_opcode=req_opcode,
            status=status,
            ota_state=self.ota_state,
            reserved=0,
            next_offset=self._next_offset,
            active_crc32=self.active_crc32,
            ver_major=self.active_version[0],
            ver_minor=self.active_version[1],
            ver_patch=self.active_version[2],
            boot_attempts=self.boot_attempts,
            rollback_count=self.rollback_count,
            reserved2=0,
            active_sha256_prefix=self.active_sha256[:8],
        )

    async def _send_ack(self, writer: asyncio.StreamWriter, req_opcode: int, status: int) -> None:
        if (
            self.ack_drop_rate > 0.0
            and req_opcode in (OP_OTA_BEGIN, OP_OTA_CHUNK, OP_OTA_FINALIZE)
            and self._rng.random() < self.ack_drop_rate
        ):
            return
        ack = self._build_ack(req_opcode, status)
        writer.write(encode_ota_ack(ack, seq=self._next_seq()))
        await writer.drain()

    async def _simulate_bootloader_reboot(self) -> None:
        self._rebooting = True
        self.reboot_count += 1
        await asyncio.sleep(self.reboot_delay_s)

        # Sector 5 -> Sector 7 backup, Sector 6 -> Sector 5 install
        self.backup_image = self.active_image
        self.backup_version = self.active_version

        staged_bytes = bytes(self._staging_buf[: self._expected_size])
        self.uptime_ms = 50  # Reset MCU uptime

        if self.simulate_bad_boot:
            # Simulate 3 failed boot attempts -> bootloader restores Sector 7 -> Sector 5
            self.boot_attempts = 3
            self.rollback_count += 1
            self.active_image = self.backup_image
            self.active_version = self.backup_version
            self.active_crc32 = crc32_ieee(self.active_image)
            self.active_sha256 = hashlib.sha256(self.active_image).digest()
            self.ota_state = int(OtaState.ROLLED_BACK)
            self._next_offset = 0
        else:
            self.active_image = staged_bytes
            self.active_version = self._target_ver
            self.active_crc32 = crc32_ieee(staged_bytes)
            self.active_sha256 = hashlib.sha256(staged_bytes).digest()
            self.boot_attempts = 1
            self.ota_state = int(OtaState.PENDING_CONFIRM)
            self._next_offset = 0
            # Brief self-test before confirming boot
            await asyncio.sleep(0.05)
            self.ota_state = int(OtaState.CONFIRMED)

        self._rebooting = False

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._writers.append(writer)
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                for frame in self.decoder.feed(data):
                    if self._rebooting:
                        # MCU ignores UART frames while bootloader is copying Flash
                        continue

                    if frame.opcode == OP_SENSOR_UPDATE and isinstance(frame.message, SensorUpdate):
                        self.sensor_updates_rx += 1
                        self.uptime_ms += 20
                        if self.sensor_updates_rx % 2 == 0:
                            su = frame.message
                            tel = Telemetry(
                                mcu_uptime_ms=self.uptime_ms,
                                last_plant_time_ms=su.plant_time_ms,
                                fsm_state=self.fsm_state,
                                pump_cmd=self.pump_cmd,
                                valve_cmd=self.valve_cmd,
                                control_mode=int(ControlMode.AUTO),
                                active_faults=0,
                                latched_faults=0,
                                filtered_level_pct=su.level_pct,
                                raw_level_pct=su.level_pct,
                                dlevel_dt_lps=0.0,
                                inflow_lps=su.inflow_lps,
                                outflow_lps=su.outflow_lps,
                                pressure_kpa=su.pressure_kpa,
                                setpoint_pct=60.0,
                                control_wcet_cycles=2100,
                                control_last_cycles=1950,
                                control_max_jitter_us=6,
                                rx_ok_frames=self.decoder.rx_ok_frames,
                                rx_crc_errors=self.decoder.total_rx_errors,
                                stack_hwm_safety=320,
                                stack_hwm_control=300,
                                stack_hwm_filter=340,
                                stack_hwm_comms=280,
                                pump_cycles=0,
                                pump_runtime_s=0,
                                valve_cycles=0,
                                valve_runtime_s=0,
                                anti_chatter_rem_s=0,
                                flags=int(TelemetryFlags.IWDG_OK),
                                control_loop_count=self.sensor_updates_rx,
                            )
                            writer.write(encode_telemetry(tel, seq=self._next_seq()))
                            await writer.drain()

                    elif frame.opcode == OP_OTA_QUERY:
                        await self._send_ack(writer, OP_OTA_QUERY, int(OtaStatus.OTA_OK))

                    elif frame.opcode == OP_OTA_ABORT:
                        self.abort_frames_rx += 1
                        self._staging_buf.clear()
                        self._expected_size = 0
                        self._next_offset = 0
                        self.ota_state = self._prior_state
                        await self._send_ack(writer, OP_OTA_ABORT, int(OtaStatus.OTA_OK))

                    elif frame.opcode == OP_OTA_BEGIN and isinstance(frame.message, OtaBegin):
                        msg = frame.message
                        if msg.total_size == 0 or msg.total_size > OTA_SLOT_MAX_SIZE:
                            await self._send_ack(writer, OP_OTA_BEGIN, int(OtaStatus.OTA_ERR_TOO_LARGE))
                            continue

                        # Idempotent BEGIN retry
                        if (
                            self.ota_state == int(OtaState.RECEIVING)
                            and self._next_offset == 0
                            and self._expected_size == msg.total_size
                            and self._expected_crc == msg.expected_crc32
                            and self._expected_sha == msg.expected_sha256
                        ):
                            await self._send_ack(writer, OP_OTA_BEGIN, int(OtaStatus.OTA_OK))
                            continue

                        if self.ota_state == int(OtaState.RECEIVING):
                            await self._send_ack(writer, OP_OTA_BEGIN, int(OtaStatus.OTA_ERR_BUSY))
                            continue

                        self._prior_state = self.ota_state
                        self._expected_size = msg.total_size
                        self._expected_crc = msg.expected_crc32
                        self._expected_sha = bytes(msg.expected_sha256)
                        self._target_ver = (msg.ver_major, msg.ver_minor, msg.ver_patch)
                        self._staging_buf = bytearray(msg.total_size)
                        self._next_offset = 0
                        self.ota_state = int(OtaState.RECEIVING)
                        await self._send_ack(writer, OP_OTA_BEGIN, int(OtaStatus.OTA_OK))

                    elif frame.opcode == OP_OTA_CHUNK and isinstance(frame.message, OtaChunk):
                        if self.chunk_delay_s > 0:
                            await asyncio.sleep(self.chunk_delay_s)
                        if self.ota_state != int(OtaState.RECEIVING):
                            await self._send_ack(writer, OP_OTA_CHUNK, int(OtaStatus.OTA_ERR_NO_SESSION))
                            continue

                        msg = frame.message
                        end_off = msg.offset + len(msg.data)
                        if msg.offset == self._next_offset and end_off <= self._expected_size:
                            self._staging_buf[msg.offset : end_off] = msg.data
                            self._next_offset = end_off
                            await self._send_ack(writer, OP_OTA_CHUNK, int(OtaStatus.OTA_OK))
                        elif msg.offset < self._next_offset and end_off <= self._next_offset:
                            # Idempotent duplicate chunk after lost ACK
                            self.duplicate_chunks_rx += 1
                            await self._send_ack(writer, OP_OTA_CHUNK, int(OtaStatus.OTA_OK))
                        else:
                            await self._send_ack(writer, OP_OTA_CHUNK, int(OtaStatus.OTA_ERR_BAD_OFFSET))

                    elif frame.opcode == OP_OTA_FINALIZE and isinstance(frame.message, OtaFinalize):
                        if self.ota_state not in (int(OtaState.RECEIVING), int(OtaState.READY)):
                            await self._send_ack(writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_NO_SESSION))
                            continue

                        msg = frame.message
                        if self._next_offset != self._expected_size:
                            await self._send_ack(writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_BAD_OFFSET))
                            continue

                        staged = bytes(self._staging_buf[: self._expected_size])
                        calc_crc = crc32_ieee(staged)
                        if calc_crc != self._expected_crc or msg.expected_crc32 != self._expected_crc:
                            await self._send_ack(writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_CRC_MISMATCH))
                            continue

                        calc_sha = hashlib.sha256(staged).digest()
                        if calc_sha != self._expected_sha:
                            await self._send_ack(
                                writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_SHA256_MISMATCH)
                            )
                            continue

                        valid_vec, _ = validate_arm_image(staged)
                        if not valid_vec:
                            await self._send_ack(
                                writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_INVALID_IMAGE)
                            )
                            continue

                        self.ota_state = int(OtaState.READY)

                        if msg.apply_now:
                            if self.pump_cmd != 0 or self.valve_cmd != 0:
                                await self._send_ack(
                                    writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_ERR_UNSAFE_STATE)
                                )
                                continue
                            self.ota_state = int(OtaState.PENDING_INSTALL)
                            await self._send_ack(writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_OK))
                            asyncio.create_task(self._simulate_bootloader_reboot())
                        else:
                            await self._send_ack(writer, OP_OTA_FINALIZE, int(OtaStatus.OTA_OK))

        except Exception:
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            try:
                writer.close()
            except Exception:
                pass


class TestOtaProtocol:
    """Verify exact Section 5 binary struct sizes, offsets, framing, and validators."""

    def test_ota_struct_sizes_and_offsets_match_contract(self) -> None:
        assert STRUCT_OTA_BEGIN.size == 44
        assert STRUCT_OTA_CHUNK_HDR.size == 8
        assert STRUCT_OTA_FINALIZE.size == 8
        assert STRUCT_OTA_ACK.size == 28

        # Verify OP_OTA_ACK exact byte offsets (<BBBBIIBBBBHH8s)
        prefix = bytes.fromhex("0123456789abcdef")
        ack = OtaAck(
            req_opcode=OP_OTA_QUERY,
            status=int(OtaStatus.OTA_OK),
            ota_state=int(OtaState.CONFIRMED),
            reserved=0,
            next_offset=0x0000_1200,
            active_crc32=0xDEAD_BEEF,
            ver_major=1,
            ver_minor=2,
            ver_patch=3,
            boot_attempts=1,
            rollback_count=4,
            reserved2=0,
            active_sha256_prefix=prefix,
        )
        raw = pack_ota_ack(ack)
        assert len(raw) == 28
        assert raw[0] == OP_OTA_QUERY
        assert raw[1] == 0
        assert raw[2] == int(OtaState.CONFIRMED)
        assert raw[3] == 0
        assert struct.unpack_from("<I", raw, 4)[0] == 0x0000_1200
        assert struct.unpack_from("<I", raw, 8)[0] == 0xDEAD_BEEF
        assert raw[12:16] == bytes([1, 2, 3, 1])
        assert struct.unpack_from("<H", raw, 16)[0] == 4
        assert raw[20:28] == prefix
        assert unpack_ota_ack(raw) == ack
        assert ack.version_str == "1.2.3"
        assert ack.active_sha256_hex == "0123456789abcdef"
        assert ack.active_crc32_hex == "0xDEADBEEF"

    def test_all_ota_opcodes_cobs_crc32_roundtrip(self) -> None:
        sha = hashlib.sha256(b"industrial-tank-scada-ota").digest()
        begin = OtaBegin(
            total_size=28_672,
            expected_crc32=0x11223344,
            expected_sha256=sha,
            ver_major=1,
            ver_minor=1,
            ver_patch=0,
            flags=0,
        )
        chunk_max = OtaChunk(offset=96, data=bytes(range(OTA_CHUNK_MAX_DATA)), chunk_seq=1)
        chunk_tail = OtaChunk(offset=192, data=b"\x00\xff\x01", chunk_seq=2)
        finalize = OtaFinalize(expected_crc32=0x11223344, apply_now=1)
        ack = OtaAck(
            req_opcode=OP_OTA_CHUNK,
            status=int(OtaStatus.OTA_OK),
            ota_state=int(OtaState.RECEIVING),
            reserved=0,
            next_offset=195,
            active_crc32=0xAABBCCDD,
            ver_major=1,
            ver_minor=0,
            ver_patch=0,
            boot_attempts=0,
            rollback_count=0,
            reserved2=0,
            active_sha256_prefix=sha[:8],
        )

        wire = b"".join(
            [
                encode_ota_begin(begin, seq=1),
                encode_ota_chunk(chunk_max, seq=2),
                encode_ota_chunk(chunk_tail, seq=3),
                encode_ota_finalize(finalize, seq=4),
                encode_ota_ack(ack, seq=5),
                encode_ota_query(seq=6),
                encode_ota_abort(seq=7),
            ]
        )
        decoder = FrameStreamDecoder()
        frames = decoder.feed(wire)
        assert len(frames) == 7
        assert decoder.rx_ok_frames == 7
        assert decoder.total_rx_errors == 0

        assert frames[0].opcode == OP_OTA_BEGIN and frames[0].message == begin
        assert frames[1].opcode == OP_OTA_CHUNK and frames[1].message == chunk_max
        assert frames[2].opcode == OP_OTA_CHUNK and frames[2].message == chunk_tail
        assert frames[3].opcode == OP_OTA_FINALIZE and frames[3].message == finalize
        assert frames[4].opcode == OP_OTA_ACK and frames[4].message == ack
        assert frames[5].opcode == OP_OTA_QUERY and isinstance(frames[5].message, OtaQuery)
        assert frames[6].opcode == OP_OTA_ABORT and isinstance(frames[6].message, OtaAbort)

    def test_ota_validation_and_helpers(self) -> None:
        assert parse_semver("v1.1.0") == (1, 1, 0)
        assert parse_semver("2.10.255") == (2, 10, 255)
        with pytest.raises(ValueError):
            parse_semver("1.2")
        with pytest.raises(ValueError):
            parse_semver("1.256.0")

        valid_bin = make_valid_arm_firmware(512)
        assert validate_arm_image(valid_bin)[0] is True
        assert validate_arm_image(b"\x00" * 64)[0] is False
        assert validate_arm_image(b"\x00" * (OTA_SLOT_MAX_SIZE + 4))[0] is False

        bad_sp = bytearray(valid_bin)
        struct.pack_into("<I", bad_sp, 0, 0x1000_0000)
        assert validate_arm_image(bytes(bad_sp))[0] is False

        bad_thumb = bytearray(valid_bin)
        struct.pack_into("<I", bad_thumb, 4, 0x0802_0100)  # missing Thumb bit
        assert validate_arm_image(bytes(bad_thumb))[0] is False

        # Mismatched chunk_len vs actual bytes raises FrameValidationError
        bad_chunk_payload = STRUCT_OTA_CHUNK_HDR.pack(0, 10, 0) + b"\xaa\xbb"
        with pytest.raises(FrameValidationError):
            unpack_ota_chunk(bad_chunk_payload)
        with pytest.raises(ValueError):
            pack_ota_chunk(OtaChunk(offset=0, data=b"\x01" * (OTA_CHUNK_MAX_DATA + 1)))
        with pytest.raises(ValueError):
            pack_ota_begin(OtaBegin(1024, 0, b"short"))
        assert len(pack_ota_finalize(OtaFinalize(0x12345678, 1))) == 8
        assert unpack_ota_begin(pack_ota_begin(OtaBegin(1024, 0x55, b"\x11" * 32, 1, 2, 3))).ver_patch == 3
        assert unpack_ota_finalize(pack_ota_finalize(OtaFinalize(0x99, 0))).apply_now == 0


@pytest.mark.asyncio
async def test_ota_full_upgrade_concurrent_with_50hz_physics() -> None:
    """Wireless OTA upgrade succeeds cleanly while 50 Hz physics & telemetry continue running."""
    mock_mcu = MockOtaSTM32Server(initial_version=(1, 0, 0))
    port = await mock_mcu.start()
    ota_cfg = OtaConfig(
        chunk_timeout_s=0.15,
        begin_timeout_s=1.0,
        finalize_timeout_s=1.0,
        reboot_initial_delay_s=0.05,
        reboot_poll_interval_s=0.05,
        reboot_timeout_s=5.0,
    )
    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        seed=42,
        ota_config=ota_cfg,
    )

    try:
        async with SILBridge(cfg) as bridge:
            assert await bridge.wait_for_connection(timeout_s=2.0)
            await bridge.wait_for_telemetry(timeout_s=2.0)

            init_ack = await bridge.ota_manager.query_mcu()
            assert init_ack is not None
            assert init_ack.version_str == "1.0.0"
            assert init_ack.ota_state == int(OtaState.CONFIRMED)

            sensor_before = mock_mcu.sensor_updates_rx
            # Non-multiple of 96 bytes to test final partial chunk handling
            fw_v110 = make_valid_arm_firmware(size=4213, seed_byte=0x42)
            expected_sha_prefix = hashlib.sha256(fw_v110).hexdigest()[:16]

            result = await bridge.ota_manager.flash_firmware(
                fw_v110, version="1.1.0", apply_now=True
            )

            assert result["phase"] == "COMPLETE"
            assert result["in_progress"] is False
            assert result["percent"] == pytest.approx(100.0)
            assert result["bytes_sent"] == len(fw_v110)
            assert result["active_version"] == "1.1.0"
            assert result["ota_state"] == "CONFIRMED"
            assert result["active_sha256_prefix"] == expected_sha_prefix
            assert result["reboot_transition_s"] is not None
            assert result["reboot_transition_s"] >= 0.0
            assert result["error"] is None
            assert mock_mcu.active_image == fw_v110
            assert mock_mcu.sensor_updates_rx > sensor_before
    finally:
        await mock_mcu.stop()


@pytest.mark.asyncio
async def test_ota_retransmission_recovers_under_noisy_uart_corruption() -> None:
    """OTA completes 100% under 10% packet-drop + 5% bit-flip + 10% lost ACKs via retries."""
    mock_mcu = MockOtaSTM32Server(initial_version=(1, 0, 0), ack_drop_rate=0.10, seed=77)
    port = await mock_mcu.start()
    ota_cfg = OtaConfig(
        max_retries=8,
        chunk_timeout_s=0.06,
        begin_timeout_s=0.15,
        finalize_timeout_s=0.25,
        reboot_initial_delay_s=0.05,
        reboot_poll_interval_s=0.05,
        reboot_timeout_s=5.0,
    )
    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        seed=99,
        ota_config=ota_cfg,
    )

    try:
        async with SILBridge(cfg) as bridge:
            assert await bridge.wait_for_connection(timeout_s=2.0)
            bridge.fault_injector.inject_uart_corruption(drop_rate=0.10, bit_flip_rate=0.05)

            fw_v110 = make_valid_arm_firmware(size=4608, seed_byte=0x7E)
            result = await bridge.ota_manager.flash_firmware(
                fw_v110, version="1.1.0", apply_now=True
            )

            assert result["phase"] == "COMPLETE"
            assert result["active_version"] == "1.1.0"
            assert result["ota_state"] == "CONFIRMED"
            assert result["retries"] > 0
            assert (
                bridge.fault_injector.injected_drops + bridge.fault_injector.injected_bit_flips
            ) > 0
            assert mock_mcu.active_image == fw_v110
            assert mock_mcu.duplicate_chunks_rx >= 1 or mock_mcu.decoder.total_rx_errors >= 1
    finally:
        await mock_mcu.stop()


@pytest.mark.asyncio
async def test_ota_safety_gate_corrupt_image_and_bootloader_rollback() -> None:
    """Verify ERR_UNSAFE_STATE, ERR_CRC_MISMATCH, ERR_SHA256_MISMATCH, and ROLLED_BACK."""
    mock_mcu = MockOtaSTM32Server(initial_version=(1, 0, 0))
    port = await mock_mcu.start()
    ota_cfg = OtaConfig(
        chunk_timeout_s=0.1,
        begin_timeout_s=0.5,
        finalize_timeout_s=0.5,
        reboot_initial_delay_s=0.05,
        reboot_poll_interval_s=0.05,
        reboot_timeout_s=4.0,
    )
    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        ota_config=ota_cfg,
    )

    try:
        async with SILBridge(cfg) as bridge:
            assert await bridge.wait_for_connection(timeout_s=2.0)
            fw = make_valid_arm_firmware(size=1024, seed_byte=0x33)

            # 1. Pump ON blocks apply_now=1 with OTA_ERR_UNSAFE_STATE without rebooting
            mock_mcu.pump_cmd = 1
            mock_mcu.fsm_state = int(FsmState.AUTO_FILLING)
            res_unsafe = await bridge.ota_manager.flash_firmware(
                fw, version="1.1.0", apply_now=True
            )
            assert res_unsafe["phase"] == "FAILED"
            assert "OTA_ERR_UNSAFE_STATE" in (res_unsafe["error"] or "")
            assert mock_mcu.reboot_count == 0
            assert mock_mcu.active_version == (1, 0, 0)

            # Return to safe idle state
            mock_mcu.pump_cmd = 0
            mock_mcu.fsm_state = int(FsmState.AUTO_IDLE)
            await bridge.ota_manager.abort()

            # 2. Corrupted CRC-32 rejected with OTA_ERR_CRC_MISMATCH
            res_crc = await bridge.ota_manager.flash_firmware(
                fw,
                version="1.1.0",
                apply_now=True,
                override_crc32=0xBAD0_C0DE,
            )
            assert res_crc["phase"] == "FAILED"
            assert "OTA_ERR_CRC_MISMATCH" in (res_crc["error"] or "")
            assert mock_mcu.reboot_count == 0
            await bridge.ota_manager.abort()

            # 3. Corrupted SHA-256 rejected with OTA_ERR_SHA256_MISMATCH
            res_sha = await bridge.ota_manager.flash_firmware(
                fw,
                version="1.1.0",
                apply_now=True,
                override_sha256=b"\x00" * 32,
            )
            assert res_sha["phase"] == "FAILED"
            assert "OTA_ERR_SHA256_MISMATCH" in (res_sha["error"] or "")
            assert mock_mcu.reboot_count == 0
            await bridge.ota_manager.abort()

            # 4. Bad firmware triggers 3-attempt automatic bootloader rollback
            mock_mcu.simulate_bad_boot = True
            res_rb = await bridge.ota_manager.flash_firmware(
                fw, version="1.2.0", apply_now=True
            )
            assert res_rb["phase"] == "FAILED"
            assert res_rb["ota_state"] == "ROLLED_BACK"
            assert res_rb["rollback_count"] == 1
            assert res_rb["active_version"] == "1.0.0"
            assert "rollback" in (res_rb["error"] or "").lower()
            assert res_rb["reboot_transition_s"] is not None
    finally:
        await mock_mcu.stop()


@pytest.mark.asyncio
async def test_plant_server_ota_endpoints_stage_flash_and_abort() -> None:
    """Verify Tier 2 FastAPI /ota/status, /ota/flash (JSON & raw), and /ota/abort."""
    mock_mcu = MockOtaSTM32Server(initial_version=(1, 0, 0), chunk_delay_s=0.01)
    port = await mock_mcu.start()
    ota_cfg = OtaConfig(
        chunk_timeout_s=0.3,
        begin_timeout_s=1.0,
        finalize_timeout_s=1.0,
        reboot_initial_delay_s=0.05,
        reboot_poll_interval_s=0.05,
        reboot_timeout_s=4.0,
    )
    cfg = BridgeConfig(
        renode_host="127.0.0.1",
        renode_uart_port=port,
        connect_renode=True,
        enable_backend_stream=False,
        ota_config=ota_cfg,
    )
    app = create_app(config=cfg)

    try:
        async with app.router.lifespan_context(app):
            bridge: SILBridge = app.state.bridge
            assert await bridge.wait_for_connection(timeout_s=2.0)

            transport = ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://plant-test") as client:
                # 1. GET /ota/status queries MCU
                st = (await client.get("/ota/status")).json()
                assert st["active_version"] == "1.0.0"
                assert st["ota_state"] == "CONFIRMED"
                assert st["mcu_online"] is True

                # 2. Invalid image rejected with 400
                bad_resp = await client.post(
                    "/ota/flash",
                    json={"firmware_b64": base64.b64encode(b"\x00" * 512).decode(), "version": "1.1.0"},
                )
                assert bad_resp.status_code == 400

                # 3. Raw binary upload with apply_now=False & wait=True (stage-only)
                fw_stage = make_valid_arm_firmware(size=768, seed_byte=0x21)
                stage_resp = await client.post(
                    "/ota/flash?version=1.0.5&apply_now=false&wait=true",
                    content=fw_stage,
                    headers={"content-type": "application/octet-stream"},
                )
                assert stage_resp.status_code == 200
                stage_json = stage_resp.json()
                assert stage_json["ok"] is True
                assert stage_json["status"]["phase"] == "COMPLETE"
                assert stage_json["status"]["ota_state"] == "READY"
                assert mock_mcu.reboot_count == 0

                # Clear staging before next flash
                await client.post("/ota/abort")

                # 4. Async JSON flash + 409 busy + /ota/abort interruption
                fw_big = make_valid_arm_firmware(size=4096, seed_byte=0x55)
                start_resp = await client.post(
                    "/ota/flash",
                    json={
                        "firmware_b64": base64.b64encode(fw_big).decode(),
                        "version": "1.1.0",
                        "apply_now": True,
                        "wait": False,
                    },
                )
                assert start_resp.status_code == 200
                assert start_resp.json()["started"] is True

                busy_resp = await client.post(
                    "/ota/flash",
                    json={
                        "firmware_b64": base64.b64encode(fw_big).decode(),
                        "version": "1.2.0",
                    },
                )
                assert busy_resp.status_code == 409

                abort_resp = await client.post("/ota/abort")
                assert abort_resp.status_code == 200
                assert abort_resp.json()["status"]["phase"] == "ABORTED"
                assert mock_mcu.abort_frames_rx >= 1

                # 5. Full JSON flash with wait=True upgrades cleanly to 1.1.0
                mock_mcu.chunk_delay_s = 0.0
                fw_final = make_valid_arm_firmware(size=1536, seed_byte=0x88)
                final_resp = await client.post(
                    "/ota/flash",
                    json={
                        "firmware_b64": base64.b64encode(fw_final).decode(),
                        "version": "1.1.0",
                        "apply_now": True,
                        "wait": True,
                    },
                )
                assert final_resp.status_code == 200
                final_data = final_resp.json()
                assert final_data["ok"] is True
                assert final_data["status"]["active_version"] == "1.1.0"
                assert final_data["status"]["ota_state"] == "CONFIRMED"
    finally:
        await mock_mcu.stop()
