import { useCallback, useEffect, useState } from 'react'
import { fetchDiagnostics } from '../api/client'
import type {
  AuthSession,
  DiagnosticsEndpointResponse,
  FootprintInfo,
  OtaStatusResponse,
  PendingConfirmation,
  TelemetryData,
} from '../types/scada'
import { formatRuntimeHms } from '../types/scada'
import { OtaManagerPanel } from './OtaManagerPanel'

interface DiagnosticsTabProps {
  telemetry: TelemetryData | null
  glassLatencyMs: number | null
  frameRateHz: number
  session: AuthSession | null
  otaStatus: OtaStatusResponse | null
  otaPollingFast: boolean
  onRefreshOta: () => Promise<void>
  onTriggerFastPoll: () => void
  onRequestOtaConfirmation: (confirm: PendingConfirmation) => void
  onNotify: (tone: 'info' | 'warning' | 'error', title: string, detail: string) => void
}

const STM32_FLASH_TOTAL_BYTES = 1024 * 1024
const STM32_SRAM_TOTAL_BYTES = 128 * 1024
const STM32_CLOCK_HZ = 72_000_000
const CONTROL_PERIOD_US = 20_000

function extractFootprint(resp: DiagnosticsEndpointResponse | null): {
  flashUsed: number | null
  flashTotal: number
  sramUsed: number | null
  sramTotal: number
  textBytes: number | null
  dataBytes: number | null
  bssBytes: number | null
  freertosHeapBytes: number | null
  elfName: string | null
} {
  const fp: FootprintInfo | Record<string, unknown> | null =
    resp?.footprint ?? resp?.firmware_footprint ?? (resp as Record<string, unknown> | null)

  if (!fp || typeof fp !== 'object') {
    return {
      flashUsed: null,
      flashTotal: STM32_FLASH_TOTAL_BYTES,
      sramUsed: null,
      sramTotal: STM32_SRAM_TOTAL_BYTES,
      textBytes: null,
      dataBytes: null,
      bssBytes: null,
      freertosHeapBytes: null,
      elfName: null,
    }
  }

  const f = fp as Record<string, unknown>
  const numOrNull = (val: unknown): number | null =>
    typeof val === 'number' && Number.isFinite(val) ? val : null

  const text = numOrNull(f.text_bytes ?? f.text)
  const data = numOrNull(f.data_bytes ?? f.data)
  const bss = numOrNull(f.bss_bytes ?? f.bss)
  const rodata = numOrNull(f.rodata_bytes ?? f.rodata) ?? 0
  const freertosHeapBytes = numOrNull(f.freertos_heap_bytes)
  const elfName = typeof f.elf === 'string' ? f.elf : null

  const flashUsed =
    numOrNull(f.flash_used_bytes ?? f.flash_bytes ?? f.flash_used) ??
    (text !== null ? text + rodata + (data ?? 0) : null)
  const flashTotal =
    numOrNull(f.flash_total_bytes ?? f.flash_capacity_bytes) ?? STM32_FLASH_TOTAL_BYTES

  const sramUsed =
    numOrNull(f.sram_used_bytes ?? f.ram_used_bytes ?? f.sram_bytes ?? f.ram_bytes) ??
    (data !== null || bss !== null ? (data ?? 0) + (bss ?? 0) : null)
  const sramTotal =
    numOrNull(f.sram_total_bytes ?? f.ram_total_bytes ?? f.sram_capacity_bytes) ??
    STM32_SRAM_TOTAL_BYTES

  return {
    flashUsed,
    flashTotal,
    sramUsed,
    sramTotal,
    textBytes: text,
    dataBytes: data,
    bssBytes: bss,
    freertosHeapBytes,
    elfName,
  }
}

