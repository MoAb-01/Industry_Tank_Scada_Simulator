import type {
  AuthSession,
  FsmState,
  HistorianStatus,
  InjectedFaultsData,
  OtaStatusResponse,
  StreamStatus,
  TelemetryData,
} from '../types/scada'

interface TopHeaderProps {
  telemetry: TelemetryData | null
  historian: HistorianStatus | null
  otaStatus: OtaStatusResponse | null
  streamStatus: StreamStatus
  frameRateHz: number
  session: AuthSession | null
  authBusy: boolean
  onQuickRoleSwitch: (username: 'operator' | 'engineer' | 'viewer') => void
  onOpenLoginModal: () => void
  onOpenFaultDrawer: () => void
  onNavigateDiagnostics: () => void
  onRequestEstop: () => void
}

function getFsmPillClass(fsm: FsmState | undefined): string {
  if (!fsm || fsm === 'INIT') return 'fsm-pill fsm-pill--init'
  if (fsm === 'FAULT_LATCHED') return 'fsm-pill fsm-pill--fault'
  if (fsm === 'MANUAL_OVERRIDE') return 'fsm-pill fsm-pill--manual'
  return 'fsm-pill'
}

function countInjectedFaults(faults: InjectedFaultsData | undefined): number {
  if (!faults) return 0
  let n = 0
  if (faults.dry_supply) n += 1
  if (faults.pipe_burst_lps > 0.01) n += 1
  if (faults.sensor_freeze) n += 1
  if (faults.sensor_spike) n += 1
  if (faults.uart_drop_rate > 0.001 || faults.uart_bit_flip_rate > 0.001) n += 1
  return n
}

export function TopHeader({
  telemetry,
  session,
  onOpenFaultDrawer,
  onRequestEstop,
}: TopHeaderProps) {
  const fsmState = telemetry?.fsm_state
  const silConnected = telemetry?.diagnostics?.renode_connected ?? false
  const activeInjections = countInjectedFaults(telemetry?.injected_faults)
  const canOperate = session !== null && session.role !== 'VIEWER'
  const isFaultLatched = fsmState === 'FAULT_LATCHED'

  return (
    <header className="station-window-chrome" aria-label="SCADA Station Bar">
      <div className="station-header">
        <div className="station-telemetry-strip">
          <h1 className={`station-title-badge ${isFaultLatched ? 'station-title-badge--fault' : ''}`}>
            Mohamed Abdou CENG❤️EEE❤️Embedded
          </h1>

          <div
            id="header-fsm-state"
            className={getFsmPillClass(fsmState)}
            title="STM32F4 Firmware FSM State"
          >
            {fsmState === 'AUTO_IDLE' ? 'Bana iş / referans ver' : (fsmState ?? 'OFFLINE')}
          </div>

          <div
            id="header-sil-link"
            className={`status-chip ${
              !telemetry
                ? 'status-chip--warn'
                : silConnected
                  ? ''
                  : 'status-chip--crit'
            }`}
            title="Renode STM32F4 USART2 Link"
          >
            <span
              className={`status-dot ${
                !telemetry
                  ? 'status-dot--warn'
                  : silConnected
                    ? 'status-dot--ok'
                    : 'status-dot--crit'
              }`}
            />
            <span className="mono">
              {!telemetry ? 'SIL --' : silConnected ? 'rights reserved.' : 'SIL DOWN'}
            </span>
          </div>

          <svg
            width="24"
            height="16"
            viewBox="0 0 24 16"
            role="img"
            aria-label="Palestine flag"
            style={{ display: 'block', background: 'transparent' }}
          >
            <rect x="0" y="0" width="24" height="5.33" fill="#000000" />
            <rect x="0" y="5.33" width="24" height="5.34" fill="#ffffff" />
            <rect x="0" y="10.67" width="24" height="5.33" fill="#007a3d" />
            <polygon points="0,0 10,8 0,16" fill="#ce1126" />
          </svg>
        </div>

        <div className="station-actions">
          <button
            id="btn-toggle-fault-drawer"
            type="button"
            className={`btn btn-sm btn-fault-drawer ${activeInjections > 0 ? 'btn-fault-drawer--active' : ''}`}
            onClick={onOpenFaultDrawer}
            title="SIL Fault Injector"
          >
            <span>FAULTS</span>
            {activeInjections > 0 && (
              <span className="fault-count-badge" id="header-fault-count">
                {activeInjections}
              </span>
            )}
          </button>

          <button
            id="btn-header-estop"
            type="button"
            className="btn-estop"
            disabled={!canOperate}
            onClick={onRequestEstop}
            title={canOperate ? 'Assert Emergency Stop' : 'Login as OPR or ENG for E-STOP'}
          >
            E-STOP
          </button>
        </div>
      </div>
    </header>
  )
}
