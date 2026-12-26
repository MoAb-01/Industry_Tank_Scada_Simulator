import type {
  AuthSession,
  ControlMode,
  EquipmentTag,
  TelemetryData,
} from '../types/scada'
import { DEFAULT_THRESHOLDS, formatRuntimeHms } from '../types/scada'

interface EquipmentFaceplateProps {
  equipment: EquipmentTag
  telemetry: TelemetryData | null
  session: AuthSession | null
  busyAction: string | null
  onClose: () => void
  onChangeMode: (mode: ControlMode) => void
  onRequestPumpAction: (action: 'START' | 'STOP', interlockSummary: string) => void
  onRequestValveAction: (action: 'OPEN' | 'CLOSE', interlockSummary: string) => void
}

export function EquipmentFaceplate({
  equipment,
  telemetry,
  session,
  busyAction,
  onClose,
  onChangeMode,
  onRequestPumpAction,
  onRequestValveAction,
}: EquipmentFaceplateProps) {
  const isPump = equipment === 'P-101'
  const controlMode: ControlMode = telemetry?.control_mode ?? 'AUTO'
  const fsmState = telemetry?.fsm_state ?? 'INIT'
  const thresholds = telemetry?.thresholds ?? DEFAULT_THRESHOLDS
  const isFaultLatched = fsmState === 'FAULT_LATCHED'
  const canOperate = session !== null && session.role !== 'VIEWER'
  const antiChatterRem = telemetry?.anti_chatter_rem_s ?? 0

  const allFaults = new Set<string>([
    ...(telemetry?.active_faults ?? []),
    ...(telemetry?.latched_faults ?? []),
  ])

  const isRunning = isPump
    ? Boolean(telemetry?.pump_cmd)
    : Boolean(telemetry?.valve_cmd)

  const runtimeSec = isPump
    ? (telemetry?.pump_runtime_s ?? 0)
    : (telemetry?.valve_runtime_s ?? 0)
  const cycleCount = isPump
    ? (telemetry?.pump_cycles ?? 0)
    : (telemetry?.valve_cycles ?? 0)
  const actualFlowLps = isPump
    ? (telemetry?.pump_actual_flow_lps ?? telemetry?.inflow_lps ?? 0)
    : (telemetry?.outflow_lps ?? 0)

  const levelPct = telemetry?.level_pct ?? 0
  const hasSensorFault =
    allFaults.has('ERR_SENSOR_OUT_OF_RANGE') ||
    allFaults.has('ERR_SENSOR_SLEW_RATE') ||
    allFaults.has('ERR_SENSOR_FROZEN')

  const interlocks = isPump
    ? [
        {
          label: 'HH',
          ok: levelPct < thresholds.hh && !allFaults.has('ERR_HIGH_HIGH_OVERFLOW'),
          wait: false,
          status: levelPct >= thresholds.hh || allFaults.has('ERR_HIGH_HIGH_OVERFLOW') ? 'TRIP' : 'OK',
        },
        {
          label: 'Chatter',
          ok: antiChatterRem === 0,
          wait: antiChatterRem > 0,
          status: antiChatterRem > 0 ? `${antiChatterRem}s` : 'OK',
        },
        {
          label: 'Dry-Run',
          ok: !allFaults.has('ERR_PUMP_DRY_RUN'),
          wait: false,
          status: allFaults.has('ERR_PUMP_DRY_RUN') ? 'TRIP' : 'OK',
        },
        {
          label: 'Sensor',
          ok: !hasSensorFault,
          wait: false,
          status: hasSensorFault ? 'FAULT' : 'OK',
        },
        {
          label: 'Fault',
          ok: !isFaultLatched,
          wait: false,
          status: isFaultLatched ? 'LATCH' : 'OK',
        },
      ]
    : [
        {
          label: 'LL',
          ok: levelPct > thresholds.ll && !allFaults.has('ERR_LOW_LOW_LEVEL'),
          wait: false,
          status: levelPct <= thresholds.ll || allFaults.has('ERR_LOW_LOW_LEVEL') ? 'TRIP' : 'OK',
        },
        {
          label: 'Leak',
          ok: !allFaults.has('ERR_PIPE_LEAK'),
          wait: false,
          status: allFaults.has('ERR_PIPE_LEAK') ? 'TRIP' : 'OK',
        },
        {
          label: 'E-Stop',
          ok: !allFaults.has('ERR_ESTOP'),
          wait: false,
          status: allFaults.has('ERR_ESTOP') ? 'TRIP' : 'OK',
        },
        {
          label: 'Fault',
          ok: !isFaultLatched,
          wait: false,
          status: isFaultLatched ? 'LATCH' : 'OK',
        },
      ]

  const allPermitted = interlocks.every((i) => i.ok)
  const interlockSummary = allPermitted
    ? 'ALL INTERLOCKS PERMITTED'
    : interlocks
        .filter((i) => !i.ok)
        .map((i) => `${i.label}: ${i.status}`)
        .join('; ')

  const manualAllowed = canOperate && controlMode === 'MANUAL' && !isFaultLatched
  const pumpCmdLocked = isPump && antiChatterRem > 0

  return (
    <aside
      id={`equipment-faceplate-${equipment.toLowerCase()}`}
      className="faceplate"
      aria-label={`${equipment} Equipment Faceplate`}
    >
      <div className="faceplate-header">
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 8 }}>
          <span className="faceplate-tag">{equipment}</span>
          <span className="faceplate-desc">{isPump ? 'FEED PUMP' : 'DRAIN VALVE'}</span>
        </div>
        <button
          id="btn-faceplate-close"
          type="button"
          className="btn btn-sm"
          onClick={onClose}
          aria-label="Close equipment faceplate"
        >
          ×
        </button>
      </div>

      {/* Live State */}
      <div className="faceplate-section">
        <div
          className={`faceplate-status-banner ${
            isFaultLatched
              ? 'faceplate-status-banner--fault'
              : isRunning
                ? 'faceplate-status-banner--running'
                : ''
          }`}
        >
          <span className="mono" style={{ fontSize: 14, fontWeight: 700 }}>
            {isPump ? (isRunning ? 'RUNNING' : 'STOPPED') : isRunning ? 'OPEN' : 'CLOSED'}
          </span>
          <span className="mono" style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-muted)' }}>
            {isPump ? `PD12=${isRunning ? '1' : '0'}` : `PD13=${isRunning ? '1' : '0'}`} •{' '}
            {actualFlowLps.toFixed(2)} L/s
          </span>
        </div>
      </div>

      {/* Mode + Commands */}
      <div className="faceplate-section">
        <div className="mode-toggle-group" role="group" aria-label="Equipment Mode Toggle">
          <button
            id="btn-faceplate-mode-auto"
            type="button"
            className={`mode-toggle-btn ${
              controlMode === 'AUTO' ? 'mode-toggle-btn--active-auto' : ''
            }`}
            disabled={!canOperate || isFaultLatched || busyAction === 'mode'}
            onClick={() => onChangeMode('AUTO')}
          >
            AUTO
          </button>
          <button
            id="btn-faceplate-mode-manual"
            type="button"
            className={`mode-toggle-btn ${
              controlMode === 'MANUAL' ? 'mode-toggle-btn--active-manual' : ''
            }`}
            disabled={!canOperate || isFaultLatched || busyAction === 'mode'}
            onClick={() => onChangeMode('MANUAL')}
          >
            MANUAL
          </button>
        </div>

        {isPump ? (
          <div className="faceplate-cmd-grid">
            <button
              id="btn-faceplate-pump-start"
              type="button"
              className="btn btn-primary faceplate-cmd-btn"
              disabled={!manualAllowed || pumpCmdLocked || isRunning}
              onClick={() => onRequestPumpAction('START', interlockSummary)}
            >
              START
            </button>
            <button
              id="btn-faceplate-pump-stop"
              type="button"
              className="btn faceplate-cmd-btn"
              disabled={!manualAllowed || pumpCmdLocked || !isRunning}
              onClick={() => onRequestPumpAction('STOP', interlockSummary)}
            >
              STOP
            </button>
          </div>
        ) : (
          <div className="faceplate-cmd-grid">
            <button
              id="btn-faceplate-valve-open"
              type="button"
              className="btn btn-primary faceplate-cmd-btn"
              disabled={!manualAllowed || isRunning}
              onClick={() => onRequestValveAction('OPEN', interlockSummary)}
            >
              OPEN
            </button>
            <button
              id="btn-faceplate-valve-close"
              type="button"
              className="btn faceplate-cmd-btn"
              disabled={!manualAllowed || !isRunning}
              onClick={() => onRequestValveAction('CLOSE', interlockSummary)}
            >
              CLOSE
            </button>
          </div>
        )}
      </div>

      {/* Compact 2-Cell Runtime / Cycles Row */}
      <div className="faceplate-section">
        <div className="faceplate-kv-grid">
          <div className="kv-tile">
            <span className="kv-label">Runtime</span>
            <span className="kv-value">{formatRuntimeHms(runtimeSec)}</span>
          </div>
          <div className="kv-tile">
            <span className="kv-label">Cycles</span>
            <span className="kv-value">{cycleCount}</span>
          </div>
        </div>
      </div>

      {/* Terse Interlock Checklist */}
      <div className="faceplate-section">
        <div className="checklist">
          {interlocks.map((item) => (
            <div
              key={item.label}
              className={`checklist-row ${
                item.wait
                  ? 'checklist-row--wait'
                  : !item.ok
                    ? 'checklist-row--blocked'
                    : ''
              }`}
            >
              <span>{item.label}</span>
              <span className="mono" style={{ fontWeight: 700, fontSize: 10.5 }}>
                {item.status}
              </span>
            </div>
          ))}
        </div>
      </div>
    </aside>
  )
}
