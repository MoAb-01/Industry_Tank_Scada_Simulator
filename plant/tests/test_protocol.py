"""Comprehensive tests for plant/protocol.py (COBS, IEEE CRC-32, structs, streaming decoder)."""

from __future__ import annotations

import math
import struct
import zlib

import pytest

from plant.protocol import (
    MAX_PAYLOAD_LEN,
    OP_CMD,
    OP_CMD_ACK,
    OP_PING,
    OP_PONG,
    OP_SENSOR_UPDATE,
    OP_TELEMETRY,
    PROTOCOL_VERSION,
    STRUCT_CMD,
    STRUCT_CMD_ACK,
    STRUCT_CRC32,
    STRUCT_HEADER,
    STRUCT_PING_PONG,
    STRUCT_SENSOR_UPDATE,
    STRUCT_TELEMETRY,
    CmdAckStatus,
    CmdType,
    CobsDecodeError,
    Command,
    CommandAck,
    ControlMode,
    FaultFlags,
    FrameStreamDecoder,
    FrameValidationError,
    FsmState,
    PingPong,
    SensorUpdate,
    Telemetry,
    TelemetryFlags,
    cobs_decode,
    cobs_encode,
    crc32_ieee,
    decode_fault_flags,
    decode_frame,
    encode_cmd,
    encode_cmd_ack,
    encode_frame,
    encode_ping,
    encode_pong,
    encode_sensor_update,
    encode_telemetry,
    pack_telemetry,
)


class TestCobsAndCrc32:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (b"", b"\x01"),
            (b"\x00", b"\x01\x01"),
            (b"\x00\x00", b"\x01\x01\x01"),
            (b"\x00\x11\x00", b"\x01\x02\x11\x01"),
            (b"\x11\x22\x00\x33", b"\x03\x11\x22\x02\x33"),
            (b"\x11\x22\x33\x44", b"\x05\x11\x22\x33\x44"),
            (b"\x11\x00\x00\x00", b"\x02\x11\x01\x01\x01"),
            (bytes(range(1, 255)), b"\xff" + bytes(range(1, 255))),
            (bytes(range(0, 255)), b"\x01\xff" + bytes(range(1, 255))),
            (bytes(range(1, 255)) + b"\x00", b"\xff" + bytes(range(1, 255)) + b"\x01\x01"),
            (bytes(range(1, 255)) + b"\xff", b"\xff" + bytes(range(1, 255)) + b"\x02\xff"),
        ],
    )
    def test_cobs_standard_vectors(self, raw: bytes, expected: bytes) -> None:
        encoded = cobs_encode(raw)
        assert 0x00 not in encoded
        assert encoded == expected
        assert cobs_decode(encoded) == raw

    def test_cobs_decode_accepts_redundant_trailing_01_after_254_nonzero(self) -> None:
        raw = bytes(range(1, 255))
        encoded_with_trailing = b"\xff" + raw + b"\x01"
        assert cobs_decode(encoded_with_trailing) == raw

    def test_cobs_roundtrip_all_zeros_and_max_payload(self) -> None:
        for length in (1, 8, 24, 100, MAX_PAYLOAD_LEN, 254, 255, 300, 512):
            zeros = b"\x00" * length
            enc = cobs_encode(zeros)
            assert 0x00 not in enc
            assert cobs_decode(enc) == zeros

            ones = b"\xff" * length
            enc_ones = cobs_encode(ones)
            assert 0x00 not in enc_ones
            assert cobs_decode(enc_ones) == ones

    def test_cobs_decode_rejects_malformed(self) -> None:
        with pytest.raises(CobsDecodeError):
            cobs_decode(b"")
        with pytest.raises(CobsDecodeError):
            cobs_decode(b"\x00\x01")
        with pytest.raises(CobsDecodeError):
            cobs_decode(b"\x04\x11\x22")  # overruns frame
        with pytest.raises(CobsDecodeError):
            cobs_decode(b"\x03\x11\x00")  # embedded 0x00

    def test_crc32_ieee_known_vector(self) -> None:
        assert crc32_ieee(b"123456789") == 0xCBF43926
        sample = b"\x01\x02\x64\x07hello-stm32"
        assert crc32_ieee(sample) == (zlib.crc32(sample) & 0xFFFFFFFF)