export function DiagnosticsTab({
  telemetry,
  glassLatencyMs,
  frameRateHz,
  session,
  otaStatus,
  otaPollingFast,
  onRefreshOta,
  onTriggerFastPoll,
  onRequestOtaConfirmation,
  onNotify,
}: DiagnosticsTabProps) {
  const [diagPayload, setDiagPayload] = useState<DiagnosticsEndpointResponse | null>(null)
  const [loading, setLoading] = useState(false)

  const refreshDiagnostics = useCallback(async () => {
    setLoading(true)
    try {
      const res = await fetchDiagnostics()
      setDiagPayload(res)
    } catch {
      // Keep live WS telemetry diagnostics if REST endpoint temporarily unavailable
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    let active = true
    const poll = () => {
      void fetchDiagnostics()
        .then((res) => {
          if (active) setDiagPayload(res)
        })
        .catch(() => undefined)
    }
    poll()
    const timer = window.setInterval(poll, 5000)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [])

  const d = telemetry?.diagnostics
  const fp = extractFootprint(diagPayload)

  const flashPct =
    fp.flashUsed !== null ? Math.min(100, (fp.flashUsed / fp.flashTotal) * 100) : 0
  const sramPct =
    fp.sramUsed !== null ? Math.min(100, (fp.sramUsed / fp.sramTotal) * 100) : 0

  const wcetCycles = d?.control_wcet_cycles ?? 0
  const lastCycles = d?.control_last_cycles ?? 0
  const wcetUs =
    d?.control_wcet_us !== undefined && d.control_wcet_us > 0
      ? d.control_wcet_us
      : (wcetCycles / STM32_CLOCK_HZ) * 1_000_000
  const lastUs = (lastCycles / STM32_CLOCK_HZ) * 1_000_000
  const maxJitterUs = d?.control_max_jitter_us ?? 0
  const loopCount = d?.control_loop_count ?? 0
  const cpuBudgetPct = Math.min(100, (wcetUs / CONTROL_PERIOD_US) * 100)

  const rxOk = d?.rx_ok_frames ?? 0
  const rxCrcErr = d?.rx_crc_errors ?? 0
  const hostRxOk = d?.host_rx_ok_frames ?? 0
  const hostRxCrcErr = d?.host_rx_crc_errors ?? 0

  const taskStacks = [
    {
      name: 'vSafetyWatchdogTask',
      prio: 'P4',
      hwmWords: d?.stack_hwm_safety ?? 0,
      allocWords: diagPayload?.task_stacks?.vSafetyWatchdogTask?.allocated_words ?? 512,
    },
    {
      name: 'vControlLoopTask',
      prio: 'P3',
      hwmWords: d?.stack_hwm_control ?? 0,
      allocWords: diagPayload?.task_stacks?.vControlLoopTask?.allocated_words ?? 512,
    },
    {
      name: 'vSensorFilterTask',
      prio: 'P2',
      hwmWords: d?.stack_hwm_filter ?? 0,
      allocWords: diagPayload?.task_stacks?.vSensorFilterTask?.allocated_words ?? 512,
    },
    {
      name: 'vCommsTask',
      prio: 'P1',
      hwmWords: d?.stack_hwm_comms ?? 0,
      allocWords: diagPayload?.task_stacks?.vCommsTask?.allocated_words ?? 512,
    },
  ]

  const iwdgOk = d?.iwdg_ok ?? false
  const renodeConnected = d?.renode_connected ?? false

  const elfParts = [
    fp.elfName,
    fp.textBytes !== null ? `.text ${fp.textBytes.toLocaleString()} B` : null,
    fp.dataBytes !== null ? `.data ${fp.dataBytes.toLocaleString()} B` : null,
    fp.bssBytes !== null ? `.bss ${fp.bssBytes.toLocaleString()} B` : null,
    fp.freertosHeapBytes !== null ? `Heap ${(fp.freertosHeapBytes / 1024).toFixed(0)} KB` : null,
  ].filter(Boolean)

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      <div className="panel">
        <div className="panel-header">
          <h2 className="panel-title">MCU DIAGNOSTICS</h2>
          <button
            id="btn-diag-refresh"
            type="button"
            className="btn btn-sm"
            onClick={() => void refreshDiagnostics()}
            disabled={loading}
          >
            {loading ? '...' : 'Refresh'}
          </button>
        </div>

        <div className="panel-body">
          <div className="diag-grid" style={{ alignItems: 'start' }}>
            {/* Table 1: MCU & LINK */}
            <table className="reg-table" id="diag-mcu-link-table">
              <thead>
                <tr>
                  <th colSpan={3}>MCU &amp; LINK</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>IWDG</td>
                  <td
                    className={
                      !telemetry ? undefined : iwdgOk ? 'reg-cell-active' : 'reg-cell-fault'
                    }
                  >
                    {!telemetry ? 'WAIT' : iwdgOk ? 'OK' : 'TIMEOUT'}
                  </td>
                  <td>0x40003000 · 20 Hz</td>
                </tr>
                <tr>
                  <td>Renode UART2</td>
                  <td
                    className={
                      !telemetry
                        ? undefined
                        : renodeConnected
                          ? 'reg-cell-active'
                          : 'reg-cell-fault'
                    }
                  >
                    {!telemetry ? 'WAIT' : renodeConnected ? 'CONNECTED' : 'OFFLINE'}
                  </td>
                  <td>127.0.0.1:3456</td>
                </tr>
                <tr>
                  <td>MCU Uptime</td>
                  <td>{formatRuntimeHms((telemetry?.mcu_uptime_ms ?? 0) / 1000)}</td>
                  <td>{(telemetry?.mcu_uptime_ms ?? 0).toLocaleString()} ms</td>
                </tr>
                <tr>
                  <td>Sim Clock</td>
                  <td>{formatRuntimeHms((telemetry?.plant_time_ms ?? 0) / 1000)}</td>
                  <td>{(telemetry?.plant_time_ms ?? 0).toLocaleString()} ms</td>
                </tr>
                <tr>
                  <td>Glass Latency</td>
                  <td id="diag-glass-latency">
                    {glassLatencyMs !== null ? `${glassLatencyMs.toFixed(0)} ms` : '—'}
                  </td>
                  <td>WS {frameRateHz > 0 ? `${frameRateHz.toFixed(1)} Hz` : '0.0 Hz'}</td>
                </tr>
                <tr>
                  <td>Control WCET</td>
                  <td id="diag-wcet-us">{wcetUs.toFixed(1)} µs</td>
                  <td>
                    {wcetCycles.toLocaleString()} cyc ({cpuBudgetPct.toFixed(2)}% / 20 ms)
                  </td>
                </tr>
                <tr>
                  <td>Last / Jitter</td>
                  <td className={maxJitterUs > 2000 ? 'reg-cell-warn' : undefined}>
                    {lastUs.toFixed(1)} µs /{' '}
                    <span id="diag-max-jitter">{maxJitterUs.toLocaleString()} µs</span>
                  </td>
                  <td>
                    {lastCycles.toLocaleString()} cyc · {loopCount.toLocaleString()} loops
                  </td>
                </tr>
                <tr>
                  <td>MCU RX</td>
                  <td>
                    <span id="diag-mcu-rx-ok">{rxOk.toLocaleString()}</span> OK
                  </td>
                  <td className={rxCrcErr > 0 ? 'reg-cell-warn' : undefined}>
                    <span id="diag-mcu-crc-errors">{rxCrcErr.toLocaleString()}</span> CRC err
                  </td>
                </tr>
                <tr>
                  <td>Host RX</td>
                  <td>{hostRxOk.toLocaleString()} OK</td>
                  <td className={hostRxCrcErr > 0 ? 'reg-cell-warn' : undefined}>
                    {hostRxCrcErr.toLocaleString()} CRC err
                  </td>
                </tr>
              </tbody>
            </table>

            {/* Table 2: RTOS STACKS & MEMORY */}
            <table className="reg-table" id="diag-rtos-mem-table">
              <thead>
                <tr>
                  <th colSpan={3}>RTOS STACKS &amp; MEMORY</th>
                </tr>
              </thead>
              <tbody>
                {taskStacks.map((task) => {
                  const alloc = Math.max(task.allocWords, task.hwmWords || 1)
                  const freePct = Math.min(100, (task.hwmWords / alloc) * 100)
                  const lowCrit = task.hwmWords > 0 && task.hwmWords < 32
                  const lowWarn = task.hwmWords >= 32 && task.hwmWords < 64
                  return (
                    <tr key={task.name}>
                      <td style={{ textAlign: 'left' }}>
                        {task.name}{' '}
                        <span style={{ fontWeight: 400, color: '#404040' }}>{task.prio}</span>
                      </td>
                      <td
                        className={
                          lowCrit ? 'reg-cell-fault' : lowWarn ? 'reg-cell-warn' : undefined
                        }
                        style={{ whiteSpace: 'nowrap' }}
                      >
                        {task.hwmWords}w ({(task.hwmWords * 4).toLocaleString()} B)
                      </td>
                      <td style={{ width: '34%', minWidth: 96 }}>
                        <div className="bar-track" style={{ height: 11 }}>
                          <div
                            className={`bar-fill ${
                              lowCrit ? 'bar-fill--crit' : lowWarn ? 'bar-fill--warn' : ''
                            }`}
                            style={{ width: `${freePct}%` }}
                          />
                        </div>
                      </td>
                    </tr>
                  )
                })}
                <tr>
                  <td style={{ textAlign: 'left' }}>Flash (1024 KB)</td>
                  <td id="diag-flash-usage" style={{ whiteSpace: 'nowrap' }}>
                    {fp.flashUsed !== null
                      ? `${(fp.flashUsed / 1024).toFixed(1)} KB (${flashPct.toFixed(1)}%)`
                      : '—'}
                  </td>
                  <td>
                    <div className="bar-track" style={{ height: 11 }}>
                      <div
                        className={`bar-fill ${
                          flashPct > 85 ? 'bar-fill--crit' : flashPct > 70 ? 'bar-fill--warn' : ''
                        }`}
                        style={{ width: `${Math.max(fp.flashUsed ? 2 : 0, flashPct)}%` }}
                      />
                    </div>
                  </td>
                </tr>
                <tr>
                  <td style={{ textAlign: 'left' }}>SRAM (128 KB)</td>
                  <td id="diag-sram-usage" style={{ whiteSpace: 'nowrap' }}>
                    {fp.sramUsed !== null
                      ? `${(fp.sramUsed / 1024).toFixed(1)} KB (${sramPct.toFixed(1)}%)`
                      : '—'}
                  </td>
                  <td>
                    <div className="bar-track" style={{ height: 11 }}>
                      <div
                        className={`bar-fill ${
                          sramPct > 85 ? 'bar-fill--crit' : sramPct > 70 ? 'bar-fill--warn' : ''
                        }`}
                        style={{ width: `${Math.max(fp.sramUsed ? 2 : 0, sramPct)}%` }}
                      />
                    </div>
                  </td>
                </tr>
                {elfParts.length > 0 && (
                  <tr>
                    <td style={{ textAlign: 'left' }}>ELF</td>
                    <td colSpan={2} style={{ fontSize: 10.5 }}>
                      {elfParts.join(' · ')}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Compact OTA Firmware Manager */}
      <OtaManagerPanel
        telemetry={telemetry}
        session={session}
        otaStatus={otaStatus}
        pollingFast={otaPollingFast}
        onRefreshOta={onRefreshOta}
        onTriggerFastPoll={onTriggerFastPoll}
        onRequestOtaConfirmation={onRequestOtaConfirmation}
        onNotify={onNotify}
      />
    </div>
  )
}
