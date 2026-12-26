export type FsmState =
  | 'INIT'
  | 'AUTO_IDLE'
  | 'AUTO_FILLING'
  | 'AUTO_DRAINING'
  | 'MANUAL_OVERRIDE'
  | 'FAULT_LATCHED'

export type ControlMode = 'AUTO' | 'MANUAL'

export type UserRole = 'OPERATOR' | 'ENGINEER' | 'VIEWER'

export type TabId = 'pid' | 'historian' | 'alarms' | 'diagnostics'

export type EquipmentTag = 'P-101' | 'XV-101'

export interface Thresholds {
  ll: number
  l: number
  h: number
  hh: number
}

export interface DiagnosticsData {
  control_wcet_cycles: number
  control_last_cycles: number
  control_wcet_us: number
  control_max_jitter_us: number
  control_loop_count: number
  rx_ok_frames: number
  rx_crc_errors: number
  host_rx_ok_frames: number
  host_rx_crc_errors: number
  stack_hwm_safety: number
  stack_hwm_control: number
  stack_hwm_filter: number
  stack_hwm_comms: number
  iwdg_ok: boolean
  renode_connected: boolean
  spike_filtered_latch?: boolean
  anti_chatter_active?: boolean
}

export interface InjectedFaultsData {
  dry_supply: boolean
  pipe_burst_lps: number
  sensor_freeze: boolean
  sensor_spike: boolean
  uart_drop_rate: number
  uart_bit_flip_rate: number
}

export interface TelemetryData {
  timestamp_utc: string
  plant_ingest_monotonic_ms: number
  plant_time_ms: number
  mcu_uptime_ms: number
  fsm_state: FsmState
  control_mode: ControlMode
  pump_cmd: boolean
  valve_cmd: boolean
  pump_actual_flow_lps: number
  level_pct: number
  raw_level_pct: number
  volume_l: number
  dlevel_dt_lps: number
  inflow_lps: number
  outflow_lps: number
  pressure_kpa: number
  setpoint_pct: number
  thresholds: Thresholds
  active_faults: string[]
  latched_faults: string[]
  active_fault_mask: number
  latched_fault_mask: number
  pump_cycles: number
  pump_runtime_s: number
  valve_cycles: number
  valve_runtime_s: number
  anti_chatter_rem_s: number
  diagnostics: DiagnosticsData
  injected_faults: InjectedFaultsData
}

export type AlarmPriority = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | string

export type AlarmState =
  | 'UNACK_ACTIVE'
  | 'ACK_ACTIVE'
  | 'UNACK_CLEARED'
  | 'SHELVED'
  | 'CLEARED'
  | string

export interface AlarmRecord {
  id: number
  code: string
  priority: AlarmPriority
  state: AlarmState
  message: string
  raised_at: string
  acked_at: string | null
  acked_by: string | null
  cleared_at: string | null
  shelved_until: string | null
  shelve_reason?: string | null
  shelved_by?: string | null
}

export interface HistorianStatus {
  db_connected: boolean
  buffered_rows: number
  total_ingested: number
  total_flushed: number
  dropped_rows: number
}

export type OtaPhase =
  | 'IDLE'
  | 'ERASING'
  | 'TRANSFERRING'
  | 'VERIFYING'
  | 'REBOOTING'
  | 'COMPLETE'
  | 'FAILED'
  | 'ABORTED'

export type OtaStateName =
  | 'IDLE'
  | 'RECEIVING'
  | 'READY'
  | 'PENDING_INSTALL'
  | 'PENDING_CONFIRM'
  | 'CONFIRMED'
  | 'ROLLED_BACK'

export interface OtaFlashLayout {
  bootloader: string
  metadata: string
  active_slot: string
  staging_slot: string
  backup_slot: string
}

export interface OtaReleaseInfo {
  name: string
  filename: string
  version: string
  size_bytes: number
  size_kb: number
  crc32: number
  crc32_hex: string
  sha256: string
  sha256_prefix: string
  valid_vector_table: boolean
  is_test_rollback: boolean
}

export interface OtaProgress {
  in_progress: boolean
  phase: OtaPhase | string
  bytes_sent: number
  total_bytes: number
  percent: number
  chunks_sent: number
  total_chunks: number
  retries: number
  target_version: string | null
  active_version: string | null
  active_crc32: number
  active_crc32_hex: string
  active_sha256_prefix: string
  ota_state: OtaStateName | string
  ota_state_code: number
  boot_attempts: number
  rollback_count: number
  error: string | null
  elapsed_s: number
  reboot_transition_s: number | null
  mcu_online: boolean
}

