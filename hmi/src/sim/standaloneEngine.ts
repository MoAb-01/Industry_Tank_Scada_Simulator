import {
  DEFAULT_THRESHOLDS,
  FAULT_DEFINITIONS,
  type AlarmRecord,
  type AuditLogEntry,
  type AuthSession,
  type CommandResponse,
  type ControlMode,
  type DiagnosticsEndpointResponse,
  type FsmState,
  type HistorianStatus,
  type InjectedFaultsData,
  type OtaAbortResponse,
  type OtaFlashLayout,
  type OtaFlashReleaseResponse,
  type OtaProgress,
  type OtaReleaseInfo,
  type OtaStatusResponse,
  type OtaUploadResponse,
  type TelemetryData,
  type Thresholds,
  type TrendPoint,
  type WsTelemetryMessage,
} from '../types/scada'

export const IS_STANDALONE = import.meta.env.VITE_STANDALONE === 'true'

const TANK_CAPACITY_L = 1000.0
const PUMP_RATED_LPS = 8.0
const VALVE_MAX_LPS = 6.5
const MAX_TREND_HISTORY = 3600

const FLASH_LAYOUT: OtaFlashLayout = {
  bootloader: 'Sector 0 (0x08000000, 16 KB, immutable)',
  metadata: 'Sector 1 (0x08004000, 16 KB, dual-slot header)',
  active_slot: 'Sector 5 (0x08020000, 128 KB, Active App)',
  staging_slot: 'Sector 6 (0x08040000, 128 KB, OTA Staging)',
  backup_slot: 'Sector 7 (0x08060000, 128 KB, Rollback Backup)',
}

const PREVIEW_RELEASES: OtaReleaseInfo[] = [
  {
    name: 'v1.0.0',
    filename: 'tank_controller_v1.0.0.bin',
    version: '1.0.0',
    size_bytes: 34812,
    size_kb: 34.0,
    crc32: 0x4a91c3e2,
    crc32_hex: '0x4A91C3E2',
    sha256: '7c8e91a4f02b3d1e5c6a7b8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f',
    sha256_prefix: '7c8e91a4f02b',
    valid_vector_table: true,
    is_test_rollback: false,
  },
  {
    name: 'v1.1.0',
    filename: 'tank_controller_v1.1.0.bin',
    version: '1.1.0',
    size_bytes: 35120,
    size_kb: 34.3,
    crc32: 0x8f22d109,
    crc32_hex: '0x8F22D109',
    sha256: '3b1f4c7e9a2d5f80123456789abcdef0123456789abcdef0123456789abcdef0',
    sha256_prefix: '3b1f4c7e9a2d',
    valid_vector_table: true,
    is_test_rollback: false,
  },
  {
    name: 'bad_rollback',
    filename: 'tank_controller_bad_rollback.bin',
    version: '1.9.9-bad',
    size_bytes: 34944,
    size_kb: 34.1,
    crc32: 0xdeadbeef,
    crc32_hex: '0xDEADBEEF',
    sha256: 'deadbeef00112233445566778899aabbccddeeff00112233445566778899aabb',
    sha256_prefix: 'deadbeef0011',
    valid_vector_table: true,
    is_test_rollback: true,
  },
]

type TelemetryListener = (msg: WsTelemetryMessage) => void

class StandaloneSilEngine {
  private timer: number | null = null
  private listeners = new Set<TelemetryListener>()

  // Time & counters
  private startWallMs = Date.now()
  private plantTimeMs = 0
  private mcuUptimeMs = 0
  private loopCount = 0
  private rxOkFrames = 1200
  private rxCrcErrors = 0
  private cmdId = 1
  private auditId = 1
  private alarmSeq = 1

  // Process state (TK-101)
  private levelPct = 45.0
  private rawLevelPct = 45.0
  private filteredLevelPct = 45.0
  private prevFilteredLevelPct = 45.0
  private dlevelDtLps = 0.0
  private pumpFlowLps = 0.0
  private outflowLps = 0.0

  // Control state
  private controlMode: ControlMode = 'AUTO'
  private fsmState: FsmState = 'AUTO_IDLE'
  private setpointPct = 60.0
  private thresholds: Thresholds = { ...DEFAULT_THRESHOLDS }
  private pumpCmd = false
  private valveCmd = false
  private manualPumpReq = false
  private manualValveReq = false
  private pumpCycles = 1
  private pumpRuntimeS = 40.0
  private valveCycles = 1
  private valveRuntimeS = 18.0
  private antiChatterRemS = 0.0

  // Interlock timers & latches
  private estopAsserted = false
  private dryRunTimerS = 0.0
  private pipeLeakTimerS = 0.0
  private sensorOorCount = 0
  private sensorFrozenTimerS = 0.0
  private commsTimeoutTimerS = 0.0
  private frozenLevelSnapshot = 45.0
  private spikeTimerMs = 0
  private spikeMagnitudePct = 0
  private spikePersistent = false
  private spikeFilteredLatch = false

  private activeFaults = new Set<string>()
  private latchedFaults = new Set<string>()

  // Injected faults
  private injectedFaults: InjectedFaultsData = {
    dry_supply: false,
    pipe_burst_lps: 0.0,
    sensor_freeze: false,
    sensor_spike: false,
    uart_drop_rate: 0.0,
    uart_bit_flip_rate: 0.0,
  }