class TestStructLayoutsAndEnums:
    def test_exact_struct_sizes_match_contract(self) -> None:
        assert STRUCT_HEADER.size == 4
        assert STRUCT_CRC32.size == 4
        assert STRUCT_SENSOR_UPDATE.size == 24
        assert STRUCT_TELEMETRY.size == 100
        assert STRUCT_CMD.size == 12
        assert STRUCT_CMD_ACK.size == 8
        assert STRUCT_PING_PONG.size == 4

    def test_enum_values_match_contract(self) -> None:
        assert int(FsmState.INIT) == 0
        assert int(FsmState.AUTO_IDLE) == 1
        assert int(FsmState.AUTO_FILLING) == 2
        assert int(FsmState.AUTO_DRAINING) == 3
        assert int(FsmState.MANUAL_OVERRIDE) == 4
        assert int(FsmState.FAULT_LATCHED) == 5

        assert int(ControlMode.AUTO) == 0
        assert int(ControlMode.MANUAL) == 1

        assert int(FaultFlags.ERR_PUMP_DRY_RUN) == 0x0001
        assert int(FaultFlags.ERR_HIGH_HIGH_OVERFLOW) == 0x0002
        assert int(FaultFlags.ERR_PIPE_LEAK) == 0x0004
        assert int(FaultFlags.ERR_SENSOR_OUT_OF_RANGE) == 0x0008
        assert int(FaultFlags.ERR_SENSOR_SLEW_RATE) == 0x0010
        assert int(FaultFlags.ERR_SENSOR_FROZEN) == 0x0020
        assert int(FaultFlags.ERR_WATCHDOG_TIMEOUT) == 0x0040
        assert int(FaultFlags.ERR_COMMS_TIMEOUT) == 0x0080
        assert int(FaultFlags.ERR_LOW_LOW_LEVEL) == 0x0100
        assert int(FaultFlags.ERR_ESTOP) == 0x0200

        assert int(CmdType.SET_MODE) == 1
        assert int(CmdType.MANUAL_PUMP) == 2
        assert int(CmdType.MANUAL_VALVE) == 3
        assert int(CmdType.SET_SETPOINT) == 4
        assert int(CmdType.SET_THRESHOLDS) == 5
        assert int(CmdType.ACK_AND_RESET) == 6
        assert int(CmdType.EMERGENCY_STOP) == 7
        assert int(CmdType.RESET_BENCHMARK_STATS) == 8

        assert int(CmdAckStatus.OK) == 0
        assert int(CmdAckStatus.WRONG_MODE) == 1
        assert int(CmdAckStatus.FAULT_LATCHED) == 2
        assert int(CmdAckStatus.ANTI_CHATTER) == 3
        assert int(CmdAckStatus.INTERLOCK) == 4
        assert int(CmdAckStatus.INVALID_PARAM) == 5
        assert int(CmdAckStatus.FAULT_STILL_ACTIVE) == 6

    def test_decode_fault_flags(self) -> None:
        assert decode_fault_flags(0) == []
        assert decode_fault_flags(0x0001) == ["ERR_PUMP_DRY_RUN"]
        assert decode_fault_flags(0x0205) == [
            "ERR_PUMP_DRY_RUN",
            "ERR_PIPE_LEAK",
            "ERR_ESTOP",
        ]
        all_names = decode_fault_flags(0x03FF)
        assert len(all_names) == 10
        assert all_names[0] == "ERR_PUMP_DRY_RUN"
        assert all_names[-1] == "ERR_ESTOP"

    def test_telemetry_exact_byte_offsets(self) -> None:
        msg = Telemetry(
            mcu_uptime_ms=50180,
            last_plant_time_ms=50200,
            fsm_state=int(FsmState.AUTO_FILLING),
            pump_cmd=1,
            valve_cmd=0,
            control_mode=int(ControlMode.AUTO),
            active_faults=int(FaultFlags.ERR_PIPE_LEAK),
            latched_faults=int(FaultFlags.ERR_PUMP_DRY_RUN | FaultFlags.ERR_ESTOP),
            filtered_level_pct=48.25,
            raw_level_pct=48.5,
            dlevel_dt_lps=11.25,
            inflow_lps=11.5,
            outflow_lps=0.25,
            pressure_kpa=9.5,
            setpoint_pct=60.0,
            control_wcet_cycles=3420,
            control_last_cycles=2890,
            control_max_jitter_us=12,
            rx_ok_frames=2505,
            rx_crc_errors=3,
            stack_hwm_safety=312,
            stack_hwm_control=298,
            stack_hwm_filter=340,
            stack_hwm_comms=276,
            pump_cycles=4,
            pump_runtime_s=142,
            valve_cycles=2,
            valve_runtime_s=40,
            anti_chatter_rem_s=7,
            flags=int(TelemetryFlags.IWDG_OK | TelemetryFlags.ANTI_CHATTER_ACTIVE),
            control_loop_count=501,
        )
        raw = pack_telemetry(msg)
        assert len(raw) == 100

        # Verify byte offsets verbatim from docs/INTERFACE_CONTRACT.md
        assert struct.unpack_from("<I", raw, 0)[0] == 50180
        assert struct.unpack_from("<I", raw, 4)[0] == 50200
        assert raw[8] == int(FsmState.AUTO_FILLING)
        assert raw[9] == 1
        assert raw[10] == 0
        assert raw[11] == int(ControlMode.AUTO)
        assert struct.unpack_from("<I", raw, 12)[0] == 0x0004
        assert struct.unpack_from("<I", raw, 16)[0] == 0x0201
        assert math.isclose(struct.unpack_from("<f", raw, 20)[0], 48.25, rel_tol=1e-6)
        assert math.isclose(struct.unpack_from("<f", raw, 24)[0], 48.5, rel_tol=1e-6)
        assert math.isclose(struct.unpack_from("<f", raw, 44)[0], 60.0, rel_tol=1e-6)
        assert struct.unpack_from("<I", raw, 48)[0] == 3420
        assert struct.unpack_from("<I", raw, 64)[0] == 3
        assert struct.unpack_from("<H", raw, 68)[0] == 312
        assert struct.unpack_from("<H", raw, 74)[0] == 276
        assert struct.unpack_from("<I", raw, 76)[0] == 4
        assert struct.unpack_from("<I", raw, 88)[0] == 40
        assert struct.unpack_from("<H", raw, 92)[0] == 7
        assert struct.unpack_from("<H", raw, 94)[0] == 0x0005
        assert struct.unpack_from("<I", raw, 96)[0] == 501

        assert msg.iwdg_ok is True
        assert msg.spike_filtered_latch is False
        assert msg.anti_chatter_active is True
        assert math.isclose(msg.control_wcet_us, 47.5, abs_tol=1e-6)


