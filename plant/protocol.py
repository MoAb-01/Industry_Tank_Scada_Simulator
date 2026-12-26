"""Binary wire protocol (COBS + IEEE 802.3 CRC-32) for STM32F4 <-> Plant SIL comms.

Matches docs/INTERFACE_CONTRACT.md Section 3 verbatim:
- Header: 4 bytes little-endian <BBBB (version=0x01, opcode, payload_len, seq)
- Payload: 0..120 bytes packed little-endian per opcode
- Trailer: 4 bytes little-endian <I IEEE 802.3 CRC-32 over header + payload
- Framing: COBS-encoded raw packet terminated with a single 0x00 delimiter byte
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum, IntFlag
from typing import Final, Union

PROTOCOL_VERSION: Final[int] = 0x01
FRAME_DELIMITER: Final[int] = 0x00
MAX_PAYLOAD_LEN: Final[int] = 120
HEADER_SIZE: Final[int] = 4
CRC_SIZE: Final[int] = 4
MIN_RAW_PACKET_SIZE: Final[int] = HEADER_SIZE + CRC_SIZE  # 8 bytes
MCU_CLOCK_HZ: Final[int] = 72_000_000

# OTA dual-slot Flash & chunk constants (docs/INTERFACE_CONTRACT.md Section 5)
OTA_SLOT_MAX_SIZE: Final[int] = 131_072  # 128 KB (Sectors 5/6/7)
OTA_CHUNK_MAX_DATA: Final[int] = 96      # 8B hdr + 96B data = 104B <= 120B MAX_PAYLOAD_LEN
OTA_MIN_IMAGE_SIZE: Final[int] = 256
OTA_APP_BASE_ADDR: Final[int] = 0x0802_0000
OTA_APP_END_ADDR: Final[int] = 0x0804_0000
OTA_SRAM_START_ADDR: Final[int] = 0x2000_0000
OTA_SRAM_END_ADDR: Final[int] = 0x2002_0000


class ProtocolError(ValueError):
    """Base error for binary protocol framing or parsing failures."""


class CobsDecodeError(ProtocolError):
    """Raised when a COBS-encoded frame is malformed."""


class FrameValidationError(ProtocolError):
    """Raised when header, length, or CRC-32 validation fails."""


class Opcode(IntEnum):
    """Wire message opcodes."""

    OP_SENSOR_UPDATE = 0x01
    OP_TELEMETRY = 0x02
    OP_CMD = 0x03
    OP_CMD_ACK = 0x04
    OP_PING = 0x05
    OP_PONG = 0x06
    OP_OTA_BEGIN = 0x10
    OP_OTA_CHUNK = 0x11
    OP_OTA_FINALIZE = 0x12
    OP_OTA_ACK = 0x13
    OP_OTA_QUERY = 0x14
    OP_OTA_ABORT = 0x15


# Module-level opcode constants for convenient imports
OP_SENSOR_UPDATE: Final[int] = int(Opcode.OP_SENSOR_UPDATE)
OP_TELEMETRY: Final[int] = int(Opcode.OP_TELEMETRY)
OP_CMD: Final[int] = int(Opcode.OP_CMD)
OP_CMD_ACK: Final[int] = int(Opcode.OP_CMD_ACK)
OP_PING: Final[int] = int(Opcode.OP_PING)
OP_PONG: Final[int] = int(Opcode.OP_PONG)
OP_OTA_BEGIN: Final[int] = int(Opcode.OP_OTA_BEGIN)
OP_OTA_CHUNK: Final[int] = int(Opcode.OP_OTA_CHUNK)
OP_OTA_FINALIZE: Final[int] = int(Opcode.OP_OTA_FINALIZE)
OP_OTA_ACK: Final[int] = int(Opcode.OP_OTA_ACK)
OP_OTA_QUERY: Final[int] = int(Opcode.OP_OTA_QUERY)
OP_OTA_ABORT: Final[int] = int(Opcode.OP_OTA_ABORT)


class FsmState(IntEnum):
    """STM32F4 safety & tank control finite state machine states."""

    INIT = 0
    AUTO_IDLE = 1
    AUTO_FILLING = 2
    AUTO_DRAINING = 3
    MANUAL_OVERRIDE = 4
    FAULT_LATCHED = 5


class ControlMode(IntEnum):
    """Control mode enum (0=AUTO, 1=MANUAL)."""

    AUTO = 0
    MANUAL = 1


class FaultFlags(IntFlag):
    """32-bit fault bitmask matching docs/INTERFACE_CONTRACT.md."""

    NONE = 0x0000
    ERR_PUMP_DRY_RUN = 0x0001
    ERR_HIGH_HIGH_OVERFLOW = 0x0002
    ERR_PIPE_LEAK = 0x0004
    ERR_SENSOR_OUT_OF_RANGE = 0x0008
    ERR_SENSOR_SLEW_RATE = 0x0010
    ERR_SENSOR_FROZEN = 0x0020
    ERR_WATCHDOG_TIMEOUT = 0x0040
    ERR_COMMS_TIMEOUT = 0x0080
    ERR_LOW_LOW_LEVEL = 0x0100
    ERR_ESTOP = 0x0200


ORDERED_FAULT_FLAGS: Final[tuple[FaultFlags, ...]] = (
    FaultFlags.ERR_PUMP_DRY_RUN,
    FaultFlags.ERR_HIGH_HIGH_OVERFLOW,
    FaultFlags.ERR_PIPE_LEAK,
    FaultFlags.ERR_SENSOR_OUT_OF_RANGE,
    FaultFlags.ERR_SENSOR_SLEW_RATE,
    FaultFlags.ERR_SENSOR_FROZEN,
    FaultFlags.ERR_WATCHDOG_TIMEOUT,
    FaultFlags.ERR_COMMS_TIMEOUT,
    FaultFlags.ERR_LOW_LOW_LEVEL,
    FaultFlags.ERR_ESTOP,
)


def decode_fault_flags(mask: int) -> list[str]:
    """Decode a uint32 FaultFlags bitmask into ordered canonical fault names."""
    mask_u32 = int(mask) & 0xFFFFFFFF
    return [flag.name for flag in ORDERED_FAULT_FLAGS if (mask_u32 & int(flag)) and flag.name]


class CmdType(IntEnum):
    """Operator/SCADA command types sent in OP_CMD."""

    SET_MODE = 1
    MANUAL_PUMP = 2
    MANUAL_VALVE = 3
    SET_SETPOINT = 4
    SET_THRESHOLDS = 5
    ACK_AND_RESET = 6
    EMERGENCY_STOP = 7
    RESET_BENCHMARK_STATS = 8


class CmdAckStatus(IntEnum):
    """Command acknowledgement status codes returned in OP_CMD_ACK."""

    OK = 0
    WRONG_MODE = 1
    FAULT_LATCHED = 2
    ANTI_CHATTER = 3
    INTERLOCK = 4
    INVALID_PARAM = 5
    FAULT_STILL_ACTIVE = 6


class TelemetryFlags(IntFlag):
    """Bit flags in OP_TELEMETRY.flags (uint16)."""

    NONE = 0x0000
    IWDG_OK = 0x0001
    SPIKE_FILTERED_LATCH = 0x0002
    ANTI_CHATTER_ACTIVE = 0x0004


class OtaStatus(IntEnum):
    """OTA acknowledgement status codes returned in OP_OTA_ACK (0x13)."""

    OTA_OK = 0
    OTA_ERR_BUSY = 1
    OTA_ERR_TOO_LARGE = 2
    OTA_ERR_BAD_OFFSET = 3
    OTA_ERR_FLASH_ERASE = 4
    OTA_ERR_FLASH_WRITE = 5
    OTA_ERR_CRC_MISMATCH = 6
    OTA_ERR_SHA256_MISMATCH = 7
    OTA_ERR_INVALID_IMAGE = 8
    OTA_ERR_UNSAFE_STATE = 9
    OTA_ERR_NO_SESSION = 10


class OtaState(IntEnum):
    """STM32F4 dual-slot bootloader & OTA manager state machine values."""

    IDLE = 0
    RECEIVING = 1
    READY = 2
    PENDING_INSTALL = 3
    PENDING_CONFIRM = 4
    CONFIRMED = 5
    ROLLED_BACK = 6


def fsm_state_name(value: int) -> str:
    """Return canonical FsmState name or UNKNOWN_<val>."""
    try:
        return FsmState(value).name
    except ValueError:
        return f"UNKNOWN_{value}"


def control_mode_name(value: int) -> str:
    """Return canonical ControlMode name or UNKNOWN_<val>."""
    try:
        return ControlMode(value).name
    except ValueError:
        return f"UNKNOWN_{value}"


def cmd_ack_status_name(value: int) -> str:
    """Return canonical CmdAckStatus name or UNKNOWN_<val>."""
    try:
        return CmdAckStatus(value).name
    except ValueError:
        return f"UNKNOWN_{value}"


def ota_status_name(value: int) -> str:
    """Return canonical OtaStatus name or UNKNOWN_<val>."""
    try:
        return OtaStatus(value).name
    except ValueError:
        return f"UNKNOWN_{value}"


def ota_state_name(value: int) -> str:
    """Return canonical OtaState JSON name or UNKNOWN_<val>."""
    try:
        return OtaState(value).name
    except ValueError:
        return f"UNKNOWN_{value}"


# Exact little-endian packed struct definitions matching docs/INTERFACE_CONTRACT.md
STRUCT_HEADER: Final[struct.Struct] = struct.Struct("<BBBB")
STRUCT_CRC32: Final[struct.Struct] = struct.Struct("<I")
STRUCT_SENSOR_UPDATE: Final[struct.Struct] = struct.Struct("<IffffI")
STRUCT_TELEMETRY: Final[struct.Struct] = struct.Struct("<IIBBBBIIfffffffIIIIIHHHHIIIIHHI")
STRUCT_CMD: Final[struct.Struct] = struct.Struct("<BBHfI")
STRUCT_CMD_ACK: Final[struct.Struct] = struct.Struct("<IBBBB")
STRUCT_PING_PONG: Final[struct.Struct] = struct.Struct("<I")
STRUCT_OTA_BEGIN: Final[struct.Struct] = struct.Struct("<II32sBBBB")
STRUCT_OTA_CHUNK_HDR: Final[struct.Struct] = struct.Struct("<IHH")
STRUCT_OTA_FINALIZE: Final[struct.Struct] = struct.Struct("<IBBBB")
STRUCT_OTA_ACK: Final[struct.Struct] = struct.Struct("<BBBBIIBBBBHH8s")

assert STRUCT_HEADER.size == 4
assert STRUCT_CRC32.size == 4
assert STRUCT_SENSOR_UPDATE.size == 24
assert STRUCT_TELEMETRY.size == 100
assert STRUCT_CMD.size == 12
assert STRUCT_CMD_ACK.size == 8
assert STRUCT_PING_PONG.size == 4
assert STRUCT_OTA_BEGIN.size == 44
assert STRUCT_OTA_CHUNK_HDR.size == 8
assert STRUCT_OTA_FINALIZE.size == 8
assert STRUCT_OTA_ACK.size == 28

EXPECTED_PAYLOAD_SIZES: Final[dict[int, int]] = {
    OP_SENSOR_UPDATE: STRUCT_SENSOR_UPDATE.size,
    OP_TELEMETRY: STRUCT_TELEMETRY.size,
    OP_CMD: STRUCT_CMD.size,
    OP_CMD_ACK: STRUCT_CMD_ACK.size,
    OP_PING: STRUCT_PING_PONG.size,
    OP_PONG: STRUCT_PING_PONG.size,
    OP_OTA_BEGIN: STRUCT_OTA_BEGIN.size,
    OP_OTA_FINALIZE: STRUCT_OTA_FINALIZE.size,
    OP_OTA_ACK: STRUCT_OTA_ACK.size,
    OP_OTA_QUERY: 0,
    OP_OTA_ABORT: 0,
}


@dataclass(slots=True)
class SensorUpdate:
    """OP_SENSOR_UPDATE (0x01, 24 bytes): Plant -> STM32 at 50 Hz."""

    plant_time_ms: int
    level_pct: float
    inflow_lps: float
    outflow_lps: float
    pressure_kpa: float
    plant_flags: int = 0


@dataclass(slots=True)
class Telemetry:
    """OP_TELEMETRY (0x02, 100 bytes): STM32 -> Plant/SCADA at 10 Hz + on-change."""

    mcu_uptime_ms: int
    last_plant_time_ms: int
    fsm_state: int
    pump_cmd: int
    valve_cmd: int
    control_mode: int
    active_faults: int
    latched_faults: int
    filtered_level_pct: float
    raw_level_pct: float
    dlevel_dt_lps: float
    inflow_lps: float
    outflow_lps: float
    pressure_kpa: float
    setpoint_pct: float
    control_wcet_cycles: int
    control_last_cycles: int
    control_max_jitter_us: int
    rx_ok_frames: int
    rx_crc_errors: int
    stack_hwm_safety: int
    stack_hwm_control: int
    stack_hwm_filter: int
    stack_hwm_comms: int
    pump_cycles: int
    pump_runtime_s: int
    valve_cycles: int
    valve_runtime_s: int
    anti_chatter_rem_s: int
    flags: int
    control_loop_count: int

    @property
    def iwdg_ok(self) -> bool:
        return bool(self.flags & int(TelemetryFlags.IWDG_OK))

    @property
    def spike_filtered_latch(self) -> bool:
        return bool(self.flags & int(TelemetryFlags.SPIKE_FILTERED_LATCH))

    @property
    def anti_chatter_active(self) -> bool:
        return bool(self.flags & int(TelemetryFlags.ANTI_CHATTER_ACTIVE))

    @property
    def fsm_state_name(self) -> str:
        return fsm_state_name(self.fsm_state)

    @property
    def control_mode_name(self) -> str:
        return control_mode_name(self.control_mode)

    @property
    def active_fault_names(self) -> list[str]:
        return decode_fault_flags(self.active_faults)

    @property
    def latched_fault_names(self) -> list[str]:
        return decode_fault_flags(self.latched_faults)

    @property
    def control_wcet_us(self) -> float:
        return self.control_wcet_cycles / (MCU_CLOCK_HZ / 1_000_000.0)


@dataclass(slots=True)
class Command:
    """OP_CMD (0x03, 12 bytes): SCADA/Plant -> STM32."""

    cmd_type: int
    param_u8: int = 0
    param_f32: float = 0.0
    cmd_id: int = 0
    reserved: int = 0


@dataclass(slots=True)
class CommandAck:
    """OP_CMD_ACK (0x04, 8 bytes): STM32 -> Plant/SCADA."""

    cmd_id: int
    cmd_type: int
    status: int
    fsm_state: int
    reserved: int = 0

    @property
    def ok(self) -> bool:
        return self.status == int(CmdAckStatus.OK)

    @property
    def status_name(self) -> str:
        return cmd_ack_status_name(self.status)

    @property
    def fsm_state_name(self) -> str:
        return fsm_state_name(self.fsm_state)


@dataclass(slots=True)
class PingPong:
    """OP_PING (0x05) / OP_PONG (0x06), 4 bytes."""

    token: int


@dataclass(slots=True)
class OtaBegin:
    """OP_OTA_BEGIN (0x10, 44 bytes): Host -> STM32."""

    total_size: int
    expected_crc32: int
    expected_sha256: bytes
    ver_major: int = 0
    ver_minor: int = 0
    ver_patch: int = 0
    flags: int = 0


@dataclass(slots=True)
class OtaChunk:
    """OP_OTA_CHUNK (0x11, 8 + chunk_len bytes, chunk_len <= 96): Host -> STM32."""

    offset: int
    data: bytes
    chunk_seq: int = 0

    @property
    def chunk_len(self) -> int:
        return len(self.data)


@dataclass(slots=True)
class OtaFinalize:
    """OP_OTA_FINALIZE (0x12, 8 bytes): Host -> STM32."""

    expected_crc32: int
    apply_now: int = 1
    reserved: bytes = b"\x00\x00\x00"


@dataclass(slots=True)
class OtaAck:
    """OP_OTA_ACK (0x13, 28 bytes): STM32 -> Host."""

    req_opcode: int
    status: int
    ota_state: int
    reserved: int
    next_offset: int
    active_crc32: int
    ver_major: int
    ver_minor: int
    ver_patch: int
    boot_attempts: int
    rollback_count: int
    reserved2: int
    active_sha256_prefix: bytes

    @property
    def ok(self) -> bool:
        return self.status == int(OtaStatus.OTA_OK)

    @property
    def status_name(self) -> str:
        return ota_status_name(self.status)

    @property
    def ota_state_name(self) -> str:
        return ota_state_name(self.ota_state)

    @property
    def version_str(self) -> str:
        return f"{self.ver_major}.{self.ver_minor}.{self.ver_patch}"

    @property
    def active_sha256_hex(self) -> str:
        return bytes(self.active_sha256_prefix).hex()

    @property
    def active_crc32_hex(self) -> str:
        return f"0x{self.active_crc32 & 0xFFFFFFFF:08X}"


@dataclass(slots=True)
class OtaQuery:
    """OP_OTA_QUERY (0x14, 0 bytes): Host -> STM32."""


@dataclass(slots=True)
class OtaAbort:
    """OP_OTA_ABORT (0x15, 0 bytes): Host -> STM32."""


ParsedMessage = Union[
    SensorUpdate,
    Telemetry,
    Command,
    CommandAck,
    PingPong,
    OtaBegin,
    OtaChunk,
    OtaFinalize,
    OtaAck,
    OtaQuery,
    OtaAbort,
    bytes,
]


@dataclass(slots=True)
class DecodedFrame:
    """Validated decoded protocol frame."""

    version: int
    opcode: int
    seq: int
    payload: bytes
    message: ParsedMessage


def crc32_ieee(data: bytes | bytearray | memoryview) -> int:
    """Compute IEEE 802.3 CRC-32 (polynomial 0xEDB88320, unsigned 32-bit)."""
    return zlib.crc32(data) & 0xFFFFFFFF


def cobs_encode(data: bytes | bytearray | memoryview) -> bytes:
    """Apply standard Consistent Overhead Byte Stuffing (COBS).

    Output is guaranteed to contain no 0x00 bytes.
    """
    n = len(data)
    if n == 0:
        return b"\x01"

    out = bytearray()
    code_idx = 0
    out.append(0)
    code = 1

    for idx, byte in enumerate(data):
        if byte == 0:
            out[code_idx] = code
            code_idx = len(out)
            out.append(0)
            code = 1
        else:
            out.append(byte)
            code += 1
            if code == 0xFF:
                out[code_idx] = code
                code = 1
                if idx < n - 1:
                    code_idx = len(out)
                    out.append(0)
                else:
                    return bytes(out)

    out[code_idx] = code
    return bytes(out)


def cobs_decode(data: bytes | bytearray | memoryview) -> bytes:
    """Decode a COBS-encoded frame (without the trailing 0x00 delimiter).

    Raises CobsDecodeError on any malformed input (empty, embedded 0x00, or overrun).
    """
    n = len(data)
    if n == 0:
        raise CobsDecodeError("Empty COBS frame")

    out = bytearray()
    idx = 0

    while idx < n:
        code = data[idx]
        if code == 0:
            raise CobsDecodeError(f"Unexpected 0x00 code byte at index {idx}")
        idx += 1

        chunk_len = code - 1
        end = idx + chunk_len
        if end > n:
            raise CobsDecodeError(
                f"COBS block overruns frame end (code={code}, remaining={n - idx})"
            )

        chunk = data[idx:end]
        if 0 in chunk:
            raise CobsDecodeError("Unexpected 0x00 byte inside COBS data block")
        out.extend(chunk)
        idx = end

        if code < 0xFF and idx < n:
            out.append(0)

    return bytes(out)


def pack_sensor_update(msg: SensorUpdate) -> bytes:
    """Pack OP_SENSOR_UPDATE into 24 bytes (<IffffI)."""
    return STRUCT_SENSOR_UPDATE.pack(
        int(msg.plant_time_ms) & 0xFFFFFFFF,
        float(msg.level_pct),
        float(msg.inflow_lps),
        float(msg.outflow_lps),
        float(msg.pressure_kpa),
        int(msg.plant_flags) & 0xFFFFFFFF,
    )


def unpack_sensor_update(payload: bytes | bytearray | memoryview) -> SensorUpdate:
    """Unpack 24-byte OP_SENSOR_UPDATE payload."""
    if len(payload) != STRUCT_SENSOR_UPDATE.size:
        raise FrameValidationError(
            f"OP_SENSOR_UPDATE payload must be {STRUCT_SENSOR_UPDATE.size}B, got {len(payload)}B"
        )
    return SensorUpdate(*STRUCT_SENSOR_UPDATE.unpack(payload))


def pack_telemetry(msg: Telemetry) -> bytes:
    """Pack OP_TELEMETRY into 100 bytes (<IIBBBBIIfffffffIIIIIHHHHIIIIHHI)."""
    return STRUCT_TELEMETRY.pack(
        int(msg.mcu_uptime_ms) & 0xFFFFFFFF,
        int(msg.last_plant_time_ms) & 0xFFFFFFFF,
        int(msg.fsm_state) & 0xFF,
        int(msg.pump_cmd) & 0xFF,
        int(msg.valve_cmd) & 0xFF,
        int(msg.control_mode) & 0xFF,
        int(msg.active_faults) & 0xFFFFFFFF,
        int(msg.latched_faults) & 0xFFFFFFFF,
        float(msg.filtered_level_pct),
        float(msg.raw_level_pct),
        float(msg.dlevel_dt_lps),
        float(msg.inflow_lps),
        float(msg.outflow_lps),
        float(msg.pressure_kpa),
        float(msg.setpoint_pct),
        int(msg.control_wcet_cycles) & 0xFFFFFFFF,
        int(msg.control_last_cycles) & 0xFFFFFFFF,
        int(msg.control_max_jitter_us) & 0xFFFFFFFF,
        int(msg.rx_ok_frames) & 0xFFFFFFFF,
        int(msg.rx_crc_errors) & 0xFFFFFFFF,
        int(msg.stack_hwm_safety) & 0xFFFF,
        int(msg.stack_hwm_control) & 0xFFFF,
        int(msg.stack_hwm_filter) & 0xFFFF,
        int(msg.stack_hwm_comms) & 0xFFFF,
        int(msg.pump_cycles) & 0xFFFFFFFF,
        int(msg.pump_runtime_s) & 0xFFFFFFFF,
        int(msg.valve_cycles) & 0xFFFFFFFF,
        int(msg.valve_runtime_s) & 0xFFFFFFFF,
        int(msg.anti_chatter_rem_s) & 0xFFFF,
        int(msg.flags) & 0xFFFF,
        int(msg.control_loop_count) & 0xFFFFFFFF,
    )


def unpack_telemetry(payload: bytes | bytearray | memoryview) -> Telemetry:
    """Unpack 100-byte OP_TELEMETRY payload."""
    if len(payload) != STRUCT_TELEMETRY.size:
        raise FrameValidationError(
            f"OP_TELEMETRY payload must be {STRUCT_TELEMETRY.size}B, got {len(payload)}B"
        )
    return Telemetry(*STRUCT_TELEMETRY.unpack(payload))


def pack_cmd(msg: Command) -> bytes:
    """Pack OP_CMD into 12 bytes (<BBHfI)."""
    return STRUCT_CMD.pack(
        int(msg.cmd_type) & 0xFF,
        int(msg.param_u8) & 0xFF,
        int(msg.reserved) & 0xFFFF,
        float(msg.param_f32),
        int(msg.cmd_id) & 0xFFFFFFFF,
    )


def unpack_cmd(payload: bytes | bytearray | memoryview) -> Command:
    """Unpack 12-byte OP_CMD payload."""
    if len(payload) != STRUCT_CMD.size:
        raise FrameValidationError(
            f"OP_CMD payload must be {STRUCT_CMD.size}B, got {len(payload)}B"
        )
    cmd_type, param_u8, reserved, param_f32, cmd_id = STRUCT_CMD.unpack(payload)
    return Command(
        cmd_type=cmd_type,
        param_u8=param_u8,
        param_f32=param_f32,
        cmd_id=cmd_id,
        reserved=reserved,
    )


def pack_cmd_ack(msg: CommandAck) -> bytes:
    """Pack OP_CMD_ACK into 8 bytes (<IBBBB)."""
    return STRUCT_CMD_ACK.pack(
        int(msg.cmd_id) & 0xFFFFFFFF,
        int(msg.cmd_type) & 0xFF,
        int(msg.status) & 0xFF,
        int(msg.fsm_state) & 0xFF,
        int(msg.reserved) & 0xFF,
    )


def unpack_cmd_ack(payload: bytes | bytearray | memoryview) -> CommandAck:
    """Unpack 8-byte OP_CMD_ACK payload."""
    if len(payload) != STRUCT_CMD_ACK.size:
        raise FrameValidationError(
            f"OP_CMD_ACK payload must be {STRUCT_CMD_ACK.size}B, got {len(payload)}B"
        )
    return CommandAck(*STRUCT_CMD_ACK.unpack(payload))


def pack_ping_pong(token: int) -> bytes:
    """Pack OP_PING / OP_PONG into 4 bytes (<I)."""
    return STRUCT_PING_PONG.pack(int(token) & 0xFFFFFFFF)


def unpack_ping_pong(payload: bytes | bytearray | memoryview) -> PingPong:
    """Unpack 4-byte OP_PING / OP_PONG payload."""
    if len(payload) != STRUCT_PING_PONG.size:
        raise FrameValidationError(
            f"OP_PING/OP_PONG payload must be {STRUCT_PING_PONG.size}B, got {len(payload)}B"
        )
    (token,) = STRUCT_PING_PONG.unpack(payload)
    return PingPong(token=token)


def pack_ota_begin(msg: OtaBegin) -> bytes:
    """Pack OP_OTA_BEGIN into 44 bytes (<II32sBBBB)."""
    sha = bytes(msg.expected_sha256)
    if len(sha) != 32:
        raise ValueError(f"OP_OTA_BEGIN expected_sha256 must be 32 bytes, got {len(sha)}")
    return STRUCT_OTA_BEGIN.pack(
        int(msg.total_size) & 0xFFFFFFFF,
        int(msg.expected_crc32) & 0xFFFFFFFF,
        sha,
        int(msg.ver_major) & 0xFF,
        int(msg.ver_minor) & 0xFF,
        int(msg.ver_patch) & 0xFF,
        int(msg.flags) & 0xFF,
    )


def unpack_ota_begin(payload: bytes | bytearray | memoryview) -> OtaBegin:
    """Unpack 44-byte OP_OTA_BEGIN payload."""
    if len(payload) != STRUCT_OTA_BEGIN.size:
        raise FrameValidationError(
            f"OP_OTA_BEGIN payload must be {STRUCT_OTA_BEGIN.size}B, got {len(payload)}B"
        )
    return OtaBegin(*STRUCT_OTA_BEGIN.unpack(payload))


def pack_ota_chunk(msg: OtaChunk) -> bytes:
    """Pack OP_OTA_CHUNK into 8 + len(data) bytes (header <IHH + data, 1 <= len <= 96)."""
    data = bytes(msg.data)
    chunk_len = len(data)
    if chunk_len < 1 or chunk_len > OTA_CHUNK_MAX_DATA:
        raise ValueError(
            f"OP_OTA_CHUNK data length must be 1..{OTA_CHUNK_MAX_DATA}, got {chunk_len}"
        )
    hdr = STRUCT_OTA_CHUNK_HDR.pack(
        int(msg.offset) & 0xFFFFFFFF,
        chunk_len & 0xFFFF,
        int(msg.chunk_seq) & 0xFFFF,
    )
    return hdr + data


def unpack_ota_chunk(payload: bytes | bytearray | memoryview) -> OtaChunk:
    """Unpack variable-length OP_OTA_CHUNK payload (8 + chunk_len bytes, chunk_len <= 96)."""
    if len(payload) < STRUCT_OTA_CHUNK_HDR.size + 1:
        raise FrameValidationError(
            f"OP_OTA_CHUNK payload too short ({len(payload)}B < {STRUCT_OTA_CHUNK_HDR.size + 1}B)"
        )
    offset, chunk_len, chunk_seq = STRUCT_OTA_CHUNK_HDR.unpack_from(payload, 0)
    if chunk_len < 1 or chunk_len > OTA_CHUNK_MAX_DATA:
        raise FrameValidationError(
            f"OP_OTA_CHUNK chunk_len {chunk_len} out of range (1..{OTA_CHUNK_MAX_DATA})"
        )
    actual_data_len = len(payload) - STRUCT_OTA_CHUNK_HDR.size
    if actual_data_len != chunk_len:
        raise FrameValidationError(
            f"OP_OTA_CHUNK header chunk_len ({chunk_len}) != payload data bytes ({actual_data_len})"
        )
    data = bytes(payload[STRUCT_OTA_CHUNK_HDR.size :])
    return OtaChunk(offset=offset, data=data, chunk_seq=chunk_seq)


def pack_ota_finalize(msg: OtaFinalize) -> bytes:
    """Pack OP_OTA_FINALIZE into 8 bytes (<IBBBB)."""
    res = bytes(msg.reserved)
    if len(res) != 3:
        res = (res + b"\x00\x00\x00")[:3]
    return STRUCT_OTA_FINALIZE.pack(
        int(msg.expected_crc32) & 0xFFFFFFFF,
        int(msg.apply_now) & 0xFF,
        res[0],
        res[1],
        res[2],
    )


def unpack_ota_finalize(payload: bytes | bytearray | memoryview) -> OtaFinalize:
    """Unpack 8-byte OP_OTA_FINALIZE payload."""
    if len(payload) != STRUCT_OTA_FINALIZE.size:
        raise FrameValidationError(
            f"OP_OTA_FINALIZE payload must be {STRUCT_OTA_FINALIZE.size}B, got {len(payload)}B"
        )
    expected_crc32, apply_now, r0, r1, r2 = STRUCT_OTA_FINALIZE.unpack(payload)
    return OtaFinalize(
        expected_crc32=expected_crc32,
        apply_now=apply_now,
        reserved=bytes((r0, r1, r2)),
    )


def pack_ota_ack(msg: OtaAck) -> bytes:
    """Pack OP_OTA_ACK into 28 bytes (<BBBBIIBBBBHH8s)."""
    prefix = bytes(msg.active_sha256_prefix)
    if len(prefix) != 8:
        raise ValueError(
            f"OP_OTA_ACK active_sha256_prefix must be 8 bytes, got {len(prefix)}"
        )
    return STRUCT_OTA_ACK.pack(
        int(msg.req_opcode) & 0xFF,
        int(msg.status) & 0xFF,
        int(msg.ota_state) & 0xFF,
        int(msg.reserved) & 0xFF,
        int(msg.next_offset) & 0xFFFFFFFF,
        int(msg.active_crc32) & 0xFFFFFFFF,
        int(msg.ver_major) & 0xFF,
        int(msg.ver_minor) & 0xFF,
        int(msg.ver_patch) & 0xFF,
        int(msg.boot_attempts) & 0xFF,
        int(msg.rollback_count) & 0xFFFF,
        int(msg.reserved2) & 0xFFFF,
        prefix,
    )


def unpack_ota_ack(payload: bytes | bytearray | memoryview) -> OtaAck:
    """Unpack 28-byte OP_OTA_ACK payload."""
    if len(payload) != STRUCT_OTA_ACK.size:
        raise FrameValidationError(
            f"OP_OTA_ACK payload must be {STRUCT_OTA_ACK.size}B, got {len(payload)}B"
        )
    return OtaAck(*STRUCT_OTA_ACK.unpack(payload))


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse '1.2.3' or 'v1.2.3' into (major, minor, patch) uint8 tuple."""
    text = version.strip()
    if text.lower().startswith("v"):
        text = text[1:]
    parts = text.split(".")
    if len(parts) != 3:
        raise ValueError(f"Invalid semantic version '{version}' (expected MAJOR.MINOR.PATCH)")
    nums: list[int] = []
    for part in parts:
        if not part.isdigit():
            raise ValueError(f"Invalid semantic version component '{part}' in '{version}'")
        val = int(part)
        if not (0 <= val <= 255):
            raise ValueError(f"Version component {val} out of uint8 range (0..255) in '{version}'")
        nums.append(val)
    return (nums[0], nums[1], nums[2])