export interface OtaStatusResponse extends OtaProgress {
  plant_reachable: boolean
  safe_to_apply: boolean
  safety_reason: string
  flash_layout: OtaFlashLayout
  releases: OtaReleaseInfo[]
}

export interface OtaFlashReleaseResponse {
  ok: boolean
  release_name: string
  version: string
  size_bytes: number
  crc32_hex: string
  sha256_prefix: string
  apply_now: boolean
  status: OtaProgress
  audit_id: number
}

export interface OtaUploadResponse {
  ok: boolean
  filename: string
  version: string
  size_bytes: number
  crc32_hex: string
  sha256_prefix: string
  apply_now: boolean
  status: OtaProgress
  audit_id: number
}

export interface OtaAbortResponse {
  ok: boolean
  status: OtaProgress
  audit_id: number
}

export interface WsOtaSummary {
  in_progress: boolean
  phase: OtaPhase | string
  percent: number
  bytes_sent: number
  total_bytes: number
  chunks_sent: number
  total_chunks: number
  retries: number
  active_version: string | null
  target_version: string | null
  ota_state: OtaStateName | string
  boot_attempts: number
  rollback_count: number
  safe_to_apply: boolean
  error: string | null
}

export interface WsTelemetryMessage {
  type: 'telemetry'
  server_ts_ms: number
  telemetry: TelemetryData
  alarms: AlarmRecord[]
  historian: HistorianStatus
  ota?: WsOtaSummary | null
}

export interface AuthSession {
  access_token: string
  token_type: string
  username: string
  role: UserRole
}

export interface LiveSample {
  ts_ms: number
  timestamp_utc: string
  level_pct: number
  raw_level_pct: number
  setpoint_pct: number
  inflow_lps: number
  outflow_lps: number
  pressure_kpa: number
  dlevel_dt_lps: number
  pump_cmd: boolean
  valve_cmd: boolean
}

export interface TrendPoint {
  timestamp_utc: string
  ts_ms: number
  level_pct: number
  setpoint_pct: number
  inflow_lps: number
  outflow_lps: number
  pressure_kpa: number
  pump_cmd: boolean
  valve_cmd: boolean
  fsm_state?: string
}

export interface AuditLogEntry {
  id: number
  timestamp_utc: string
  username: string
  role: string
  action: string
  target: string
  details: string
  result: string
}

export interface FootprintInfo {
  flash_used_bytes?: number
  flash_total_bytes?: number
  flash_pct?: number
  sram_used_bytes?: number
  sram_total_bytes?: number
  sram_pct?: number
  text_bytes?: number
  rodata_bytes?: number
  data_bytes?: number
  bss_bytes?: number
  elf_path?: string
  built_at?: string
}

export interface DiagnosticsEndpointResponse {
  diagnostics?: Partial<DiagnosticsData>
  footprint?: FootprintInfo | null
  firmware_footprint?: FootprintInfo | null
  task_stacks?: Record<string, { allocated_words?: number; hwm_words?: number }>
  historian?: Partial<HistorianStatus>
  mcu_uptime_ms?: number
  plant_time_ms?: number
  fsm_state?: string
  [key: string]: unknown
}

export interface CommandResponse {
  ok?: boolean
  status?: string
  ack_status?: number
  ack_status_name?: string
  fsm_state?: string
  cmd_id?: number
  detail?: string
  message?: string
}

export type StreamStatus = 'CONNECTING' | 'CONNECTED' | 'RECONNECTING' | 'DISCONNECTED'

export interface PendingConfirmation {
  kind: 'PUMP' | 'VALVE' | 'ESTOP' | 'OTA'
  equipmentTag: string
  equipmentName: string
  actionLabel: string
  actionValue: string
  severity: 'operator' | 'critical'
  description: string
  interlockSummary: string
  requiresReason?: boolean
  onConfirm: (reason?: string) => Promise<void>
}

export interface ToastNotice {
  id: number
  tone: 'info' | 'warning' | 'error'
  title: string
  detail: string
  timestamp: string
}

export const FAULT_DEFINITIONS: Record<
  string,
  { bit: number; hex: string; shortLabel: string; description: string; priority: AlarmPriority }