  // Alarms, trends, audit
  private alarms: AlarmRecord[] = []
  private trendHistory: TrendPoint[] = []
  private auditLog: AuditLogEntry[] = []
  private totalIngested = 0

  // Simulated OTA state
  private otaTimer: number | null = null
  private otaStartedAtMs = 0
  private otaState: OtaProgress = {
    in_progress: false,
    phase: 'IDLE',
    bytes_sent: 0,
    total_bytes: 0,
    percent: 0,
    chunks_sent: 0,
    total_chunks: 0,
    retries: 0,
    target_version: null,
    active_version: '1.0.0',
    active_crc32: PREVIEW_RELEASES[0].crc32,
    active_crc32_hex: PREVIEW_RELEASES[0].crc32_hex,
    active_sha256_prefix: PREVIEW_RELEASES[0].sha256_prefix,
    ota_state: 'CONFIRMED',
    ota_state_code: 5,
    boot_attempts: 0,
    rollback_count: 0,
    error: null,
    elapsed_s: 0,
    reboot_transition_s: null,
    mcu_online: true,
  }

  constructor() {
    // Seed 30 seconds of calm historical trend data so Trends tab looks populated immediately
    const now = Date.now()
    for (let i = 30; i >= 1; i--) {
      const ts = now - i * 1000
      const lvl = 45.0 + Math.sin(i * 0.25) * 0.12
      this.trendHistory.push({
        timestamp_utc: new Date(ts).toISOString(),
        ts_ms: ts,
        level_pct: Number(lvl.toFixed(2)),
        setpoint_pct: this.setpointPct,
        inflow_lps: 0,
        outflow_lps: 0,
        pressure_kpa: Number((lvl * 0.1962).toFixed(2)),
        pump_cmd: false,
        valve_cmd: false,
        fsm_state: 'AUTO_IDLE',
      })
    }
    this.totalIngested = this.trendHistory.length
  }

  public start(): void {
    if (this.timer !== null) return
    this.timer = window.setInterval(() => this.tick(), 100)
  }

  public subscribe(listener: TelemetryListener): () => void {
    this.listeners.add(listener)
    this.start()
    listener(this.buildWsMessage())
    return () => {
      this.listeners.delete(listener)
    }
  }

  private setPump(next: boolean): void {
    if (next && !this.pumpCmd) {
      this.pumpCycles += 1
      this.antiChatterRemS = 2.0
    }
    this.pumpCmd = next
  }

  private setValve(next: boolean): void {
    if (next && !this.valveCmd) {
      this.valveCycles += 1
    }
    this.valveCmd = next
  }