def validate_arm_image(firmware_bytes: bytes) -> tuple[bool, str]:
    """Validate STM32F407VG Active Slot (0x08020000) ARM Cortex-M4 vector table & size."""
    size = len(firmware_bytes)
    if size < OTA_MIN_IMAGE_SIZE:
        return False, f"Firmware image too small ({size}B < {OTA_MIN_IMAGE_SIZE}B minimum)"
    if size > OTA_SLOT_MAX_SIZE:
        return False, f"Firmware image too large ({size}B > {OTA_SLOT_MAX_SIZE}B 128 KB slot limit)"

    initial_sp, reset_handler = struct.unpack_from("<II", firmware_bytes, 0)
    if not (OTA_SRAM_START_ADDR <= initial_sp <= OTA_SRAM_END_ADDR) or (initial_sp & 0x3) != 0:
        return (
            False,
            f"Invalid ARM Cortex-M4 initial SP 0x{initial_sp:08X} "
            f"(expected 4B-aligned in 0x{OTA_SRAM_START_ADDR:08X}..0x{OTA_SRAM_END_ADDR:08X})",
        )
    if (reset_handler & 1) == 0:
        return False, f"Invalid ARM Reset_Handler 0x{reset_handler:08X} (Thumb bit not set)"
    reset_addr = reset_handler & ~1
    if not (OTA_APP_BASE_ADDR <= reset_addr < OTA_APP_END_ADDR):
        return (
            False,
            f"Invalid ARM Reset_Handler 0x{reset_handler:08X} "
            f"(expected inside Active Slot 0x{OTA_APP_BASE_ADDR:08X}..0x{OTA_APP_END_ADDR:08X})",
        )
    return True, "OK"


