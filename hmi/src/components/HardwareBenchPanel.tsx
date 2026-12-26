import type {
  AuthSession,
  ControlMode,
  EquipmentTag,
  TelemetryData,
} from '../types/scada'
import { DEFAULT_THRESHOLDS } from '../types/scada'
import { SevenSegmentDisplay } from './SevenSegmentDisplay'

interface HardwareBenchPanelProps {
  telemetry: TelemetryData | null
  session: AuthSession | null
  busyAction: string | null
  onChangeMode: (mode: ControlMode) => void
  onSelectEquipment: (tag: EquipmentTag) => void
  onRequestPumpAction: (action: 'START' | 'STOP', interlockSummary: string) => void
  onRequestValveAction: (action: 'OPEN' | 'CLOSE', interlockSummary: string) => void
  onOpenFaultDrawer: () => void
}

export function HardwareBenchPanel({
  telemetry,
  session,
  busyAction,
  onChangeMode,
  onSelectEquipment,
  onRequestPumpAction,
  onRequestValveAction,
}: HardwareBenchPanelProps) {
  const thresholds = telemetry?.thresholds ?? DEFAULT_THRESHOLDS
  const levelPct = telemetry?.level_pct ?? 0
  const pressureKpa = telemetry?.pressure_kpa ?? 0
  const inflowLps = telemetry?.inflow_lps ?? 0
  const outflowLps = telemetry?.outflow_lps ?? 0
  const pumpCmd = telemetry?.pump_cmd ?? false
  const valveCmd = telemetry?.valve_cmd ?? false
  const controlMode: ControlMode = telemetry?.control_mode ?? 'AUTO'
  const fsmState = telemetry?.fsm_state ?? 'INIT'
  const faultMask = telemetry?.latched_fault_mask ?? 0
  const iwdgOk = telemetry?.diagnostics?.iwdg_ok ?? false
  const antiChatter = telemetry?.anti_chatter_rem_s ?? 0

  const canOperate = session !== null && session.role !== 'VIEWER'
  const isFaultLatched = fsmState === 'FAULT_LATCHED' || faultMask !== 0
  const hasDryRun = (faultMask & 0x0001) !== 0
  const hasPipeLeak = (faultMask & 0x0004) !== 0

  const levelColor: 'red' | 'amber' | 'green' =
    levelPct >= thresholds.hh || levelPct <= thresholds.ll || (faultMask & 0x0102) !== 0
      ? 'red'
      : levelPct >= thresholds.h || levelPct <= thresholds.l
        ? 'amber'
        : 'green'

  const leds = [
    { label: 'PD12', on: pumpCmd, color: '#00ff55' },
    { label: 'PD13', on: valveCmd, color: '#ffcc00' },
    { label: 'PD14', on: isFaultLatched, color: '#ff2222' },
    { label: 'PD15', on: iwdgOk, color: '#00ff55' },
  ]

  const handleToggleModeSwitch = () => {
    if (!canOperate || isFaultLatched || busyAction === 'mode') return
    onChangeMode(controlMode === 'AUTO' ? 'MANUAL' : 'AUTO')
  }

  const handleTogglePumpSwitch = () => {
    if (canOperate && controlMode === 'MANUAL' && !isFaultLatched && antiChatter === 0) {
      onRequestPumpAction(
        pumpCmd ? 'STOP' : 'START',
        'PCB Hardware Toggle Switch P-101 (Manual Override)',
      )
    } else {
      onSelectEquipment('P-101')
    }
  }

  const handleToggleValveSwitch = () => {
    if (canOperate && controlMode === 'MANUAL' && !isFaultLatched) {
      onRequestValveAction(
        valveCmd ? 'CLOSE' : 'OPEN',
        'PCB Hardware Toggle Switch XV-101 (Manual Override)',
      )
    } else {
      onSelectEquipment('XV-101')
    }
  }

  const switches = [
    {
      id: 'pcb-switch-mode',
      label: 'AUTO/MAN',
      sub: controlMode === 'MANUAL' ? 'MAN' : 'AUTO',
      isUp: controlMode === 'MANUAL',
      title: 'Toggle Control Mode (AUTO / MANUAL)',
      onClick: handleToggleModeSwitch,
    },
    {
      id: 'pcb-switch-pump',
      label: 'P-101',
      sub: pumpCmd ? 'ON' : 'OFF',
      isUp: pumpCmd,
      title:
        controlMode === 'MANUAL'
          ? 'Command P-101 START/STOP (confirmation required)'
          : 'Open P-101 Faceplate (switch to MANUAL to toggle directly)',
      onClick: handleTogglePumpSwitch,
    },
    {
      id: 'pcb-switch-valve',
      label: 'XV-101',
      sub: valveCmd ? 'OPEN' : 'SHUT',
      isUp: valveCmd,
      title:
        controlMode === 'MANUAL'
          ? 'Command XV-101 OPEN/CLOSE (confirmation required)'
          : 'Open XV-101 Faceplate (switch to MANUAL to toggle directly)',
      onClick: handleToggleValveSwitch,
    },
  ]

  return (
    <section
      id="hardware-bench-panel"
      className="panel"
      aria-label="STM32F407VG Hardware I/O Bench"
    >
      <div className="panel-body" style={{ padding: '6px 8px' }}>
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            flexWrap: 'wrap',
          }}
        >
          {/* Control Room 7-Segment Panel Meters */}
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              flexWrap: 'wrap',
              flexShrink: 0,
            }}
          >
            {[
              {
                id: 'seven-seg-level',
                tag: 'LT-101 %',
                value: telemetry ? levelPct.toFixed(1) : '----',
                color: levelColor,
                aria: 'LT-101 tank level percentage',
              },
              {
                id: 'seven-seg-pressure',
                tag: 'PT-101 kPa',
                value: telemetry ? pressureKpa.toFixed(2) : '----',
                color: (levelColor === 'red' ? 'red' : 'cyan') as 'red' | 'cyan',
                aria: 'PT-101 hydrostatic pressure kPa',
              },
              {
                id: 'seven-seg-inflow',
                tag: 'FT-101 L/s',
                value: telemetry ? inflowLps.toFixed(2) : '----',
                color: (hasDryRun ? 'red' : inflowLps > 0.1 ? 'green' : 'amber') as
                  | 'red'
                  | 'green'
                  | 'amber',
                aria: 'FT-101 inlet flow L/s',
              },
              {
                id: 'seven-seg-outflow',
                tag: 'FT-102 L/s',
                value: telemetry ? outflowLps.toFixed(2) : '----',
                color: (hasPipeLeak ? 'red' : outflowLps > 0.1 ? 'amber' : 'green') as
                  | 'red'
                  | 'amber'
                  | 'green',
                aria: 'FT-102 outlet flow L/s',
              },
            ].map((m) => (
              <div
                key={m.id}
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  gap: 2,
                }}
              >
                <span
                  className="mono"
                  style={{
                    fontSize: 9.5,
                    fontWeight: 700,
                    color: '#222222',
                    letterSpacing: '0.03em',
                  }}
                >
                  {m.tag}
                </span>
                <div
                  style={{
                    backgroundColor: '#000000',
                    padding: '2px 5px',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <SevenSegmentDisplay
                    id={m.id}
                    value={m.value}
                    digits={4}
                    color={m.color}
                    ariaLabel={m.aria}
                  />
                </div>
              </div>
            ))}
          </div>

          {/* STM32F4 GPIOD PCB Strip */}
          <div
            className="pcb-panel"
            style={{
              flex: '1 1 460px',
              padding: 3,
              minWidth: 320,
              justifyContent: 'center',
            }}
          >
            <div className="pcb-inner" style={{ padding: '2px 5px' }}>
              <svg
                className="pcb-svg"
                viewBox="0 0 640 68"
                style={{ height: 68, width: '100%' }}
                role="img"
                aria-label="STM32F407VG GPIOD LEDs and Hardware Toggle Switches"
              >
                <defs>
                  <linearGradient id="pcbSwitchMetal" x1="0" y1="0" x2="1" y2="0">
                    <stop offset="0%" stopColor="#f8f8f8" />
                    <stop offset="45%" stopColor="#cccccc" />
                    <stop offset="100%" stopColor="#505050" />
                  </linearGradient>
                  <filter id="pcbSwitchShadow" x="-20%" y="-20%" width="150%" height="150%">
                    <feDropShadow
                      dx="1.5"
                      dy="2.5"
                      stdDeviation="1"
                      floodColor="#000000"
                      floodOpacity="0.65"
                    />
                  </filter>
                </defs>

                {leds.map((led, i) => {
                  const cx = 56 + i * 66
                  const cy = 24
                  return (
                    <g key={led.label}>
                      <circle cx={cx} cy={cy} r={10} fill="#18381d" stroke="#8ad88a" strokeWidth={0.8} />
                      <circle
                        cx={cx}
                        cy={cy}
                        r={7}
                        fill={led.on ? led.color : '#262926'}
                        stroke="#000000"
                        strokeWidth={1.1}
                      />
                      <circle
                        cx={cx - 2}
                        cy={cy - 2}
                        r={1.8}
                        fill={led.on ? '#ffffff' : '#555555'}
                        opacity={led.on ? 0.85 : 0.4}
                      />
                      <text
                        x={cx}
                        y={48}
                        textAnchor="middle"
                        fill="#e4ffe4"
                        fontSize={9.5}
                        fontWeight={700}
                        fontFamily="Courier New, monospace"
                      >
                        {led.label}
                      </text>
                    </g>
                  )
                })}

                <line x1={306} y1={7} x2={306} y2={61} stroke="#2a8840" strokeWidth={1} />

                {switches.map((sw, idx) => {
                  const x = 368 + idx * 106
                  const baseY = 30
                  return (
                    <g
                      key={sw.id}
                      id={sw.id}
                      className="pcb-switch-hit"
                      role="button"
                      tabIndex={0}
                      aria-label={sw.title}
                      onClick={sw.onClick}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          sw.onClick()
                        }
                      }}
                    >
                      <title>{sw.title}</title>
                      <rect
                        className="pcb-switch-outline"
                        x={x - 43}
                        y={5}
                        width={86}
                        height={58}
                        fill="#083a16"
                        stroke="#3b9450"
                        strokeWidth={1}
                      />
                      <text
                        x={x}
                        y={15.5}
                        textAnchor="middle"
                        fill="#e4ffe4"
                        fontSize={8.5}
                        fontWeight={700}
                        fontFamily="Courier New, monospace"
                      >
                        {sw.label}
                      </text>
                      <rect
                        x={x - 9}
                        y={baseY - 6}
                        width={18}
                        height={12}
                        fill="#1e221e"
                        stroke="#000000"
                        strokeWidth={1}
                      />
                      <circle cx={x} cy={baseY} r={5.2} fill="#999999" stroke="#000000" strokeWidth={0.9} />
                      <g filter="url(#pcbSwitchShadow)">
                        {sw.isUp ? (
                          <>
                            <polygon
                              points={`${x - 2.6},${baseY} ${x + 2.6},${baseY} ${x + 4.4},${baseY - 12} ${x - 4.4},${baseY - 12}`}
                              fill="url(#pcbSwitchMetal)"
                              stroke="#222222"
                              strokeWidth={0.7}
                            />
                            <ellipse
                              cx={x}
                              cy={baseY - 12}
                              rx={4.6}
                              ry={2.2}
                              fill="#eeeeee"
                              stroke="#333333"
                              strokeWidth={0.7}
                            />
                          </>
                        ) : (
                          <>
                            <polygon
                              points={`${x - 2.6},${baseY} ${x + 2.6},${baseY} ${x + 4.4},${baseY + 12} ${x - 4.4},${baseY + 12}`}
                              fill="url(#pcbSwitchMetal)"
                              stroke="#222222"
                              strokeWidth={0.7}
                            />
                            <ellipse
                              cx={x}
                              cy={baseY + 12}
                              rx={4.6}
                              ry={2.2}
                              fill="#d0d0d0"
                              stroke="#333333"
                              strokeWidth={0.7}
                            />
                          </>
                        )}
                      </g>
                      <text
                        x={x}
                        y={58}
                        textAnchor="middle"
                        fill={sw.isUp ? '#ffff66' : '#a4daa4'}
                        fontSize={8.5}
                        fontWeight={700}
                        fontFamily="Courier New, monospace"
                      >
                        {sw.sub}
                      </text>
                    </g>
                  )
                })}
              </svg>
            </div>
          </div>
        </div>
      </div>
    </section>
  )
}