  private tick(): void {
    const dtStep = 0.1 // 10 Hz outer tick
    const subSteps = 5 // 50 Hz RK2 physics sub-stepping
    const h = dtStep / subSteps

    this.plantTimeMs += 100
    this.mcuUptimeMs += 100
    this.loopCount += 1
    this.rxOkFrames += 1

    if (this.injectedFaults.uart_bit_flip_rate > 0) {
      if (Math.random() < this.injectedFaults.uart_bit_flip_rate) {
        this.rxCrcErrors += 1
      }
    }

    if (this.antiChatterRemS > 0) {
      this.antiChatterRemS = Math.max(0, this.antiChatterRemS - dtStep)
    }

    // 1. Physics integration (50 Hz RK2)
    for (let s = 0; s < subSteps; s++) {
      const targetPumpFlow =
        this.pumpCmd && !this.injectedFaults.dry_supply ? PUMP_RATED_LPS : 0.0
      // First-order pump inertia (tau = 0.7s)
      const k1p = (targetPumpFlow - this.pumpFlowLps) / 0.7
      const midP = this.pumpFlowLps + k1p * h
      const k2p = (targetPumpFlow - midP) / 0.7
      this.pumpFlowLps = Math.max(0, this.pumpFlowLps + 0.5 * (k1p + k2p) * h)

      const headRatio = Math.max(0, this.levelPct / 100.0)
      const valveFlow = this.valveCmd ? VALVE_MAX_LPS * Math.sqrt(headRatio) : 0.0
      const leakFlow =
        this.injectedFaults.pipe_burst_lps > 0 && this.levelPct > 0.1
          ? this.injectedFaults.pipe_burst_lps
          : 0.0
      this.outflowLps = valveFlow + leakFlow

      const netFlowLps = this.pumpFlowLps - this.outflowLps
      const dLevelPct = (netFlowLps / TANK_CAPACITY_L) * 100.0 * h
      this.levelPct = Math.max(0, Math.min(100, this.levelPct + dLevelPct))
    }

    if (this.pumpCmd) this.pumpRuntimeS += dtStep
    if (this.valveCmd) this.valveRuntimeS += dtStep

    // 2. Sensor model (LT-101)
    if (this.injectedFaults.sensor_freeze) {
      this.rawLevelPct = this.frozenLevelSnapshot
    } else {
      const noise = (Math.random() - 0.5) * 0.14
      let reading = this.levelPct + noise
      if (this.injectedFaults.sensor_spike) {
        reading += this.spikeMagnitudePct
        if (!this.spikePersistent) {
          this.spikeTimerMs -= 100
          if (this.spikeTimerMs <= 0) {
            this.injectedFaults.sensor_spike = false
            this.spikeMagnitudePct = 0
          }
        }
      }
      this.rawLevelPct = reading
    }

    // Slew-rate / median filter check
    const rawDelta = Math.abs(this.rawLevelPct - this.filteredLevelPct)
    let slewTripped = false
    if (rawDelta > 40.0) {
      this.spikeFilteredLatch = true
      if (this.spikePersistent) {
        slewTripped = true
      }
    } else {
      this.filteredLevelPct = this.filteredLevelPct * 0.35 + this.rawLevelPct * 0.65
    }

    const dLevelPctPerS = (this.filteredLevelPct - this.prevFilteredLevelPct) / dtStep
    this.prevFilteredLevelPct = this.filteredLevelPct
    this.dlevelDtLps = (dLevelPctPerS / 100.0) * TANK_CAPACITY_L

    // 3. Evaluate 10 safety interlocks
    this.activeFaults.clear()

    if (this.estopAsserted) {
      this.tripFault('ERR_ESTOP')
    }
    if (this.filteredLevelPct >= this.thresholds.hh) {
      this.tripFault('ERR_HIGH_HIGH_OVERFLOW')
    }
    if (this.filteredLevelPct <= this.thresholds.ll) {
      this.tripFault('ERR_LOW_LOW_LEVEL')
    }

    // Dry-run pump check
    if (this.pumpCmd && this.dlevelDtLps < 0.05) {
      this.dryRunTimerS += dtStep
      if (this.dryRunTimerS >= 8.0) {
        this.tripFault('ERR_PUMP_DRY_RUN')
      }
    } else {
      this.dryRunTimerS = 0
    }

    // Silent pipe leak check while idle
    if (!this.pumpCmd && !this.valveCmd && this.dlevelDtLps < -0.1) {
      this.pipeLeakTimerS += dtStep
      if (this.pipeLeakTimerS >= 5.0) {
        this.tripFault('ERR_PIPE_LEAK')
      }
    } else {
      this.pipeLeakTimerS = 0
    }

    // Sensor OOR
    if (this.rawLevelPct < 0.0 || this.rawLevelPct > 105.0) {
      this.sensorOorCount += 1
      if (this.sensorOorCount >= 3) {
        this.tripFault('ERR_SENSOR_OUT_OF_RANGE')
      }
    } else {
      this.sensorOorCount = 0
    }

    // Sensor slew rate
    if (slewTripped) {
      this.tripFault('ERR_SENSOR_SLEW_RATE')
    }

    // Sensor frozen while pumping
    if (this.injectedFaults.sensor_freeze && this.pumpCmd) {
      this.sensorFrozenTimerS += dtStep
      if (this.sensorFrozenTimerS >= 12.0) {
        this.tripFault('ERR_SENSOR_FROZEN')
      }
    } else {
      this.sensorFrozenTimerS = 0
    }

    // Comms timeout on extreme UART drop rate
    if (this.injectedFaults.uart_drop_rate >= 0.9) {
      this.commsTimeoutTimerS += dtStep
      if (this.commsTimeoutTimerS >= 2.0) {
        this.tripFault('ERR_COMMS_TIMEOUT')
      }
    } else {
      this.commsTimeoutTimerS = 0
    }

    // 4. FSM Execution
    if (this.latchedFaults.size > 0) {
      this.fsmState = 'FAULT_LATCHED'
      this.setPump(false)
      this.setValve(false)
    } else if (this.controlMode === 'MANUAL') {
      this.fsmState = 'MANUAL_OVERRIDE'
      this.setPump(this.manualPumpReq)
      this.setValve(this.manualValveReq)
    } else {
      // AUTO hysteresis control around setpoint
      const lowBand = this.setpointPct - 2.0
      const highBand = this.setpointPct + 4.0

      if (this.filteredLevelPct < lowBand) {
        if (!this.pumpCmd && this.antiChatterRemS <= 0) {
          this.setPump(true)
        }
        this.setValve(false)
        this.fsmState = 'AUTO_FILLING'
      } else if (this.filteredLevelPct > highBand) {
        this.setPump(false)
        this.setValve(true)
        this.fsmState = 'AUTO_DRAINING'
      } else {
        if (this.fsmState === 'AUTO_FILLING' && this.filteredLevelPct >= this.setpointPct) {
          this.setPump(false)
          this.fsmState = 'AUTO_IDLE'
        } else if (this.fsmState === 'AUTO_DRAINING' && this.filteredLevelPct <= this.setpointPct) {
          this.setValve(false)
          this.fsmState = 'AUTO_IDLE'
        } else if (!this.pumpCmd && !this.valveCmd) {
          this.fsmState = 'AUTO_IDLE'
        }
      }
    }

    // 5. Update ISA-18.2 alarms
    this.syncAlarms()

    // 6. Append to trend history (every 2 ticks = 5 Hz)
    if (this.loopCount % 2 === 0) {
      const nowMs = Date.now()
      this.trendHistory.push({
        timestamp_utc: new Date(nowMs).toISOString(),
        ts_ms: nowMs,
        level_pct: Number(this.filteredLevelPct.toFixed(2)),
        setpoint_pct: this.setpointPct,
        inflow_lps: Number(this.pumpFlowLps.toFixed(2)),
        outflow_lps: Number(this.outflowLps.toFixed(2)),
        pressure_kpa: Number((this.filteredLevelPct * 0.1962).toFixed(2)),
        pump_cmd: this.pumpCmd,
        valve_cmd: this.valveCmd,
        fsm_state: this.fsmState,
      })
      if (this.trendHistory.length > MAX_TREND_HISTORY) {
        this.trendHistory.shift()
      }
      this.totalIngested += 1
    }

    // 7. Broadcast frame
    const msg = this.buildWsMessage()
    for (const listener of this.listeners) {
      listener(msg)
    }
  }