def parse_payload(opcode: int, payload: bytes) -> ParsedMessage:
    """Parse payload bytes into the typed message dataclass for known opcodes."""
    if opcode == OP_SENSOR_UPDATE:
        return unpack_sensor_update(payload)
    if opcode == OP_TELEMETRY:
        return unpack_telemetry(payload)
    if opcode == OP_CMD:
        return unpack_cmd(payload)
    if opcode == OP_CMD_ACK:
        return unpack_cmd_ack(payload)
    if opcode in (OP_PING, OP_PONG):
        return unpack_ping_pong(payload)
    if opcode == OP_OTA_BEGIN:
        return unpack_ota_begin(payload)
    if opcode == OP_OTA_CHUNK:
        return unpack_ota_chunk(payload)
    if opcode == OP_OTA_FINALIZE:
        return unpack_ota_finalize(payload)
    if opcode == OP_OTA_ACK:
        return unpack_ota_ack(payload)
    if opcode == OP_OTA_QUERY:
        return OtaQuery()
    if opcode == OP_OTA_ABORT:
        return OtaAbort()
    return payload


def encode_frame(opcode: int, payload: bytes, seq: int = 0) -> bytes:
    """Build raw packet (header + payload + CRC32), COBS-encode, and append 0x00 delimiter."""
    payload_len = len(payload)
    if payload_len > MAX_PAYLOAD_LEN:
        raise ValueError(f"Payload length {payload_len} exceeds MAX_PAYLOAD_LEN ({MAX_PAYLOAD_LEN})")

    header = STRUCT_HEADER.pack(
        PROTOCOL_VERSION,
        int(opcode) & 0xFF,
        payload_len,
        int(seq) & 0xFF,
    )
    body = header + payload
    crc = crc32_ieee(body)
    raw_packet = body + STRUCT_CRC32.pack(crc)
    return cobs_encode(raw_packet) + b"\x00"


