"""Pydantic v2 schemas matching docs/INTERFACE_CONTRACT.md verbatim."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Auth & RBAC
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    role: str


class UserInfo(BaseModel):
    id: int | None = None
    username: str
    role: str


# ---------------------------------------------------------------------------
# Telemetry Ingest & Broadcast
# ---------------------------------------------------------------------------


class ThresholdsSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    ll: float = 10.0
    l: float = 30.0
    h: float = 80.0
    hh: float = 92.0


class DiagnosticsPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    control_wcet_cycles: int = 0
    control_last_cycles: int = 0
    control_wcet_us: float = 0.0
    control_max_jitter_us: int = 0
    control_loop_count: int = 0
    rx_ok_frames: int = 0
    rx_crc_errors: int = 0
    host_rx_ok_frames: int = 0
    host_rx_crc_errors: int = 0
    stack_hwm_safety: int = 0
    stack_hwm_control: int = 0
    stack_hwm_filter: int = 0
    stack_hwm_comms: int = 0
    iwdg_ok: bool = True
    renode_connected: bool = False


class InjectedFaultsPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    dry_supply: bool = False
    pipe_burst_lps: float = 0.0
    sensor_freeze: bool = False
    sensor_spike: bool = False
    uart_drop_rate: float = 0.0
    uart_bit_flip_rate: float = 0.0


class TelemetryIngest(BaseModel):
    """Telemetry payload ingested from Tier 2 Plant & SIL Bridge."""

    model_config = ConfigDict(extra="allow")

    timestamp_utc: str | None = None
    plant_ingest_monotonic_ms: float | None = None
    plant_time_ms: int = 0
    mcu_uptime_ms: int = 0
    fsm_state: str = "INIT"
    control_mode: str = "AUTO"
    pump_cmd: bool = False
    valve_cmd: bool = False
    pump_actual_flow_lps: float = 0.0
    level_pct: float = 0.0
    raw_level_pct: float = 0.0
    volume_l: float = 0.0
    dlevel_dt_lps: float = 0.0
    inflow_lps: float = 0.0
    outflow_lps: float = 0.0
    pressure_kpa: float = 0.0
    setpoint_pct: float = 60.0
    thresholds: ThresholdsSchema = Field(default_factory=ThresholdsSchema)
    active_faults: list[str] = Field(default_factory=list)
    latched_faults: list[str] = Field(default_factory=list)
    active_fault_mask: int = 0
    latched_fault_mask: int = 0
    pump_cycles: int = 0
    pump_runtime_s: int = 0
    valve_cycles: int = 0
    valve_runtime_s: int = 0
    anti_chatter_rem_s: int = 0
    diagnostics: DiagnosticsPayload = Field(default_factory=DiagnosticsPayload)
    injected_faults: InjectedFaultsPayload = Field(default_factory=InjectedFaultsPayload)


# ---------------------------------------------------------------------------
# Operator Commands
# ---------------------------------------------------------------------------


class ModeCommandRequest(BaseModel):
    mode: Literal["AUTO", "MANUAL"]


class PumpCommandRequest(BaseModel):
    action: Literal["START", "STOP"]
    confirmed: bool = False


class ValveCommandRequest(BaseModel):
    action: Literal["OPEN", "CLOSE"]
    confirmed: bool = False


class SetpointCommandRequest(BaseModel):
    setpoint_pct: float = Field(..., ge=0.0, le=100.0)


class ThresholdsCommandRequest(BaseModel):
    ll: float | None = Field(default=None, ge=0.0, le=100.0)
    l: float | None = Field(default=None, ge=0.0, le=100.0)
    h: float | None = Field(default=None, ge=0.0, le=100.0)
    hh: float | None = Field(default=None, ge=0.0, le=100.0)


class ResetFaultCommandRequest(BaseModel):
    reason: str | None = None


class EstopCommandRequest(BaseModel):
    reason: str | None = None


# ---------------------------------------------------------------------------
# ISA-18.2 Alarms
# ---------------------------------------------------------------------------


class AlarmAckRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class AlarmShelveRequest(BaseModel):
    duration_minutes: int = Field(..., ge=1, le=1440)
    reason: str = Field(..., min_length=1, max_length=500)


class AlarmResponse(BaseModel):
    id: int
    code: str
    priority: str
    state: str
    message: str
    raised_at: str
    acked_at: str | None = None
    acked_by: str | None = None
    cleared_at: str | None = None
    shelved_until: str | None = None
    shelved_by: str | None = None
    shelve_reason: str | None = None
    ack_note: str | None = None


# ---------------------------------------------------------------------------
# Historian & Audit
# ---------------------------------------------------------------------------


class HistorianStatusResponse(BaseModel):
    db_connected: bool
    buffered_rows: int
    total_ingested: int
    total_flushed: int
    dropped_rows: int = 0


class AuditLogResponse(BaseModel):
    id: int
    created_at: str
    username: str
    role: str
    action: str
    target: str
    details_json: str
    details: dict[str, Any] = Field(default_factory=dict)
    result: str
    client_ip: str | None = None


# ---------------------------------------------------------------------------
# SIL Fault Injection Proxy
# ---------------------------------------------------------------------------


class DrySupplyFaultRequest(BaseModel):
    enabled: bool


class PipeBurstFaultRequest(BaseModel):
    rate_lps: float = Field(..., ge=0.0, le=100.0)


class SensorFreezeFaultRequest(BaseModel):
    enabled: bool


class SensorSpikeFaultRequest(BaseModel):
    enabled: bool
    magnitude_pct: float | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    persistent: bool | None = None


class UartCorruptionFaultRequest(BaseModel):
    drop_rate: float = Field(..., ge=0.0, le=1.0)
    bit_flip_rate: float = Field(..., ge=0.0, le=1.0)


class ResetPlantRequest(BaseModel):
    initial_level_pct: float | None = Field(default=None, ge=0.0, le=100.0)


# ---------------------------------------------------------------------------
# Over-The-Air (OTA) Firmware Update (docs/INTERFACE_CONTRACT.md Section 5.5)
# ---------------------------------------------------------------------------


class OtaFlashLayout(BaseModel):
    bootloader: str = "Sector 0 @ 0x08000000 (16 KB)"
    metadata: str = "Sector 1 @ 0x08004000 (16 KB)"
    active_slot: str = "Sector 5 @ 0x08020000 (128 KB)"
    staging_slot: str = "Sector 6 @ 0x08040000 (128 KB)"
    backup_slot: str = "Sector 7 @ 0x08060000 (128 KB)"


class OtaReleaseInfo(BaseModel):
    name: str
    filename: str
    version: str
    size_bytes: int
    size_kb: float
    crc32: int
    crc32_hex: str
    sha256: str
    sha256_prefix: str
    valid_vector_table: bool
    is_test_rollback: bool = False


class OtaStatusResponse(BaseModel):
    in_progress: bool = False
    phase: str = "IDLE"
    bytes_sent: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    chunks_sent: int = 0
    total_chunks: int = 0
    retries: int = 0
    target_version: str | None = None
    active_version: str = "unknown"
    active_crc32: int = 0
    active_crc32_hex: str = "0x00000000"
    active_sha256_prefix: str = "0000000000000000"
    ota_state: str = "IDLE"
    ota_state_code: int = 0
    boot_attempts: int = 0
    rollback_count: int = 0
    error: str | None = None
    elapsed_s: float = 0.0
    reboot_transition_s: float | None = None
    mcu_online: bool = False
    plant_reachable: bool = False
    safe_to_apply: bool = False
    safety_reason: str = ""
    flash_layout: OtaFlashLayout = Field(default_factory=OtaFlashLayout)
    releases: list[OtaReleaseInfo] = Field(default_factory=list)


class OtaFlashReleaseRequest(BaseModel):
    release_name: str = Field(..., min_length=1, max_length=256)
    confirmed: bool = False
    apply_now: bool = True


class OtaCompactStatus(BaseModel):
    in_progress: bool = False
    phase: str = "IDLE"
    percent: float = 0.0
    bytes_sent: int = 0
    total_bytes: int = 0
    chunks_sent: int = 0
    total_chunks: int = 0
    retries: int = 0
    active_version: str = "unknown"
    target_version: str | None = None
    ota_state: str = "IDLE"
    boot_attempts: int = 0
    rollback_count: int = 0
    safe_to_apply: bool = False
    error: str | None = None