  private tripFault(code: string): void {
    this.activeFaults.add(code)
    this.latchedFaults.add(code)
  }

  private syncAlarms(): void {
    const nowIso = new Date().toISOString()
    const activeCodes = new Map<string, { priority: string; message: string }>()

    for (const code of this.activeFaults) {
      const def = FAULT_DEFINITIONS[code]
      activeCodes.set(code, {
        priority: def?.priority ?? 'CRITICAL',
        message: def?.description ?? code,
      })
    }
    if (this.filteredLevelPct >= this.thresholds.h && !this.activeFaults.has('ERR_HIGH_HIGH_OVERFLOW')) {
      activeCodes.set('ALM_HIGH_LEVEL', {
        priority: 'MEDIUM',
        message: 'Tank TK-101 level above High operational limit (H)',
      })
    }
    if (this.filteredLevelPct <= this.thresholds.l && !this.activeFaults.has('ERR_LOW_LOW_LEVEL')) {
      activeCodes.set('ALM_LOW_LEVEL', {
        priority: 'MEDIUM',
        message: 'Tank TK-101 level below Low operational limit (L)',
      })
    }

    // Expire shelves
    const nowMs = Date.now()
    for (const alarm of this.alarms) {
      if (alarm.state === 'SHELVED' && alarm.shelved_until && Date.parse(alarm.shelved_until) <= nowMs) {
        alarm.shelved_until = null
        alarm.state = activeCodes.has(alarm.code) ? 'UNACK_ACTIVE' : 'CLEARED'
      }
    }

    // Raise or keep active
    for (const [code, info] of activeCodes) {
      const existing = this.alarms.find((a) => a.code === code && a.state !== 'CLEARED')
      if (!existing) {
        this.alarms.unshift({
          id: this.alarmSeq++,
          code,
          priority: info.priority,
          state: 'UNACK_ACTIVE',
          message: info.message,
          raised_at: nowIso,
          acked_at: null,
          acked_by: null,
          cleared_at: null,
          shelved_until: null,
        })
      } else if (existing.state === 'UNACK_CLEARED') {
        existing.state = 'UNACK_ACTIVE'
        existing.cleared_at = null
      }
    }

    // Transition cleared alarms
    for (const alarm of this.alarms) {
      if (alarm.state === 'CLEARED' || alarm.state === 'SHELVED') continue
      if (!activeCodes.has(alarm.code)) {
        if (alarm.state === 'UNACK_ACTIVE') {
          alarm.state = 'UNACK_CLEARED'
          alarm.cleared_at = nowIso
        } else if (alarm.state === 'ACK_ACTIVE') {
          alarm.state = 'CLEARED'
          alarm.cleared_at = nowIso
        }
      }
    }

    if (this.alarms.length > 80) {
      this.alarms = this.alarms.slice(0, 80)
    }
  }

  private computeMask(codes: Set<string>): number {
    let mask = 0
    for (const code of codes) {
      const def = FAULT_DEFINITIONS[code]
      if (def) mask |= 1 << def.bit
    }
    return mask
  }

  private buildTelemetry(): TelemetryData {
    const nowIso = new Date().toISOString()
    return {
      timestamp_utc: nowIso,
      plant_ingest_monotonic_ms: Date.now() - this.startWallMs,
      plant_time_ms: this.plantTimeMs,
      mcu_uptime_ms: this.mcuUptimeMs,
      fsm_state: this.fsmState,
      control_mode: this.controlMode,
      pump_cmd: this.pumpCmd,
      valve_cmd: this.valveCmd,
      pump_actual_flow_lps: Number(this.pumpFlowLps.toFixed(2)),
      level_pct: Number(this.filteredLevelPct.toFixed(2)),
      raw_level_pct: Number(this.rawLevelPct.toFixed(2)),
      volume_l: Number(((this.filteredLevelPct / 100.0) * TANK_CAPACITY_L).toFixed(1)),
      dlevel_dt_lps: Number(this.dlevelDtLps.toFixed(3)),
      inflow_lps: Number(this.pumpFlowLps.toFixed(2)),
      outflow_lps: Number(this.outflowLps.toFixed(2)),
      pressure_kpa: Number((this.filteredLevelPct * 0.1962).toFixed(2)),
      setpoint_pct: this.setpointPct,
      thresholds: { ...this.thresholds },
      active_faults: Array.from(this.activeFaults),
      latched_faults: Array.from(this.latchedFaults),
      active_fault_mask: this.computeMask(this.activeFaults),
      latched_fault_mask: this.computeMask(this.latchedFaults),
      pump_cycles: this.pumpCycles,
      pump_runtime_s: Number(this.pumpRuntimeS.toFixed(1)),
      valve_cycles: this.valveCycles,
      valve_runtime_s: Number(this.valveRuntimeS.toFixed(1)),
      anti_chatter_rem_s: Number(this.antiChatterRemS.toFixed(1)),
      diagnostics: {
        control_wcet_cycles: 1615,
        control_last_cycles: 1520 + (this.loopCount % 64),
        control_wcet_us: 9.61,
        control_max_jitter_us: 1.0,
        control_loop_count: this.loopCount,
        rx_ok_frames: this.rxOkFrames,
        rx_crc_errors: this.rxCrcErrors,
        host_rx_ok_frames: this.rxOkFrames,
        host_rx_crc_errors: this.rxCrcErrors,
        stack_hwm_safety: 192,
        stack_hwm_control: 168,
        stack_hwm_filter: 184,
        stack_hwm_comms: 148,
        iwdg_ok: true,
        renode_connected: true,
        spike_filtered_latch: this.spikeFilteredLatch,
        anti_chatter_active: this.antiChatterRemS > 0,
      },
      injected_faults: { ...this.injectedFaults },
    }
  }

