import { useMemo, useState } from 'react'
import type {
  AuthSession,
  ControlMode,
  EquipmentTag,
  LiveSample,
  TelemetryData,
  Thresholds,
} from '../types/scada'
import { DEFAULT_THRESHOLDS } from '../types/scada'

interface PidSchematicProps {
  telemetry: TelemetryData | null
  liveSamples: LiveSample[]
  selectedEquipment: EquipmentTag | null
  session: AuthSession | null
  busyAction: string | null
  onSelectEquipment: (tag: EquipmentTag) => void
  onChangeMode: (mode: ControlMode) => void
  onApplySetpoint: (sp: number) => void
  onApplyThresholds: (thresholds: Partial<Thresholds>) => void
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v))
}

// Calibrated Tank TK-101 internal cylindrical coordinate mapping (0%..100%)
const TANK_TOP_Y = 74
const TANK_BOTTOM_Y = 274
const TANK_SPAN_Y = TANK_BOTTOM_Y - TANK_TOP_Y // 200 px -> 2.00 px per 1%

function levelToY(pct: number): number {
  return TANK_BOTTOM_Y - (clamp(pct, 0, 100) / 100) * TANK_SPAN_Y
}

export function PidSchematic({
  telemetry,
  selectedEquipment,
  session,
  busyAction,
  onSelectEquipment,
  onChangeMode,
  onApplySetpoint,
  onApplyThresholds,
}: PidSchematicProps) {
  const thresholds = telemetry?.thresholds ?? DEFAULT_THRESHOLDS
  const levelPct = telemetry?.level_pct ?? 0
  const dlevelDt = telemetry?.dlevel_dt_lps ?? 0
  const inflowLps = telemetry?.inflow_lps ?? 0
  const outflowLps = telemetry?.outflow_lps ?? 0
  const setpointPct = telemetry?.setpoint_pct ?? 60.0
  const pumpCmd = telemetry?.pump_cmd ?? false
  const valveCmd = telemetry?.valve_cmd ?? false
  const controlMode: ControlMode = telemetry?.control_mode ?? 'AUTO'
  const fsmState = telemetry?.fsm_state ?? 'INIT'
  const antiChatterRem = telemetry?.anti_chatter_rem_s ?? 0

  const [spDraft, setSpDraft] = useState<string>(setpointPct.toFixed(1))
  const [spEditing, setSpEditing] = useState(false)
  const [showThresholdEditor, setShowThresholdEditor] = useState(false)
  const [thDraft, setThDraft] = useState<Thresholds>(thresholds)

  const displayedSp = spEditing ? spDraft : setpointPct.toFixed(1)

  const allFaults = useMemo(() => {
    const set = new Set<string>()
    for (const f of telemetry?.active_faults ?? []) set.add(f)
    for (const f of telemetry?.latched_faults ?? []) set.add(f)
    return set
  }, [telemetry?.active_faults, telemetry?.latched_faults])

  const hasDryRun = allFaults.has('ERR_PUMP_DRY_RUN')
  const hasOverflow = allFaults.has('ERR_HIGH_HIGH_OVERFLOW')
  const hasLowLow = allFaults.has('ERR_LOW_LOW_LEVEL')
  const hasPipeLeak = allFaults.has('ERR_PIPE_LEAK')
  const hasEstop = allFaults.has('ERR_ESTOP')
  const hasCommsFault = allFaults.has('ERR_COMMS_TIMEOUT')
  const hasSensorFault =
    allFaults.has('ERR_SENSOR_OUT_OF_RANGE') ||
    allFaults.has('ERR_SENSOR_SLEW_RATE') ||
    allFaults.has('ERR_SENSOR_FROZEN')
  const hasWatchdogFault =
    allFaults.has('ERR_WATCHDOG_TIMEOUT') || (telemetry !== null && !telemetry.diagnostics.iwdg_ok)

  // ISA-101 Fluid Fill Color: muted steel-slate normally; amber in H/L; red in HH/LL
  const levelTone: 'normal' | 'warn' | 'crit' =
    hasOverflow || hasLowLow || levelPct >= thresholds.hh || levelPct <= thresholds.ll
      ? 'crit'
      : levelPct >= thresholds.h || levelPct <= thresholds.l
        ? 'warn'
        : 'normal'

  const fluidFillUrl =
    levelTone === 'crit'
      ? 'url(#tkFluidCrit)'
      : levelTone === 'warn'
        ? 'url(#tkFluidWarn)'
        : 'url(#tkFluidNormal)'

  const meniscusStroke =
    levelTone === 'crit' ? '#C81E1E' : levelTone === 'warn' ? '#B45309' : '#5A7186'

  const fluidY = levelToY(levelPct)
  const spY = levelToY(setpointPct)
  const hhY = levelToY(thresholds.hh)
  const hY = levelToY(thresholds.h)
  const lY = levelToY(thresholds.l)
  const llY = levelToY(thresholds.ll)

  const inletFlowing = inflowLps > 0.15
  const outletFlowing = outflowLps > 0.15

  const canOperate = session !== null && session.role !== 'VIEWER'
  const isFaultLatched = fsmState === 'FAULT_LATCHED'
  const drySupplyInjected = telemetry?.injected_faults?.dry_supply ?? false
  const pipeBurstInjected = (telemetry?.injected_faults?.pipe_burst_lps ?? 0) > 0.01

  const handleSubmitSp = () => {
    const val = Number(displayedSp)
    if (!Number.isFinite(val)) return
    const bounded = clamp(val, thresholds.ll + 2, thresholds.hh - 2)
    setSpEditing(false)
    onApplySetpoint(Number(bounded.toFixed(1)))
  }

  const handleSubmitThresholds = () => {
    onApplyThresholds({
      ll: Number(thDraft.ll),
      l: Number(thDraft.l),
      h: Number(thDraft.h),
      hh: Number(thDraft.hh),
    })
    setShowThresholdEditor(false)
  }

  const pumpFill = hasDryRun ? '#FDECEC' : pumpCmd ? '#FFFFFF' : '#B8C0C8'
  const pumpStroke = hasDryRun ? '#C81E1E' : pumpCmd ? '#1E252C' : '#47525E'
  const valveFill = valveCmd ? '#FFFFFF' : '#B8C0C8'
  const valveStroke = valveCmd ? '#1E252C' : '#47525E'

  // Active / tripped interlock pills only (quiet OK when clean)
  const activeInterlocks: Array<{ label: string; tone: 'crit' | 'warn' }> = []
  if (hasEstop) activeInterlocks.push({ label: 'E-STOP', tone: 'crit' })
  if (hasDryRun) activeInterlocks.push({ label: 'DRY-RUN', tone: 'crit' })
  if (hasPipeLeak) activeInterlocks.push({ label: 'LEAK', tone: 'crit' })
  if (hasSensorFault) activeInterlocks.push({ label: 'SENSOR', tone: 'crit' })
  if (hasOverflow) {
    activeInterlocks.push({ label: 'HH', tone: 'crit' })
  } else if (levelPct >= thresholds.h) {
    activeInterlocks.push({ label: 'HIGH', tone: 'warn' })
  }
  if (hasLowLow) {
    activeInterlocks.push({ label: 'LL', tone: 'crit' })
  } else if (levelPct <= thresholds.l) {
    activeInterlocks.push({ label: 'LOW', tone: 'warn' })
  }
  if (hasWatchdogFault) activeInterlocks.push({ label: 'IWDG', tone: 'crit' })
  if (hasCommsFault) activeInterlocks.push({ label: 'COMMS', tone: 'warn' })
  if (antiChatterRem > 0) activeInterlocks.push({ label: `LOCK ${antiChatterRem}s`, tone: 'warn' })
  if (isFaultLatched && activeInterlocks.length === 0) {
    activeInterlocks.push({ label: 'LATCHED', tone: 'crit' })
  }

  return (
    <div className="pid-stage-wrap">
      <div className="panel">
        <div className="panel-header">
          <h2 className="panel-title">TK-101 PROCESS</h2>
          <div className="toolbar-group">
            <button
              id="btn-quick-inspect-p101"
              type="button"
              className={`btn btn-sm ${selectedEquipment === 'P-101' ? 'btn-outline-blue' : ''}`}
              onClick={() => onSelectEquipment('P-101')}
            >
              P-101
            </button>
            <button
              id="btn-quick-inspect-xv101"
              type="button"
              className={`btn btn-sm ${selectedEquipment === 'XV-101' ? 'btn-outline-blue' : ''}`}
              onClick={() => onSelectEquipment('XV-101')}
            >
              XV-101
            </button>
          </div>
        </div>

        <div className="pid-svg-container">
          <svg
            id="pid-schematic-svg"
            className="pid-svg"
            viewBox="0 0 1160 384"
            role="img"
            aria-label="TK-101 Process Tank Interactive P&ID Schematic"
          >
            <defs>
              {/* Tank cutaway interior clip path */}
              <clipPath id="tk101InteriorClip">
                <path d="M 490,74 A 90,20 0 0,1 670,74 L 670,274 A 90,18 0 0,1 490,274 Z" />
              </clipPath>

              {/* Muted ISA-101 steel-slate normal fluid gradient */}
              <linearGradient id="tkFluidNormal" x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stopColor="#7E93A6" />
                <stop offset="45%" stopColor="#94A8BA" />
                <stop offset="100%" stopColor="#788DA0" />
              </linearGradient>

              {/* Amber warning fluid gradient (H / L band) */}
              <linearGradient id="tkFluidWarn" x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stopColor="#D6953A" />
                <stop offset="45%" stopColor="#E7B15D" />
                <stop offset="100%" stopColor="#C9882F" />
              </linearGradient>

              {/* Critical red fluid gradient (HH / LL band) */}
              <linearGradient id="tkFluidCrit" x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stopColor="#C43B3B" />
                <stop offset="45%" stopColor="#DC5858" />
                <stop offset="100%" stopColor="#B83232" />
              </linearGradient>

              {/* Subtle vessel interior shell shading */}
              <linearGradient id="tkShellBg" x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stopColor="#c8c5bc" />
                <stop offset="50%" stopColor="#e8e5dc" />
                <stop offset="100%" stopColor="#bfbcae" />
              </linearGradient>

              {/* Classic Engineering CAD Drafting Grid */}
              <pattern id="cadGrid" width="24" height="24" patternUnits="userSpaceOnUse">
                <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#c4c0b6" strokeWidth="0.7" />
              </pattern>
            </defs>

            {/* Classic CAD Schematic Border & Drafting Grid */}
            <rect
              x={6}
              y={6}
              width={1148}
              height={372}
              fill="#d8d5cc"
              stroke="#000000"
              strokeWidth={1.5}
            />
            <rect x={7} y={7} width={1146} height={370} fill="url(#cadGrid)" />
            <rect x={10} y={10} width={1140} height={364} fill="none" stroke="#808080" strokeWidth={0.8} />

            {/* ============================================================
                1. PROCESS PIPING (Supply -> P-101 -> FT-101 -> TK-101)
               ============================================================ */}

            {/* Supply Header Entry Pipe */}
            <g aria-label="Supply Header Pipe">
              <path
                d="M 28,214 L 168,214"
                fill="none"
                stroke="#47525E"
                strokeWidth={13}
                strokeLinecap="butt"
              />
              <path
                d="M 28,214 L 168,214"
                fill="none"
                stroke={inletFlowing ? '#B7C8D8' : '#CDD5DE'}
                strokeWidth={9}
              />
              {inletFlowing && (
                <path
                  d="M 32,214 L 164,214"
                  fill="none"
                  stroke="#384E64"
                  strokeWidth={2.8}
                  className="pid-flow-animated"
                />
              )}
              <polygon points="22,208 33,214 22,220" fill="#47525E" />
              <line x1={162} y1={204} x2={162} y2={224} stroke="#38414B" strokeWidth={2.2} />
              <text
                x={28}
                y={198}
                fill="#47525E"
                fontSize={10}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                SUPPLY
              </text>
              {(drySupplyInjected || hasDryRun) && (
                <g transform="translate(26, 164)">
                  <rect
                    x={0}
                    y={0}
                    width={96}
                    height={20}
                    fill={hasDryRun ? '#FDECEC' : '#FEF3C7'}
                    stroke={hasDryRun ? '#C81E1E' : '#B45309'}
                    strokeWidth={1.2}
                  />
                  <text
                    x={48}
                    y={13.5}
                    textAnchor="middle"
                    fill={hasDryRun ? '#C81E1E' : '#B45309'}
                    fontSize={9.5}
                    fontWeight={700}
                    fontFamily="Courier New, monospace"
                  >
                    {hasDryRun ? 'DRY-RUN' : 'NO SUPPLY'}
                  </text>
                </g>
              )}
            </g>

            {/* Pump Discharge -> FT-101 -> Tank Top Inlet Pipe */}
            <g aria-label="Pump Discharge Feed Pipe">
              <path
                d="M 208,193 L 246,193 L 246,104 L 512,104 L 512,120"
                fill="none"
                stroke="#47525E"
                strokeWidth={13}
                strokeLinejoin="miter"
              />
              <path
                d="M 208,193 L 246,193 L 246,104 L 512,104 L 512,120"
                fill="none"
                stroke={inletFlowing ? '#B7C8D8' : '#CDD5DE'}
                strokeWidth={9}
                strokeLinejoin="miter"
              />
              {inletFlowing && (
                <path
                  d="M 212,193 L 246,193 L 246,104 L 512,104 L 512,118"
                  fill="none"
                  stroke="#384E64"
                  strokeWidth={2.8}
                  className="pid-flow-animated"
                />
              )}
              {inletFlowing && (
                <g fill="#273849">
                  <polygon points="292,100 300,104 292,108" />
                  <polygon points="396,100 404,104 396,108" />
                  <polygon points="462,100 470,104 462,108" />
                </g>
              )}
              <line x1={234} y1={183} x2={234} y2={203} stroke="#38414B" strokeWidth={2.2} />
              {/* Orifice flange for FT-101 */}
              <line x1={348} y1={94} x2={348} y2={114} stroke="#38414B" strokeWidth={2} />
              <line x1={354} y1={94} x2={354} y2={114} stroke="#38414B" strokeWidth={2} />
            </g>

            {/* ============================================================
                2. OUTLET DRAIN PIPING (TK-101 -> XV-101 -> FT-102 -> Drain)
               ============================================================ */}
            <g aria-label="Tank Outlet Drain Pipe">
              <path
                d="M 580,292 L 580,326 L 808,326"
                fill="none"
                stroke="#47525E"
                strokeWidth={13}
                strokeLinejoin="miter"
              />
              <path
                d="M 580,292 L 580,326 L 808,326"
                fill="none"
                stroke={outletFlowing ? '#B7C8D8' : '#CDD5DE'}
                strokeWidth={9}
                strokeLinejoin="miter"
              />
              {outletFlowing && (
                <path
                  d="M 580,295 L 580,326 L 804,326"
                  fill="none"
                  stroke="#384E64"
                  strokeWidth={2.8}
                  className="pid-flow-animated"
                />
              )}

              <path
                d="M 854,326 L 1120,326"
                fill="none"
                stroke="#47525E"
                strokeWidth={13}
              />
              <path
                d="M 854,326 L 1120,326"
                fill="none"
                stroke={outletFlowing ? '#B7C8D8' : '#CDD5DE'}
                strokeWidth={9}
              />
              {outletFlowing && (
                <path
                  d="M 858,326 L 1116,326"
                  fill="none"
                  stroke="#384E64"
                  strokeWidth={2.8}
                  className="pid-flow-animated"
                />
              )}
              {outletFlowing && (
                <g fill="#273849">
                  <polygon points="682,322 690,326 682,330" />
                  <polygon points="908,322 916,326 908,330" />
                  <polygon points="1048,322 1056,326 1048,330" />
                </g>
              )}

              {/* Orifice flange for FT-102 */}
              <line x1={964} y1={316} x2={964} y2={336} stroke="#38414B" strokeWidth={2} />
              <line x1={970} y1={316} x2={970} y2={336} stroke="#38414B" strokeWidth={2} />

              <polygon points="1118,320 1131,326 1118,332" fill="#47525E" />
              <text
                x={1130}
                y={348}
                textAnchor="end"
                fill="#47525E"
                fontSize={10}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                DRAIN
              </text>

              {/* Silent Pipe Leak Callout */}
              {(hasPipeLeak || pipeBurstInjected) && (
                <g transform="translate(594, 342)">
                  <rect
                    x={0}
                    y={0}
                    width={156}
                    height={20}
                    fill={hasPipeLeak ? '#FDECEC' : '#FEF3C7'}
                    stroke={hasPipeLeak ? '#C81E1E' : '#B45309'}
                    strokeWidth={1.2}
                  />
                  <text
                    x={78}
                    y={13.5}
                    textAnchor="middle"
                    fill={hasPipeLeak ? '#C81E1E' : '#B45309'}
                    fontSize={9.5}
                    fontWeight={700}
                    fontFamily="Courier New, monospace"
                  >
                    {hasPipeLeak
                      ? `PIPE LEAK (${dlevelDt.toFixed(1)} L/s)`
                      : `BURST ${(telemetry?.injected_faults?.pipe_burst_lps ?? 0).toFixed(1)} L/s`}
                  </text>
                </g>
              )}
            </g>

            {/* ============================================================
                3. PROCESS TANK TK-101 (Cylindrical Vessel + Calibrated Scale)
               ============================================================ */}
            <g id="pid-vessel-tk101" aria-label="Process Tank TK-101">
              {/* Structural Support Legs */}
              <rect x={502} y={276} width={11} height={50} fill="#8C96A2" stroke="#47525E" strokeWidth={1.4} />
              <rect x={647} y={276} width={11} height={50} fill="#8C96A2" stroke="#47525E" strokeWidth={1.4} />
              <rect x={495} y={325} width={25} height={5} fill="#5A6572" />
              <rect x={640} y={325} width={25} height={5} fill="#5A6572" />

              {/* Top Atmospheric Vent Nozzle */}
              <rect x={573} y={38} width={14} height={16} fill="#CBD3DC" stroke="#47525E" strokeWidth={1.4} />
              <line x1={569} y1={38} x2={591} y2={38} stroke="#38414B" strokeWidth={2.2} />
              <text
                x={580}
                y={31}
                textAnchor="middle"
                fill="#5A6572"
                fontSize={9}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                VENT
              </text>

              {/* Vessel Shell Interior Background */}
              <path
                d="M 490,74 A 90,20 0 0,1 670,74 L 670,274 A 90,18 0 0,1 490,274 Z"
                fill="url(#tkShellBg)"
              />

              {/* Animated Fluid Fill Clipped to Vessel */}
              <g clipPath="url(#tk101InteriorClip)">
                {/* Internal anti-splash inlet drop pipe */}
                <rect x={508} y={70} width={8} height={48} fill="#9AA5B1" stroke="#47525E" strokeWidth={1} />

                {/* Liquid Body */}
                <rect
                  x={488}
                  y={fluidY}
                  width={184}
                  height={Math.max(0, 296 - fluidY)}
                  fill={fluidFillUrl}
                  style={{ transition: 'y 120ms linear, height 120ms linear' }}
                />

                {/* Flat Meniscus Surface Line */}
                <line
                  x1={490}
                  y1={fluidY}
                  x2={670}
                  y2={fluidY}
                  stroke={meniscusStroke}
                  strokeWidth={2}
                  style={{ transition: 'y1 120ms linear, y2 120ms linear' }}
                />

                {/* Horizontal Dashed Setpoint Reference Inside Vessel */}
                <line
                  x1={491}
                  y1={spY}
                  x2={669}
                  y2={spY}
                  stroke="#000080"
                  strokeWidth={1.2}
                  strokeDasharray="5 4"
                  opacity={0.85}
                />

                {/* Subtle HH and LL Limit Hairlines across Vessel */}
                <line
                  x1={491}
                  y1={hhY}
                  x2={669}
                  y2={hhY}
                  stroke="#C81E1E"
                  strokeWidth={1}
                  strokeDasharray="2 3"
                  opacity={0.6}
                />
                <line
                  x1={491}
                  y1={llY}
                  x2={669}
                  y2={llY}
                  stroke="#C81E1E"
                  strokeWidth={1}
                  strokeDasharray="2 3"
                  opacity={0.6}
                />
              </g>

              {/* Vessel Outer Wall Outline */}
              <path
                d="M 490,74 A 90,20 0 0,1 670,74 L 670,274 A 90,18 0 0,1 490,274 Z"
                fill="none"
                stroke={levelTone === 'crit' ? '#C81E1E' : '#38414B'}
                strokeWidth={levelTone === 'crit' ? 2.4 : 2}
              />

              {/* Weld Seam Lines at Heads */}
              <line x1={490} y1={74} x2={670} y2={74} stroke="#9AA5B1" strokeWidth={0.8} strokeDasharray="3 3" />
              <line x1={490} y1={274} x2={670} y2={274} stroke="#9AA5B1" strokeWidth={0.8} strokeDasharray="3 3" />

              {/* Movable Setpoint Pointer on Left Wall of Tank */}
              <g transform={`translate(490, ${spY})`}>
                <polygon points="0,0 -9,-5 -9,5" fill="#000080" stroke="#000000" strokeWidth={0.8} />
                <rect x={-58} y={-8} width={48} height={16} fill="#d9ecff" stroke="#000080" strokeWidth={1.1} />
                <text
                  x={-34}
                  y={3.5}
                  textAnchor="middle"
                  fill="#000080"
                  fontSize={9.5}
                  fontWeight={700}
                  fontFamily="Courier New, monospace"
                >
                  SP {setpointPct.toFixed(0)}%
                </text>
              </g>

              {/* Calibrated Vertical Scale & ISA-101 Alarm Band Bar (Right of Tank) */}
              <g aria-label="Calibrated Tank Level Scale and Alarm Bands">
                <rect x={682} y={TANK_TOP_Y} width={8} height={Math.max(0, hhY - TANK_TOP_Y)} fill="#F5B8B8" />
                <rect x={682} y={hhY} width={8} height={Math.max(0, hY - hhY)} fill="#F7D89E" />
                <rect x={682} y={hY} width={8} height={Math.max(0, lY - hY)} fill="#D4DBE2" />
                <rect x={682} y={lY} width={8} height={Math.max(0, llY - lY)} fill="#F7D89E" />
                <rect x={682} y={llY} width={8} height={Math.max(0, TANK_BOTTOM_Y - llY)} fill="#F5B8B8" />
                <rect x={682} y={TANK_TOP_Y} width={8} height={TANK_SPAN_Y} fill="none" stroke="#6B7785" strokeWidth={1} />

                {[0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100].map((pct) => {
                  const ty = levelToY(pct)
                  const isMajor = pct % 20 === 0
                  return (
                    <g key={pct}>
                      <line
                        x1={690}
                        y1={ty}
                        x2={isMajor ? 697 : 694}
                        y2={ty}
                        stroke="#47525E"
                        strokeWidth={isMajor ? 1.2 : 0.8}
                      />
                      {isMajor && (
                        <text
                          x={700}
                          y={ty + 3}
                          fill="#5A6572"
                          fontSize={9}
                          fontFamily="Courier New, monospace"
                        >
                          {pct}
                        </text>
                      )}
                    </g>
                  )
                })}

                {/* Alarm Limit Ticks (HH / H / L / LL) */}
                <g>
                  <line x1={680} y1={hhY} x2={722} y2={hhY} stroke="#C81E1E" strokeWidth={1.3} />
                  <rect x={722} y={hhY - 7.5} width={48} height={15} fill="#FDECEC" stroke="#C81E1E" strokeWidth={1} />
                  <text x={746} y={hhY + 3} textAnchor="middle" fill="#C81E1E" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                    HH {thresholds.hh.toFixed(0)}%
                  </text>
                </g>

                <g>
                  <line x1={680} y1={hY} x2={722} y2={hY} stroke="#B45309" strokeWidth={1.1} />
                  <rect x={722} y={hY - 7.5} width={44} height={15} fill="#FEF3C7" stroke="#B45309" strokeWidth={1} />
                  <text x={744} y={hY + 3} textAnchor="middle" fill="#B45309" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                    H {thresholds.h.toFixed(0)}%
                  </text>
                </g>

                <g>
                  <line x1={680} y1={lY} x2={722} y2={lY} stroke="#B45309" strokeWidth={1.1} />
                  <rect x={722} y={lY - 7.5} width={44} height={15} fill="#FEF3C7" stroke="#B45309" strokeWidth={1} />
                  <text x={744} y={lY + 3} textAnchor="middle" fill="#B45309" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                    L {thresholds.l.toFixed(0)}%
                  </text>
                </g>

                <g>
                  <line x1={680} y1={llY} x2={722} y2={llY} stroke="#C81E1E" strokeWidth={1.3} />
                  <rect x={722} y={llY - 7.5} width={48} height={15} fill="#FDECEC" stroke="#C81E1E" strokeWidth={1} />
                  <text x={746} y={llY + 3} textAnchor="middle" fill="#C81E1E" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                    LL {thresholds.ll.toFixed(0)}%
                  </text>
                </g>

                {/* Current Level Pointer Tick on Scale */}
                <polygon
                  points={`681,${fluidY} 675,${fluidY - 4} 675,${fluidY + 4}`}
                  fill={levelTone === 'crit' ? '#C81E1E' : levelTone === 'warn' ? '#B45309' : '#1E252C'}
                />
              </g>
            </g>

            {/* ============================================================
                4. INTERACTIVE INLET FEED PUMP P-101 (ISA Centrifugal Symbol)
               ============================================================ */}
            <g
              id="pid-equip-p101"
              className="pid-interactive"
              role="button"
              tabIndex={0}
              aria-label="Inlet Feed Pump P-101 — click to open equipment faceplate"
              onClick={() => onSelectEquipment('P-101')}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  onSelectEquipment('P-101')
                }
              }}
            >
              {/* Active Selection / Hover Halo */}
              <rect
                x={148}
                y={176}
                width={96}
                height={96}
                fill={selectedEquipment === 'P-101' ? 'rgba(0, 0, 128, 0.08)' : 'transparent'}
                stroke="#000080"
                strokeWidth={selectedEquipment === 'P-101' ? 2 : 1.4}
                strokeDasharray={selectedEquipment === 'P-101' ? 'none' : '4 3'}
                className={selectedEquipment === 'P-101' ? '' : 'pid-hover-ring'}
              />

              {/* Pump Pedestal Base */}
              <polygon
                points="174,250 218,250 209,238 183,238"
                fill="#8C96A2"
                stroke="#38414B"
                strokeWidth={1.5}
              />

              {/* Tangential Discharge Nozzle */}
              <rect
                x={194}
                y={186}
                width={38}
                height={14}
                fill={pumpFill}
                stroke={pumpStroke}
                strokeWidth={1.9}
              />

              {/* Centrifugal Casing Circle */}
              <circle
                cx={196}
                cy={214}
                r={27}
                fill={pumpFill}
                stroke={pumpStroke}
                strokeWidth={2}
              />

              {/* Rotating Impeller Vanes (Spins ONLY when Running) */}
              <g className={pumpCmd ? 'pid-impeller-running' : ''}>
                <line x1={196} y1={196} x2={196} y2={232} stroke={pumpStroke} strokeWidth={1.7} />
                <line x1={178} y1={214} x2={214} y2={214} stroke={pumpStroke} strokeWidth={1.7} />
                <circle cx={196} cy={214} r={6.5} fill={pumpCmd ? '#EEF0F3' : '#9AA5B1'} stroke={pumpStroke} strokeWidth={1.4} />
              </g>

              {/* Manual Override Badge */}
              {controlMode === 'MANUAL' && (
                <g transform="translate(146, 180)">
                  <rect x={0} y={0} width={20} height={16} fill="#000080" />
                  <text x={10} y={11.5} textAnchor="middle" fill="#FFFFFF" fontSize={10} fontWeight={700} fontFamily="Courier New, monospace">
                    M
                  </text>
                </g>
              )}

              {/* Anti-Chatter Cooldown Pill */}
              {antiChatterRem > 0 && (
                <g transform="translate(152, 154)">
                  <rect x={0} y={0} width={88} height={17} fill="#FEF3C7" stroke="#B45309" strokeWidth={1} />
                  <text x={44} y={11.5} textAnchor="middle" fill="#B45309" fontSize={9.5} fontWeight={700} fontFamily="Courier New, monospace">
                    LOCK {antiChatterRem}s
                  </text>
                </g>
              )}

              {/* Bare P-101 Equipment Tag */}
              <text
                x={196}
                y={264}
                textAnchor="middle"
                fill={hasDryRun ? '#C81E1E' : selectedEquipment === 'P-101' ? '#000080' : '#1E252C'}
                fontSize={10.5}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                P-101
              </text>
            </g>

            {/* ============================================================
                5. INTERACTIVE DRAIN CONTROL VALVE XV-101 (ISA Bowtie)
               ============================================================ */}
            <g
              id="pid-equip-xv101"
              className="pid-interactive"
              role="button"
              tabIndex={0}
              aria-label="Drain Control Valve XV-101 — click to open equipment faceplate"
              onClick={() => onSelectEquipment('XV-101')}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  onSelectEquipment('XV-101')
                }
              }}
            >
              {/* Selection / Hover Halo */}
              <rect
                x={794}
                y={268}
                width={74}
                height={90}
                fill={selectedEquipment === 'XV-101' ? 'rgba(0, 0, 128, 0.08)' : 'transparent'}
                stroke="#000080"
                strokeWidth={selectedEquipment === 'XV-101' ? 2 : 1.4}
                strokeDasharray={selectedEquipment === 'XV-101' ? 'none' : '4 3'}
                className={selectedEquipment === 'XV-101' ? '' : 'pid-hover-ring'}
              />

              {/* Actuator Stem & Solenoid Cap */}
              <line x1={831} y1={296} x2={831} y2={326} stroke="#38414B" strokeWidth={2.3} />
              <rect
                x={817}
                y={274}
                width={28}
                height={22}
                fill={valveFill}
                stroke={valveStroke}
                strokeWidth={1.7}
              />
              <text
                x={831}
                y={289}
                textAnchor="middle"
                fill="#1E252C"
                fontSize={10.5}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                S
              </text>

              {/* Bowtie Valve Body */}
              <polygon
                points="808,313 831,326 808,339"
                fill={valveFill}
                stroke={valveStroke}
                strokeWidth={1.9}
                strokeLinejoin="round"
              />
              <polygon
                points="854,313 831,326 854,339"
                fill={valveFill}
                stroke={valveStroke}
                strokeWidth={1.9}
                strokeLinejoin="round"
              />
              <circle cx={831} cy={326} r={3.2} fill={valveStroke} />

              {/* Manual Override Badge */}
              {controlMode === 'MANUAL' && (
                <g transform="translate(852, 274)">
                  <rect x={0} y={0} width={20} height={16} fill="#000080" />
                  <text x={10} y={11.5} textAnchor="middle" fill="#FFFFFF" fontSize={10} fontWeight={700} fontFamily="Courier New, monospace">
                    M
                  </text>
                </g>
              )}

              {/* Bare XV-101 Equipment Tag */}
              <text
                x={831}
                y={352}
                textAnchor="middle"
                fill={selectedEquipment === 'XV-101' ? '#000080' : '#1E252C'}
                fontSize={10.5}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                XV-101
              </text>
            </g>

            {/* ============================================================
                6. FIELD TRANSMITTERS — PURE ISA INSTRUMENT BUBBLES
               ============================================================ */}

            {/* FT-101 Inlet Flow Transmitter */}
            <g id="pid-inst-ft101" aria-label="Inlet Flow Transmitter FT-101">
              <line x1={351} y1={94} x2={351} y2={82} stroke="#47525E" strokeWidth={1.3} />
              <circle cx={351} cy={66} r={16} fill="#F6F7F9" stroke={hasDryRun ? '#C81E1E' : '#38414B'} strokeWidth={1.4} />
              <line x1={336} y1={66} x2={366} y2={66} stroke="#9AA5B1" strokeWidth={0.8} />
              <text x={351} y={63} textAnchor="middle" fill="#1E252C" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                FT
              </text>
              <text x={351} y={75} textAnchor="middle" fill="#38414B" fontSize={8.5} fontWeight={600} fontFamily="Courier New, monospace">
                101
              </text>
            </g>

            {/* LT-101 Ultrasonic Level Transmitter */}
            <g id="pid-inst-lt101" aria-label="Ultrasonic Level Transmitter LT-101">
              <line x1={638} y1={59} x2={638} y2={49} stroke="#47525E" strokeWidth={1.3} />
              <circle
                cx={638}
                cy={34}
                r={15}
                fill={hasSensorFault ? '#FDECEC' : '#F6F7F9'}
                stroke={hasSensorFault ? '#C81E1E' : '#38414B'}
                strokeWidth={1.4}
              />
              <line x1={624} y1={34} x2={652} y2={34} stroke="#9AA5B1" strokeWidth={0.8} />
              <text x={638} y={31.5} textAnchor="middle" fill={hasSensorFault ? '#C81E1E' : '#1E252C'} fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                LT
              </text>
              <text x={638} y={42.5} textAnchor="middle" fill="#38414B" fontSize={8.5} fontWeight={600} fontFamily="Courier New, monospace">
                101
              </text>
              {hasSensorFault && (
                <g transform="translate(658, 25)">
                  <rect x={0} y={0} width={48} height={18} fill="#C81E1E" />
                  <text x={24} y={12} textAnchor="middle" fill="#FFFFFF" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                    FAULT
                  </text>
                </g>
              )}
            </g>

            {/* PT-101 Hydrostatic Pressure Transmitter (Lower Left Tap) */}
            <g id="pid-inst-pt101" aria-label="Hydrostatic Pressure Transmitter PT-101">
              <path d="M 490,272 L 462,272 L 462,310" fill="none" stroke="#47525E" strokeWidth={1.4} />
              <circle cx={462} cy={326} r={16} fill="#F6F7F9" stroke="#38414B" strokeWidth={1.4} />
              <line x1={447} y1={326} x2={477} y2={326} stroke="#9AA5B1" strokeWidth={0.8} />
              <text x={462} y={323} textAnchor="middle" fill="#1E252C" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                PT
              </text>
              <text x={462} y={335} textAnchor="middle" fill="#38414B" fontSize={8.5} fontWeight={600} fontFamily="Courier New, monospace">
                101
              </text>
            </g>

            {/* FT-102 Outlet Drain Flow Transmitter */}
            <g id="pid-inst-ft102" aria-label="Outlet Flow Transmitter FT-102">
              <line x1={967} y1={316} x2={967} y2={290} stroke="#47525E" strokeWidth={1.3} />
              <circle cx={967} cy={274} r={16} fill="#F6F7F9" stroke={hasPipeLeak ? '#C81E1E' : '#38414B'} strokeWidth={1.4} />
              <line x1={952} y1={274} x2={982} y2={274} stroke="#9AA5B1" strokeWidth={0.8} />
              <text x={967} y={271} textAnchor="middle" fill="#1E252C" fontSize={9} fontWeight={700} fontFamily="Courier New, monospace">
                FT
              </text>
              <text x={967} y={283} textAnchor="middle" fill="#38414B" fontSize={8.5} fontWeight={600} fontFamily="Courier New, monospace">
                102
              </text>
            </g>
          </svg>
        </div>

        {/* Single Tight Horizontal Control Bar: MODE | SP | INTERLOCKS */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 10,
            flexWrap: 'wrap',
            padding: '5px 8px',
            borderTop: '1px solid #808080',
            boxShadow: 'inset 0 1px 0 #ffffff',
            backgroundColor: 'var(--win-face)',
          }}
        >
          {/* MODE */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 5 }} role="group" aria-label="Tank Control Mode">
            <span className="mono" style={{ fontSize: 11, fontWeight: 700, color: '#000080' }}>
              MODE:
            </span>
            <button
              id="btn-loop-mode-auto"
              type="button"
              className={`mode-toggle-btn ${controlMode === 'AUTO' ? 'mode-toggle-btn--active-auto' : ''}`}
              style={{ padding: '2px 10px', fontSize: 11 }}
              disabled={!canOperate || isFaultLatched || busyAction === 'mode'}
              onClick={() => onChangeMode('AUTO')}
            >
              AUTO
            </button>
            <button
              id="btn-loop-mode-manual"
              type="button"
              className={`mode-toggle-btn ${controlMode === 'MANUAL' ? 'mode-toggle-btn--active-manual' : ''}`}
              style={{ padding: '2px 10px', fontSize: 11 }}
              disabled={!canOperate || isFaultLatched || busyAction === 'mode'}
              onClick={() => onChangeMode('MANUAL')}
            >
              MANUAL
            </button>
          </div>

          {/* SP */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 5, flex: '1 1 280px', maxWidth: 420 }}>
            <span className="mono" style={{ fontSize: 11, fontWeight: 700, color: '#000080' }}>
              SP:
            </span>
            <input
              id="slider-setpoint"
              type="range"
              className="sp-range"
              style={{ minWidth: 90 }}
              min={Math.ceil(thresholds.ll + 5)}
              max={Math.floor(thresholds.hh - 5)}
              step={0.5}
              value={Number(displayedSp) || setpointPct}
              disabled={!canOperate || busyAction === 'setpoint'}
              onChange={(e) => {
                setSpEditing(true)
                setSpDraft(e.target.value)
              }}
              aria-label="Tank Level Setpoint Slider"
            />
            <input
              id="input-setpoint"
              type="number"
              className="field-input"
              style={{ width: 58, padding: '1px 4px', fontSize: 11.5 }}
              min={15}
              max={88}
              step={0.5}
              value={displayedSp}
              disabled={!canOperate || busyAction === 'setpoint'}
              onFocus={() => {
                setSpDraft(setpointPct.toFixed(1))
                setSpEditing(true)
              }}
              onChange={(e) => {
                setSpEditing(true)
                setSpDraft(e.target.value)
              }}
              aria-label="Tank Level Setpoint Percentage"
            />
            <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
              %
            </span>
            <button
              id="btn-apply-setpoint"
              type="button"
              className="btn btn-sm btn-primary"
              disabled={!canOperate || busyAction === 'setpoint'}
              onClick={handleSubmitSp}
            >
              SET
            </button>
            <button
              id="btn-toggle-thresholds"
              type="button"
              className={`btn btn-sm ${showThresholdEditor ? 'btn-outline-blue' : ''}`}
              onClick={() => {
                setThDraft(thresholds)
                setShowThresholdEditor((prev) => !prev)
              }}
              disabled={!canOperate}
              title={canOperate ? 'Edit LL / L / H / HH limits' : 'Operator or Engineer role required'}
            >
              Limits
            </button>
          </div>

          {/* Inline Interlock Status Pills */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }} aria-label="Safety Interlocks">
            <span className="mono" style={{ fontSize: 11, fontWeight: 700, color: '#000080' }}>
              INTERLOCKS:
            </span>
            {activeInterlocks.length === 0 ? (
              <span
                className="mono"
                title="Dry-Run, Chatter, Leak, Sensor, HH/LL, IWDG clear"
                style={{
                  padding: '1px 7px',
                  border: '1px solid #000000',
                  backgroundColor: '#90ee90',
                  color: '#000000',
                  fontSize: 10.5,
                  fontWeight: 700,
                }}
              >
                OK
              </span>
            ) : (
              activeInterlocks.map((item) => (
                <span
                  key={item.label}
                  className="mono"
                  style={{
                    padding: '1px 6px',
                    border: '1px solid #000000',
                    backgroundColor: item.tone === 'crit' ? '#cc0000' : '#ffff66',
                    color: item.tone === 'crit' ? '#ffffff' : '#000000',
                    fontSize: 10.5,
                    fontWeight: 700,
                  }}
                >
                  {item.label}
                </span>
              ))
            )}
          </div>
        </div>

        {/* Collapsible Alarm Limits Editor (Hidden Until Clicked) */}
        {showThresholdEditor && canOperate && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'flex-end',
              gap: 8,
              flexWrap: 'wrap',
              padding: '4px 8px',
              borderTop: '1px solid #808080',
              backgroundColor: '#e4e1da',
            }}
          >
            {(['ll', 'l', 'h', 'hh'] as const).map((k) => (
              <label
                key={k}
                className="mono"
                style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 11, fontWeight: 700 }}
              >
                <span>{k.toUpperCase()}</span>
                <input
                  id={`input-threshold-${k}`}
                  type="number"
                  className="field-input"
                  style={{ width: 52, padding: '1px 4px', fontSize: 11 }}
                  value={thDraft[k]}
                  onChange={(e) =>
                    setThDraft((prev) => ({ ...prev, [k]: Number(e.target.value) }))
                  }
                />
                <span>%</span>
              </label>
            ))}
            <button
              id="btn-apply-thresholds"
              type="button"
              className="btn btn-sm btn-primary"
              onClick={handleSubmitThresholds}
            >
              APPLY
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