class TestFrameEncodingAndStreamDecoder:
    def _sample_frames(self) -> list[bytes]:
        return [
            encode_sensor_update(
                SensorUpdate(12340, 52.5, 11.75, 0.0, 10.3, 0),
                seq=1,
            ),
            encode_telemetry(
                Telemetry(
                    1000, 1020, 2, 1, 0, 0, 0, 0,
                    50.0, 50.1, 10.0, 10.0, 0.0, 9.81, 60.0,
                    3420, 2800, 10, 50, 0,
                    300, 290, 310, 280,
                    1, 10, 0, 0, 0, 1, 50,
                ),
                seq=2,
            ),
            encode_cmd(Command(int(CmdType.SET_SETPOINT), 0, 75.0, 42), seq=3),
            encode_cmd_ack(CommandAck(42, int(CmdType.SET_SETPOINT), 0, 1, 0), seq=4),
            encode_ping(0xDEADBEEF, seq=5),
            encode_pong(0xDEADBEEF, seq=6),
        ]

    def test_all_opcodes_roundtrip_via_stream_decoder(self) -> None:
        frames = self._sample_frames()
        # Concatenate with extra leading/between/trailing 0x00 delimiters
        wire_stream = b"\x00\x00" + b"\x00".join(frames) + b"\x00"

        decoder = FrameStreamDecoder()
        decoded = []
        # Feed 1 byte at a time to stress streaming reassembly
        for idx in range(len(wire_stream)):
            decoded.extend(decoder.feed(wire_stream[idx : idx + 1]))

        assert len(decoded) == 6
        assert decoder.rx_ok_frames == 6
        assert decoder.rx_crc_errors == 0
        assert decoder.rx_cobs_errors == 0

        assert decoded[0].opcode == OP_SENSOR_UPDATE
        assert isinstance(decoded[0].message, SensorUpdate)
        assert decoded[0].message.plant_time_ms == 12340
        assert math.isclose(decoded[0].message.level_pct, 52.5, rel_tol=1e-6)

        assert decoded[1].opcode == OP_TELEMETRY
        assert isinstance(decoded[1].message, Telemetry)
        assert decoded[1].message.control_wcet_cycles == 3420

        assert decoded[2].opcode == OP_CMD
        assert isinstance(decoded[2].message, Command)
        assert decoded[2].message.cmd_id == 42

        assert decoded[3].opcode == OP_CMD_ACK
        assert isinstance(decoded[3].message, CommandAck)
        assert decoded[3].message.ok is True

        assert decoded[4].opcode == OP_PING
        assert isinstance(decoded[4].message, PingPong)
        assert decoded[4].message.token == 0xDEADBEEF

        assert decoded[5].opcode == OP_PONG
        assert isinstance(decoded[5].message, PingPong)
        assert decoded[5].message.token == 0xDEADBEEF

    def test_exhaustive_single_bit_flip_detection_100_percent(self) -> None:
        """Flip EVERY bit in EVERY byte of all 6 opcode frames -> 100% must be rejected."""
        frames = self._sample_frames()
        total_flips = 0
        total_accepted = 0
        total_errors = 0

        for frame in frames:
            assert frame[-1] == 0x00
            for byte_idx in range(len(frame) - 1):
                for bit_idx in range(8):
                    corrupted = bytearray(frame)
                    corrupted[byte_idx] ^= 1 << bit_idx
                    decoder = FrameStreamDecoder()
                    out = decoder.feed(bytes(corrupted))
                    total_flips += 1
                    total_accepted += len(out)
                    total_errors += decoder.total_rx_errors
                    assert len(out) == 0, (
                        f"Accepted corrupted frame! byte={byte_idx} bit={bit_idx}"
                    )
                    assert decoder.total_rx_errors >= 1

        assert total_flips > 1000
        assert total_accepted == 0
        assert total_errors >= total_flips

    def test_rejects_bad_version_and_bad_length(self) -> None:
        # Bad version (0x02 instead of 0x01) with valid CRC-32
        body = STRUCT_HEADER.pack(0x02, OP_PING, 4, 0) + struct.pack("<I", 99)
        raw = body + STRUCT_CRC32.pack(crc32_ieee(body))
        with pytest.raises(FrameValidationError):
            decode_frame(cobs_encode(raw))

        # Mismatched payload_len in header
        body2 = STRUCT_HEADER.pack(PROTOCOL_VERSION, OP_PING, 3, 0) + struct.pack("<I", 99)
        raw2 = body2 + STRUCT_CRC32.pack(crc32_ieee(body2))
        with pytest.raises(FrameValidationError):
            decode_frame(cobs_encode(raw2))

        # Oversized payload rejected on encode
        with pytest.raises(ValueError):
            encode_frame(0x7F, b"\xaa" * (MAX_PAYLOAD_LEN + 1))

    def test_stream_decoder_buffer_overflow_protection(self) -> None:
        decoder = FrameStreamDecoder(max_buffer_bytes=64)
        out = decoder.feed(b"\x55" * 100)
        assert out == []
        assert decoder.rx_cobs_errors == 1

        # Subsequent valid frame still decodes cleanly
        valid = encode_ping(12345, seq=7)
        out2 = decoder.feed(valid)
        assert len(out2) == 1
        assert decoder.rx_ok_frames == 1