  private buildWsMessage(): WsTelemetryMessage {
    const safeToApply = !this.pumpCmd && !this.valveCmd
    return {
      type: 'telemetry',
      server_ts_ms: Date.now(),
      telemetry: this.buildTelemetry(),
      alarms: this.alarms.map((a) => ({ ...a })),
      historian: this.getHistorianStatus(),
      ota: {
        in_progress: this.otaState.in_progress,
        phase: this.otaState.phase,
        percent: this.otaState.percent,
        bytes_sent: this.otaState.bytes_sent,
        total_bytes: this.otaState.total_bytes,
        chunks_sent: this.otaState.chunks_sent,
        total_chunks: this.otaState.total_chunks,
        retries: this.otaState.retries,
        active_version: this.otaState.active_version,
        target_version: this.otaState.target_version,
        ota_state: this.otaState.ota_state,
        boot_attempts: this.otaState.boot_attempts,
        rollback_count: this.otaState.rollback_count,
        safe_to_apply: safeToApply,
        error: this.otaState.error,
      },
    }
  }

  private recordAudit(action: string, target: string, details: string, result = 'OK'): number {
    const id = this.auditId++
    this.auditLog.unshift({
      id,
      timestamp_utc: new Date().toISOString(),
      username: 'operator',
      role: 'OPERATOR',
      action,
      target,
      details,
      result,
    })
    if (this.auditLog.length > 200) this.auditLog.pop()
    return id
  }

  // --- Public API handlers ---

  public login(username: string): AuthSession {
    const role =
      username.toLowerCase() === 'engineer'
        ? 'ENGINEER'
        : username.toLowerCase() === 'viewer'
          ? 'VIEWER'
          : 'OPERATOR'
    return {
      access_token: 'standalone-preview-token',
      token_type: 'bearer',
      username,
      role,
    }
  }