> = {
  ERR_PUMP_DRY_RUN: {
    bit: 0,
    hex: '0x0001',
    shortLabel: 'PUMP DRY-RUN',
    description: 'P-101 ON > 8.0 s with dLevel/dt < 0.05 L/s',
    priority: 'CRITICAL',
  },
  ERR_HIGH_HIGH_OVERFLOW: {
    bit: 1,
    hex: '0x0002',
    shortLabel: 'HH OVERFLOW',
    description: 'Filtered level reached High-High interlock (>= 92%)',
    priority: 'CRITICAL',
  },
  ERR_PIPE_LEAK: {
    bit: 2,
    hex: '0x0004',
    shortLabel: 'PIPE LEAK',
    description: 'Silent drain dLevel/dt < -0.10 L/s > 5.0 s while idle',
    priority: 'CRITICAL',
  },
  ERR_SENSOR_OUT_OF_RANGE: {
    bit: 3,
    hex: '0x0008',
    shortLabel: 'SENSOR RANGE',
    description: 'LT-101 raw reading < 0% or > 105% (>= 3 samples)',
    priority: 'CRITICAL',
  },
  ERR_SENSOR_SLEW_RATE: {
    bit: 4,
    hex: '0x0010',
    shortLabel: 'SENSOR SLEW',
    description: 'Sustained impossible LT-101 jump > 40% within 100 ms',
    priority: 'CRITICAL',
  },
  ERR_SENSOR_FROZEN: {
    bit: 5,
    hex: '0x0020',
    shortLabel: 'SENSOR FROZEN',
    description: 'LT-101 variance < 1e-4 for > 30 s while P-101 active',
    priority: 'CRITICAL',
  },
  ERR_WATCHDOG_TIMEOUT: {
    bit: 6,
    hex: '0x0040',
    shortLabel: 'IWDG WATCHDOG',
    description: 'Supervised FreeRTOS task missed heartbeat deadline',
    priority: 'CRITICAL',
  },
  ERR_COMMS_TIMEOUT: {
    bit: 7,
    hex: '0x0080',
    shortLabel: 'COMMS TIMEOUT',
    description: 'No valid OP_SENSOR_UPDATE received on USART2 > 2.0 s',
    priority: 'HIGH',
  },
  ERR_LOW_LOW_LEVEL: {
    bit: 8,
    hex: '0x0100',
    shortLabel: 'LL LEVEL',
    description: 'Filtered level reached Low-Low interlock (<= 10%)',
    priority: 'HIGH',
  },
  ERR_ESTOP: {
    bit: 9,
    hex: '0x0200',
    shortLabel: 'EMERGENCY STOP',
    description: 'Operator Emergency Stop asserted (all actuators safe)',
    priority: 'CRITICAL',
  },
}

export const DEFAULT_THRESHOLDS: Thresholds = {
  ll: 10.0,
  l: 30.0,
  h: 80.0,
  hh: 92.0,
}

export function formatRuntimeHms(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds))
  const hours = Math.floor(s / 3600)
  const mins = Math.floor((s % 3600) / 60)
  const secs = s % 60
  return `${String(hours).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
}

export function formatUtcTimeShort(isoOrMs: string | number | null | undefined): string {
  if (isoOrMs === null || isoOrMs === undefined || isoOrMs === '') return '—'
  const d = typeof isoOrMs === 'number' ? new Date(isoOrMs) : new Date(isoOrMs)
  if (Number.isNaN(d.getTime())) return String(isoOrMs)
  const hh = String(d.getUTCHours()).padStart(2, '0')
  const mm = String(d.getUTCMinutes()).padStart(2, '0')
  const ss = String(d.getUTCSeconds()).padStart(2, '0')
  const ds = String(Math.floor(d.getUTCMilliseconds() / 100))
  return `${hh}:${mm}:${ss}.${ds}`
}

export function formatUtcDateTime(isoOrMs: string | number | null | undefined): string {
  if (isoOrMs === null || isoOrMs === undefined || isoOrMs === '') return '—'
  const d = typeof isoOrMs === 'number' ? new Date(isoOrMs) : new Date(isoOrMs)
  if (Number.isNaN(d.getTime())) return String(isoOrMs)
  const y = d.getUTCFullYear()
  const mo = String(d.getUTCMonth() + 1).padStart(2, '0')
  const da = String(d.getUTCDate()).padStart(2, '0')
  const hh = String(d.getUTCHours()).padStart(2, '0')
  const mm = String(d.getUTCMinutes()).padStart(2, '0')
  const ss = String(d.getUTCSeconds()).padStart(2, '0')
  return `${y}-${mo}-${da} ${hh}:${mm}:${ss}`
}

export function formatFirmwareVersion(version: string | null | undefined): string {
  if (!version) return '—'
  const trimmed = version.trim()
  if (!trimmed || trimmed.toLowerCase() === 'unknown') return '—'
  return trimmed.startsWith('v') || trimmed.startsWith('V') ? `v${trimmed.slice(1)}` : `v${trimmed}`
}