def decode_frame(encoded_without_delim: bytes | bytearray | memoryview) -> DecodedFrame:
    """COBS-decode and validate header, payload length, and IEEE CRC-32 of a single frame.

    Raises CobsDecodeError if COBS fails, or FrameValidationError if header/length/CRC fails.
    """
    raw = cobs_decode(encoded_without_delim)
    raw_len = len(raw)
    if raw_len < MIN_RAW_PACKET_SIZE:
        raise FrameValidationError(
            f"Decoded frame too short ({raw_len}B < {MIN_RAW_PACKET_SIZE}B)"
        )

    version, opcode, payload_len, seq = STRUCT_HEADER.unpack_from(raw, 0)
    if version != PROTOCOL_VERSION:
        raise FrameValidationError(
            f"Unsupported protocol version 0x{version:02X} (expected 0x{PROTOCOL_VERSION:02X})"
        )
    if payload_len > MAX_PAYLOAD_LEN:
        raise FrameValidationError(
            f"Payload length {payload_len} exceeds MAX_PAYLOAD_LEN ({MAX_PAYLOAD_LEN})"
        )
    if payload_len != raw_len - MIN_RAW_PACKET_SIZE:
        raise FrameValidationError(
            f"Header payload_len ({payload_len}) != actual payload length ({raw_len - MIN_RAW_PACKET_SIZE})"
        )

    expected_crc = crc32_ieee(raw[:-CRC_SIZE])
    (actual_crc,) = STRUCT_CRC32.unpack_from(raw, raw_len - CRC_SIZE)
    if actual_crc != expected_crc:
        raise FrameValidationError(
            f"CRC-32 mismatch: got 0x{actual_crc:08X}, expected 0x{expected_crc:08X}"
        )

    payload = raw[HEADER_SIZE : raw_len - CRC_SIZE]
    expected_size = EXPECTED_PAYLOAD_SIZES.get(opcode)
    if expected_size is not None and len(payload) != expected_size:
        raise FrameValidationError(
            f"Opcode 0x{opcode:02X} expects {expected_size}B payload, got {len(payload)}B"
        )

    message = parse_payload(opcode, payload)
    return DecodedFrame(
        version=version,
        opcode=opcode,
        seq=seq,
        payload=payload,
        message=message,
    )