  public setMode(mode: ControlMode): CommandResponse {
    this.controlMode = mode
    if (mode === 'MANUAL') {
      this.manualPumpReq = this.pumpCmd
      this.manualValveReq = this.valveCmd
    }
    this.recordAudit('SET_MODE', 'TK-101', `Mode -> ${mode}`)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public setPumpCommand(action: 'START' | 'STOP'): CommandResponse {
    if (this.latchedFaults.size > 0) {
      return {
        ok: false,
        ack_status: 2,
        ack_status_name: 'ACK_REJECTED_FAULT_LATCHED',
        fsm_state: this.fsmState,
        cmd_id: this.cmdId++,
      }
    }
    this.controlMode = 'MANUAL'
    this.manualPumpReq = action === 'START'
    this.setPump(this.manualPumpReq)
    this.fsmState = 'MANUAL_OVERRIDE'
    this.recordAudit('MANUAL_PUMP', 'P-101', `P-101 ${action}`)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public setValveCommand(action: 'OPEN' | 'CLOSE'): CommandResponse {
    if (this.latchedFaults.size > 0) {
      return {
        ok: false,
        ack_status: 2,
        ack_status_name: 'ACK_REJECTED_FAULT_LATCHED',
        fsm_state: this.fsmState,
        cmd_id: this.cmdId++,
      }
    }
    this.controlMode = 'MANUAL'
    this.manualValveReq = action === 'OPEN'
    this.setValve(this.manualValveReq)
    this.fsmState = 'MANUAL_OVERRIDE'
    this.recordAudit('MANUAL_VALVE', 'XV-101', `XV-101 ${action}`)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public setSetpoint(sp: number): CommandResponse {
    const clamped = Math.max(5, Math.min(95, sp))
    this.setpointPct = Number(clamped.toFixed(1))
    this.recordAudit('SET_SETPOINT', 'TK-101', `SP -> ${this.setpointPct}%`)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public setThresholds(partial: Partial<Thresholds>): CommandResponse {
    this.thresholds = {
      ll: partial.ll ?? this.thresholds.ll,
      l: partial.l ?? this.thresholds.l,
      h: partial.h ?? this.thresholds.h,
      hh: partial.hh ?? this.thresholds.hh,
    }
    this.recordAudit('SET_THRESHOLDS', 'TK-101', JSON.stringify(this.thresholds))
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public resetFaults(reason: string): CommandResponse {
    this.estopAsserted = false
    this.activeFaults.delete('ERR_ESTOP')

    // Re-check if any physical fault is still active
    if (this.activeFaults.size > 0) {
      return {
        ok: false,
        ack_status: 3,
        ack_status_name: 'ACK_FAULT_STILL_ACTIVE',
        fsm_state: this.fsmState,
        cmd_id: this.cmdId++,
        detail: `Active fault(s) still present: ${Array.from(this.activeFaults).join(', ')}`,
      }
    }

    this.latchedFaults.clear()
    this.dryRunTimerS = 0
    this.pipeLeakTimerS = 0
    this.sensorOorCount = 0
    this.sensorFrozenTimerS = 0
    this.commsTimeoutTimerS = 0
    this.spikeFilteredLatch = false
    this.fsmState = this.controlMode === 'MANUAL' ? 'MANUAL_OVERRIDE' : 'AUTO_IDLE'
    this.recordAudit('RESET_FAULT', 'TK-101', reason)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  public assertEstop(reason: string): CommandResponse {
    this.estopAsserted = true
    this.tripFault('ERR_ESTOP')
    this.setPump(false)
    this.setValve(false)
    this.manualPumpReq = false
    this.manualValveReq = false
    this.fsmState = 'FAULT_LATCHED'
    this.recordAudit('ESTOP', 'TK-101', reason)
    return {
      ok: true,
      ack_status: 0,
      ack_status_name: 'ACK_OK',
      fsm_state: this.fsmState,
      cmd_id: this.cmdId++,
    }
  }

  // Alarms
  public getAlarms(): AlarmRecord[] {
    return this.alarms.map((a) => ({ ...a }))
  }

  public ackAlarm(id: number): { ok: boolean } {
    const alarm = this.alarms.find((a) => a.id === id)
    if (alarm) {
      alarm.acked_at = new Date().toISOString()
      alarm.acked_by = 'operator'
      if (alarm.state === 'UNACK_ACTIVE') alarm.state = 'ACK_ACTIVE'
      else if (alarm.state === 'UNACK_CLEARED') alarm.state = 'CLEARED'
    }
    return { ok: true }
  }

  public shelveAlarm(id: number, durationMinutes: number, reason: string): { ok: boolean } {
    const alarm = this.alarms.find((a) => a.id === id)
    if (alarm) {
      alarm.state = 'SHELVED'
      alarm.shelved_until = new Date(Date.now() + durationMinutes * 60_000).toISOString()
      alarm.shelve_reason = reason
      alarm.shelved_by = 'operator'
    }
    return { ok: true }
  }

  public unshelveAlarm(id: number): { ok: boolean } {
    const alarm = this.alarms.find((a) => a.id === id)
    if (alarm) {
      alarm.shelved_until = null
      alarm.state = this.activeFaults.has(alarm.code) ? 'UNACK_ACTIVE' : 'CLEARED'
    }
    return { ok: true }
  }

  // Historian
  public getHistorianTrends(windowSeconds: number, maxPoints = 600): TrendPoint[] {
    const cutoff = Date.now() - windowSeconds * 1000
    const filtered = this.trendHistory.filter((p) => p.ts_ms >= cutoff)
    if (filtered.length <= maxPoints) return filtered
    const result: TrendPoint[] = []
    const step = (filtered.length - 1) / (maxPoints - 1)
    for (let i = 0; i < maxPoints; i++) {
      result.push(filtered[Math.round(i * step)])
    }
    return result
  }

  public buildHistorianCsv(windowSeconds: number): string {
    const rows = this.getHistorianTrends(windowSeconds, 3600)
    const header = 'timestamp_utc,level_pct,setpoint_pct,inflow_lps,outflow_lps,pressure_kpa,pump_cmd,valve_cmd,fsm_state'
    const lines = rows.map(
      (r) =>
        `${r.timestamp_utc},${r.level_pct},${r.setpoint_pct},${r.inflow_lps},${r.outflow_lps},${r.pressure_kpa},${r.pump_cmd ? 1 : 0},${r.valve_cmd ? 1 : 0},${r.fsm_state ?? ''}`,
    )
    return [header, ...lines].join('\n')
  }

  public getHistorianStatus(): HistorianStatus {
    return {
      db_connected: true,
      buffered_rows: 0,
      total_ingested: this.totalIngested,
      total_flushed: this.totalIngested,
      dropped_rows: 0,
    }
  }

  public getAuditLog(limit = 100): AuditLogEntry[] {
    return this.auditLog.slice(0, limit)
  }

  // Diagnostics
  public getDiagnostics(): DiagnosticsEndpointResponse {
    const t = this.buildTelemetry()
    return {
      diagnostics: t.diagnostics,
      footprint: {
        flash_used_bytes: 34812,
        flash_total_bytes: 131072,
        flash_pct: 26.6,
        sram_used_bytes: 23984,
        sram_total_bytes: 131072,
        sram_pct: 18.3,
        text_bytes: 31240,
        rodata_bytes: 3260,
        data_bytes: 312,
        bss_bytes: 23672,
        elf_path: 'firmware/build/tank_controller.elf (Web Preview)',
      },
      task_stacks: {
        SafetyWDG: { allocated_words: 256, hwm_words: 192 },
        Control: { allocated_words: 256, hwm_words: 168 },
        Filter: { allocated_words: 256, hwm_words: 184 },
        Comms: { allocated_words: 256, hwm_words: 148 },
      },
      historian: this.getHistorianStatus(),
      mcu_uptime_ms: this.mcuUptimeMs,
      plant_time_ms: this.plantTimeMs,
      fsm_state: this.fsmState,
    }
  }

  // SIL Fault Injector
  public getSilFaults(): InjectedFaultsData {
    return { ...this.injectedFaults }
  }

  public setFaultDrySupply(enabled: boolean): { ok: boolean } {
    this.injectedFaults.dry_supply = enabled
    return { ok: true }
  }

  public setFaultPipeBurst(rate_lps: number): { ok: boolean } {
    this.injectedFaults.pipe_burst_lps = Math.max(0, rate_lps)
    return { ok: true }
  }

  public setFaultSensorFreeze(enabled: boolean): { ok: boolean } {
    if (enabled && !this.injectedFaults.sensor_freeze) {
      this.frozenLevelSnapshot = this.levelPct
    }
    this.injectedFaults.sensor_freeze = enabled
    return { ok: true }
  }

  public setFaultSensorSpike(payload: {
    enabled: boolean
    magnitude_pct?: number
    duration_ms?: number
    persistent?: boolean
  }): { ok: boolean } {
    this.injectedFaults.sensor_spike = payload.enabled
    this.spikeMagnitudePct = payload.enabled ? (payload.magnitude_pct ?? 65) : 0
    this.spikeTimerMs = payload.duration_ms ?? 500
    this.spikePersistent = Boolean(payload.persistent)
    return { ok: true }
  }

  public setFaultUartCorruption(drop_rate: number, bit_flip_rate: number): { ok: boolean } {
    this.injectedFaults.uart_drop_rate = Math.max(0, Math.min(1, drop_rate))
    this.injectedFaults.uart_bit_flip_rate = Math.max(0, Math.min(1, bit_flip_rate))
    return { ok: true }
  }

  public clearAllSilFaults(): { ok: boolean } {
    this.injectedFaults = {
      dry_supply: false,
      pipe_burst_lps: 0,
      sensor_freeze: false,
      sensor_spike: false,
      uart_drop_rate: 0,
      uart_bit_flip_rate: 0,
    }
    this.spikeMagnitudePct = 0
    this.spikePersistent = false
    return { ok: true }
  }

  public resetPlant(initialLevelPct = 45.0): { ok: boolean } {
    this.clearAllSilFaults()
    this.estopAsserted = false
    this.activeFaults.clear()
    this.latchedFaults.clear()
    this.levelPct = Math.max(0, Math.min(100, initialLevelPct))
    this.rawLevelPct = this.levelPct
    this.filteredLevelPct = this.levelPct
    this.prevFilteredLevelPct = this.levelPct
    this.pumpFlowLps = 0
    this.outflowLps = 0
    this.setPump(false)
    this.setValve(false)
    this.controlMode = 'AUTO'
    this.fsmState = 'AUTO_IDLE'
    return { ok: true }
  }

  // Simulated Dual-Slot OTA
  public getOtaStatus(): OtaStatusResponse {
    const safeToApply = !this.pumpCmd && !this.valveCmd
    if (this.otaState.in_progress) {
      this.otaState.elapsed_s = Number(((Date.now() - this.otaStartedAtMs) / 1000).toFixed(1))
    }
    return {
      ...this.otaState,
      plant_reachable: true,
      safe_to_apply: safeToApply,
      safety_reason: safeToApply
        ? 'Safe to apply: P-101 OFF & XV-101 CLOSED'
        : 'Blocked by safety gate: P-101 must be OFF and XV-101 CLOSED',
      flash_layout: FLASH_LAYOUT,
      releases: PREVIEW_RELEASES,
    }
  }

  private startSimulatedOta(release: OtaReleaseInfo, applyNow: boolean): void {
    if (this.otaTimer !== null) {
      window.clearInterval(this.otaTimer)
      this.otaTimer = null
    }
    const totalChunks = 68
    let step = 0
    this.otaStartedAtMs = Date.now()
    this.otaState = {
      ...this.otaState,
      in_progress: true,
      phase: 'ERASING',
      bytes_sent: 0,
      total_bytes: release.size_bytes,
      percent: 0,
      chunks_sent: 0,
      total_chunks: totalChunks,
      retries: 0,
      target_version: release.version,
      ota_state: 'RECEIVING',
      ota_state_code: 1,
      error: null,
      elapsed_s: 0,
      reboot_transition_s: null,
    }

    this.otaTimer = window.setInterval(() => {
      step += 1
      this.otaState.elapsed_s = Number(((Date.now() - this.otaStartedAtMs) / 1000).toFixed(1))

      if (step <= 3) {
        this.otaState.phase = 'ERASING'
        this.otaState.percent = Math.round(step * 2)
      } else if (step <= 23) {
        this.otaState.phase = 'TRANSFERRING'
        const frac = (step - 3) / 20
        this.otaState.chunks_sent = Math.min(totalChunks, Math.round(frac * totalChunks))
        this.otaState.bytes_sent = Math.min(release.size_bytes, Math.round(frac * release.size_bytes))
        this.otaState.percent = Math.min(92, Math.round(6 + frac * 86))
      } else if (step <= 26) {
        this.otaState.phase = 'VERIFYING'
        this.otaState.chunks_sent = totalChunks
        this.otaState.bytes_sent = release.size_bytes
        this.otaState.percent = 95
      } else if (applyNow && step <= 31) {
        this.otaState.phase = 'REBOOTING'
        this.otaState.ota_state = 'PENDING_CONFIRM'
        this.otaState.ota_state_code = 4
        this.otaState.percent = 98
        this.otaState.mcu_online = step >= 30
        if (release.is_test_rollback) {
          this.otaState.boot_attempts = Math.min(3, step - 26)
        }
      } else {
        if (this.otaTimer !== null) {
          window.clearInterval(this.otaTimer)
          this.otaTimer = null
        }
        this.otaState.in_progress = false
        this.otaState.mcu_online = true
        this.otaState.percent = 100
        if (!applyNow) {
          this.otaState.phase = 'COMPLETE'
          this.otaState.ota_state = 'READY'
          this.otaState.ota_state_code = 2
        } else if (release.is_test_rollback) {
          this.otaState.phase = 'COMPLETE'
          this.otaState.ota_state = 'ROLLED_BACK'
          this.otaState.ota_state_code = 6
          this.otaState.boot_attempts = 3
          this.otaState.rollback_count += 1
          this.otaState.error = 'Boot self-test failed 3/3 attempts — automatic rollback restored Backup Slot'
          this.otaState.reboot_transition_s = 1.4
        } else {
          this.otaState.phase = 'COMPLETE'
          this.otaState.ota_state = 'CONFIRMED'
          this.otaState.ota_state_code = 5
          this.otaState.active_version = release.version
          this.otaState.active_crc32 = release.crc32
          this.otaState.active_crc32_hex = release.crc32_hex
          this.otaState.active_sha256_prefix = release.sha256_prefix
          this.otaState.boot_attempts = 0
          this.otaState.reboot_transition_s = 0.9
          this.mcuUptimeMs = 0
        }
      }
    }, 150)
  }

  public flashOtaRelease(payload: {
    release_name: string
    confirmed: true
    apply_now: boolean
  }): OtaFlashReleaseResponse {
    const release =
      PREVIEW_RELEASES.find((r) => r.name === payload.release_name) ?? PREVIEW_RELEASES[0]
    if (payload.apply_now && (this.pumpCmd || this.valveCmd)) {
      throw new Error('Safety gate blocked OTA apply: stop P-101 and close XV-101 first')
    }
    this.startSimulatedOta(release, payload.apply_now)
    const auditId = this.recordAudit('OTA_FLASH', 'STM32F407VG', `Flash ${release.version}`)
    return {
      ok: true,
      release_name: release.name,
      version: release.version,
      size_bytes: release.size_bytes,
      crc32_hex: release.crc32_hex,
      sha256_prefix: release.sha256_prefix,
      apply_now: payload.apply_now,
      status: { ...this.otaState },
      audit_id: auditId,
    }
  }

  public uploadOtaFirmware(payload: {
    file: File
    version: string
    apply_now: boolean
    confirmed: true
  }): OtaUploadResponse {
    if (payload.apply_now && (this.pumpCmd || this.valveCmd)) {
      throw new Error('Safety gate blocked OTA apply: stop P-101 and close XV-101 first')
    }
    const synthetic: OtaReleaseInfo = {
      name: payload.file.name,
      filename: payload.file.name,
      version: payload.version.trim() || '1.2.0-custom',
      size_bytes: payload.file.size || 35000,
      size_kb: Number(((payload.file.size || 35000) / 1024).toFixed(1)),
      crc32: 0x51a2b3c4,
      crc32_hex: '0x51A2B3C4',
      sha256: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90',
      sha256_prefix: 'a1b2c3d4e5f6',
      valid_vector_table: true,
      is_test_rollback: false,
    }
    this.startSimulatedOta(synthetic, payload.apply_now)
    const auditId = this.recordAudit('OTA_UPLOAD', 'STM32F407VG', `Upload ${synthetic.version}`)
    return {
      ok: true,
      filename: synthetic.filename,
      version: synthetic.version,
      size_bytes: synthetic.size_bytes,
      crc32_hex: synthetic.crc32_hex,
      sha256_prefix: synthetic.sha256_prefix,
      apply_now: payload.apply_now,
      status: { ...this.otaState },
      audit_id: auditId,
    }
  }

  public abortOta(): OtaAbortResponse {
    if (this.otaTimer !== null) {
      window.clearInterval(this.otaTimer)
      this.otaTimer = null
    }
    this.otaState.in_progress = false
    this.otaState.phase = 'ABORTED'
    this.otaState.ota_state = 'IDLE'
    this.otaState.ota_state_code = 0
    this.otaState.mcu_online = true
    const auditId = this.recordAudit('OTA_ABORT', 'STM32F407VG', 'Operator aborted OTA transfer')
    return {
      ok: true,
      status: { ...this.otaState },
      audit_id: auditId,
    }
  }
}

export const standaloneEngine = new StandaloneSilEngine()