def encode_sensor_update(msg: SensorUpdate, seq: int = 0) -> bytes:
    return encode_frame(OP_SENSOR_UPDATE, pack_sensor_update(msg), seq=seq)


def encode_telemetry(msg: Telemetry, seq: int = 0) -> bytes:
    return encode_frame(OP_TELEMETRY, pack_telemetry(msg), seq=seq)


def encode_cmd(msg: Command, seq: int = 0) -> bytes:
    return encode_frame(OP_CMD, pack_cmd(msg), seq=seq)


def encode_cmd_ack(msg: CommandAck, seq: int = 0) -> bytes:
    return encode_frame(OP_CMD_ACK, pack_cmd_ack(msg), seq=seq)


def encode_ping(token: int, seq: int = 0) -> bytes:
    return encode_frame(OP_PING, pack_ping_pong(token), seq=seq)


def encode_pong(token: int, seq: int = 0) -> bytes:
    return encode_frame(OP_PONG, pack_ping_pong(token), seq=seq)


def encode_ota_begin(msg: OtaBegin, seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_BEGIN, pack_ota_begin(msg), seq=seq)


def encode_ota_chunk(msg: OtaChunk, seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_CHUNK, pack_ota_chunk(msg), seq=seq)


def encode_ota_finalize(msg: OtaFinalize, seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_FINALIZE, pack_ota_finalize(msg), seq=seq)


def encode_ota_ack(msg: OtaAck, seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_ACK, pack_ota_ack(msg), seq=seq)


def encode_ota_query(seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_QUERY, b"", seq=seq)


def encode_ota_abort(seq: int = 0) -> bytes:
    return encode_frame(OP_OTA_ABORT, b"", seq=seq)


class FrameStreamDecoder:
    """Streaming COBS + CRC-32 frame decoder.

    Splits incoming byte chunks on 0x00 delimiters, discards empty chunks,
    COBS-decodes, validates header/length/CRC-32, and tracks statistics.
    Rejects 100% of corrupted frames without raising on malformed wire traffic.
    """

    def __init__(self, max_buffer_bytes: int = 4096) -> None:
        self._buf = bytearray()
        self._max_buffer_bytes = max_buffer_bytes
        self.rx_ok_frames: int = 0
        self.rx_crc_errors: int = 0
        self.rx_cobs_errors: int = 0

    @property
    def total_rx_errors(self) -> int:
        """Total rejected frames (COBS + CRC/header validation failures)."""
        return self.rx_crc_errors + self.rx_cobs_errors

    def reset_buffer(self) -> None:
        """Clear any partial buffered bytes (e.g., on TCP reconnect)."""
        self._buf.clear()

    def reset_stats(self) -> None:
        """Reset frame counters."""
        self.rx_ok_frames = 0
        self.rx_crc_errors = 0
        self.rx_cobs_errors = 0

    def feed(self, data: bytes | bytearray | memoryview) -> list[DecodedFrame]:
        """Feed arbitrary wire bytes and return all valid decoded frames."""
        if not data:
            return []

        self._buf.extend(data)
        frames: list[DecodedFrame] = []

        while True:
            delim_idx = self._buf.find(FRAME_DELIMITER)
            if delim_idx == -1:
                if len(self._buf) > self._max_buffer_bytes:
                    self.rx_cobs_errors += 1
                    self._buf.clear()
                break

            chunk = bytes(self._buf[:delim_idx])
            del self._buf[: delim_idx + 1]

            if not chunk:
                # Discard empty chunks (leading/consecutive 0x00 delimiters)
                continue

            try:
                frame = decode_frame(chunk)
            except CobsDecodeError:
                self.rx_cobs_errors += 1
            except FrameValidationError:
                self.rx_crc_errors += 1
            else:
                self.rx_ok_frames += 1
                frames.append(frame)

        return frames

    def get_stats(self) -> dict[str, int]:
        """Return frame decoder statistics."""
        return {
            "rx_ok_frames": self.rx_ok_frames,
            "rx_crc_errors": self.rx_crc_errors,
            "rx_cobs_errors": self.rx_cobs_errors,
            "total_rx_errors": self.total_rx_errors,
        }
