import { useEffect, useState } from 'react'
import type { CSSProperties } from 'react'
import {
  clearAllSilFaults,
  resetSilPlant,
  setFaultDrySupply,
  setFaultPipeBurst,
  setFaultSensorFreeze,
  setFaultSensorSpike,
  setFaultUartCorruption,
} from '../api/client'
import type { AuthSession, InjectedFaultsData } from '../types/scada'

interface FaultInjectorDrawerProps {
  open: boolean
  injectedFaults: InjectedFaultsData | null
  session: AuthSession | null
  onClose: () => void
  onNotify: (tone: 'info' | 'warning' | 'error', title: string, detail: string) => void
}

type SpikeMode = 'transient' | 'persistent_slew' | 'out_of_range'

export function FaultInjectorDrawer({
  open,
  injectedFaults,
  session,
  onClose,
  onNotify,
}: FaultInjectorDrawerProps) {
  const [busyKey, setBusyKey] = useState<string | null>(null)
  const [burstRate, setBurstRate] = useState<number>(3.5)
  const [spikeMode, setSpikeMode] = useState<SpikeMode>('transient')
  const [spikeMagnitude, setSpikeMagnitude] = useState<number>(45)
  const [uartDropPct, setUartDropPct] = useState<number>(10)
  const [uartFlipPct, setUartFlipPct] = useState<number>(5)
  const [customResetLevel, setCustomResetLevel] = useState<number>(45)

  useEffect(() => {
    if (!open) return
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', handleEsc)
    return () => window.removeEventListener('keydown', handleEsc)
  }, [open, onClose])

  if (!open) return null

  const canInject = session !== null && session.role !== 'VIEWER'
  const drySupply = injectedFaults?.dry_supply ?? false
  const activeBurst = injectedFaults?.pipe_burst_lps ?? 0
  const burstActive = activeBurst > 0.01
  const sensorFreeze = injectedFaults?.sensor_freeze ?? false
  const sensorSpike = injectedFaults?.sensor_spike ?? false
  const activeDrop = (injectedFaults?.uart_drop_rate ?? 0) * 100
  const activeFlip = (injectedFaults?.uart_bit_flip_rate ?? 0) * 100
  const uartCorrupted = activeDrop > 0.05 || activeFlip > 0.05

  const anyActive = drySupply || burstActive || sensorFreeze || sensorSpike || uartCorrupted

  const runAction = async (
    key: string,
    title: string,
    detail: string,
    fn: () => Promise<unknown>,
  ) => {
    setBusyKey(key)
    try {
      await fn()
      onNotify('warning', title, detail)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'SIL fault request failed'
      onNotify('error', `${title} Failed`, msg)
    } finally {
      setBusyKey(null)
    }
  }

  const handleSpikeModeSelect = (mode: SpikeMode) => {
    setSpikeMode(mode)
    if (mode === 'transient') setSpikeMagnitude(45)
    else if (mode === 'persistent_slew') setSpikeMagnitude(55)
    else setSpikeMagnitude(115)
  }

  const rowStyle = (active: boolean): CSSProperties => ({
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 6,
    padding: '6px 8px',
    borderBottom: '1px solid #000000',
    backgroundColor: active ? '#ffff99' : '#ffffff',
  })

  return (
    <div
      id="sil-fault-injector-drawer"
      className="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="fault-drawer-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="drawer-panel">
        <div className={`drawer-header ${anyActive ? 'drawer-header--active' : ''}`}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <h2 id="fault-drawer-title" className="panel-title">
              SIL FAULTS
            </h2>
            {anyActive && <span className="fault-status-pill fault-status-pill--active">ACTIVE</span>}
          </div>
          <button
            id="btn-fault-drawer-close"
            type="button"
            className="btn btn-sm"
            onClick={onClose}
          >
            Close ×
          </button>
        </div>

        <div className="drawer-body" style={{ gap: 6 }}>
          {!canInject && (
            <div className="faceplate-notice faceplate-notice--warn mono" style={{ padding: '4px 7px' }}>
              VIEWER: read-only
            </div>
          )}

          {/* Compact 5-Row Fault Switchboard */}
          <div style={{ border: '1px solid #000000', borderBottom: 'none' }}>
            {/* 1. Dry Supply */}
            <div style={rowStyle(drySupply)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                <strong style={{ fontSize: 11.5, whiteSpace: 'nowrap' }}>Dry Supply</strong>
                <span className={`fault-status-pill ${drySupply ? 'fault-status-pill--active' : ''}`}>
                  {drySupply ? 'ON' : 'OFF'}
                </span>
              </div>
              <button
                id="btn-fault-dry-supply-toggle"
                type="button"
                className={`btn btn-sm ${drySupply ? 'btn-amber' : 'btn-primary'}`}
                disabled={!canInject || busyKey === 'dry'}
                onClick={() =>
                  void runAction(
                    'dry',
                    drySupply ? 'Dry Supply Cleared' : 'Dry Supply Injected',
                    drySupply ? 'Inlet supply restored' : 'Supply flow cut to 0 L/s',
                    () => setFaultDrySupply(!drySupply),
                  )
                }
              >
                {drySupply ? 'Clear' : 'Inject'}
              </button>
            </div>

            {/* 2. Pipe Burst */}
            <div style={rowStyle(burstActive)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                <strong style={{ fontSize: 11.5, whiteSpace: 'nowrap' }}>Pipe Burst</strong>
                <span className={`fault-status-pill ${burstActive ? 'fault-status-pill--active' : ''}`}>
                  {burstActive ? `${activeBurst.toFixed(1)} L/s` : 'OFF'}
                </span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                <input
                  id="slider-fault-pipe-burst"
                  type="number"
                  className="field-input"
                  style={{ width: 52, padding: '1px 4px', fontSize: 11 }}
                  min={0.5}
                  max={10.0}
                  step={0.5}
                  value={burstRate}
                  onChange={(e) => {
                    const v = Number(e.target.value)
                    if (Number.isFinite(v)) setBurstRate(Math.max(0.5, Math.min(10, v)))
                  }}
                  aria-label="Pipe burst L/s"
                />
                <span className="mono" style={{ fontSize: 10.5 }}>
                  L/s
                </span>
                {burstActive ? (
                  <button
                    id="btn-fault-pipe-burst-clear"
                    type="button"
                    className="btn btn-sm btn-amber"
                    disabled={!canInject || busyKey === 'burst'}
                    onClick={() =>
                      void runAction(
                        'burst',
                        'Pipe Burst Cleared',
                        'Leak rate reset to 0.0 L/s',
                        () => setFaultPipeBurst(0),
                      )
                    }
                  >
                    Clear
                  </button>
                ) : (
                  <button
                    id="btn-fault-pipe-burst-inject"
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={!canInject || busyKey === 'burst'}
                    onClick={() =>
                      void runAction(
                        'burst',
                        'Pipe Burst Injected',
                        `Leak set to ${burstRate.toFixed(1)} L/s`,
                        () => setFaultPipeBurst(burstRate),
                      )
                    }
                  >
                    Inject
                  </button>
                )}
              </div>
            </div>

            {/* 3. LT-101 Freeze */}
            <div style={rowStyle(sensorFreeze)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                <strong style={{ fontSize: 11.5, whiteSpace: 'nowrap' }}>LT-101 Freeze</strong>
                <span className={`fault-status-pill ${sensorFreeze ? 'fault-status-pill--active' : ''}`}>
                  {sensorFreeze ? 'FROZEN' : 'OFF'}
                </span>
              </div>
              <button
                id="btn-fault-sensor-freeze-toggle"
                type="button"
                className={`btn btn-sm ${sensorFreeze ? 'btn-amber' : 'btn-primary'}`}
                disabled={!canInject || busyKey === 'freeze'}
                onClick={() =>
                  void runAction(
                    'freeze',
                    sensorFreeze ? 'Sensor Freeze Cleared' : 'Sensor Freeze Injected',
                    sensorFreeze ? 'LT-101 live tracking resumed' : 'LT-101 value frozen',
                    () => setFaultSensorFreeze(!sensorFreeze),
                  )
                }
              >
                {sensorFreeze ? 'Clear' : 'Freeze'}
              </button>
            </div>

            {/* 4. LT-101 Spike */}
            <div style={rowStyle(sensorSpike)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 5, minWidth: 0 }}>
                <strong style={{ fontSize: 11.5, whiteSpace: 'nowrap' }}>LT-101 Spike</strong>
                <span className={`fault-status-pill ${sensorSpike ? 'fault-status-pill--active' : ''}`}>
                  {sensorSpike ? 'ON' : 'OFF'}
                </span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                <select
                  id="select-spike-mode"
                  className="field-input"
                  style={{ padding: '1px 3px', fontSize: 11 }}
                  value={spikeMode}
                  onChange={(e) => handleSpikeModeSelect(e.target.value as SpikeMode)}
                  aria-label="Spike mode"
                >
                  <option value="transient">Glitch</option>
                  <option value="persistent_slew">Slew</option>
                  <option value="out_of_range">OOR</option>
                </select>
                <input
                  id="input-spike-magnitude"
                  type="number"
                  className="field-input"
                  style={{ width: 48, padding: '1px 4px', fontSize: 11 }}
                  min={-50}
                  max={150}
                  step={5}
                  value={spikeMagnitude}
                  onChange={(e) => {
                    const v = Number(e.target.value)
                    if (Number.isFinite(v)) setSpikeMagnitude(v)
                  }}
                  aria-label="Spike magnitude percent"
                />
                <span className="mono" style={{ fontSize: 10.5 }}>
                  %
                </span>
                {sensorSpike ? (
                  <button
                    id="btn-fault-spike-clear"
                    type="button"
                    className="btn btn-sm btn-amber"
                    disabled={!canInject || busyKey === 'spike'}
                    onClick={() =>
                      void runAction(
                        'spike',
                        'Sensor Spike Cleared',
                        'LT-101 restored',
                        () => setFaultSensorSpike({ enabled: false }),
                      )
                    }
                  >
                    Clear
                  </button>
                ) : (
                  <button
                    id="btn-fault-spike-inject"
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={!canInject || busyKey === 'spike'}
                    onClick={() => {
                      const isPersistent = spikeMode !== 'transient'
                      void runAction(
                        'spike',
                        isPersistent ? 'Sensor Fault Injected' : 'Glitch Injected',
                        `LT-101 ${spikeMagnitude}% (${isPersistent ? 'persistent' : '20ms'})`,
                        () =>
                          setFaultSensorSpike({
                            enabled: true,
                            magnitude_pct: spikeMagnitude,
                            duration_ms: isPersistent ? 60000 : 20,
                            persistent: isPersistent,
                          }),
                      )
                    }}
                  >
                    Inject
                  </button>
                )}
              </div>
            </div>

            {/* 5. UART Corruption */}
            <div style={rowStyle(uartCorrupted)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 5, minWidth: 0 }}>
                <strong style={{ fontSize: 11.5, whiteSpace: 'nowrap' }}>UART Corrupt</strong>
                <span
                  className={`fault-status-pill ${uartCorrupted ? 'fault-status-pill--active' : ''}`}
                >
                  {uartCorrupted
                    ? `D${activeDrop.toFixed(0)}/F${activeFlip.toFixed(0)}`
                    : 'CLEAN'}
                </span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 3 }}>
                <span className="mono" style={{ fontSize: 10.5 }}>
                  D
                </span>
                <input
                  id="slider-uart-drop"
                  type="number"
                  className="field-input"
                  style={{ width: 40, padding: '1px 3px', fontSize: 11 }}
                  min={0}
                  max={30}
                  step={1}
                  value={uartDropPct}
                  onChange={(e) => {
                    const v = Number(e.target.value)
                    if (Number.isFinite(v)) setUartDropPct(Math.max(0, Math.min(30, v)))
                  }}
                  aria-label="UART drop percent"
                />
                <span className="mono" style={{ fontSize: 10.5 }}>
                  F
                </span>
                <input
                  id="slider-uart-flip"
                  type="number"
                  className="field-input"
                  style={{ width: 40, padding: '1px 3px', fontSize: 11 }}
                  min={0}
                  max={20}
                  step={1}
                  value={uartFlipPct}
                  onChange={(e) => {
                    const v = Number(e.target.value)
                    if (Number.isFinite(v)) setUartFlipPct(Math.max(0, Math.min(20, v)))
                  }}
                  aria-label="UART bit-flip percent"
                />
                {uartCorrupted ? (
                  <button
                    id="btn-fault-uart-clear"
                    type="button"
                    className="btn btn-sm btn-amber"
                    disabled={!canInject || busyKey === 'uart'}
                    onClick={() =>
                      void runAction('uart', 'UART Restored', 'Drop 0% / Flip 0%', () =>
                        setFaultUartCorruption(0, 0),
                      )
                    }
                  >
                    Clear
                  </button>
                ) : (
                  <button
                    id="btn-fault-uart-apply"
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={!canInject || busyKey === 'uart'}
                    onClick={() =>
                      void runAction(
                        'uart',
                        'UART Corruption Applied',
                        `Drop ${uartDropPct}% / Flip ${uartFlipPct}%`,
                        () => setFaultUartCorruption(uartDropPct / 100, uartFlipPct / 100),
                      )
                    }
                  >
                    Apply
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>

        {/* Compact 2-Row Footer */}
        <div className="drawer-footer" style={{ gap: 5 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
            <button
              id="btn-fault-clear-all"
              type="button"
              className="btn btn-sm btn-amber"
              disabled={!canInject || busyKey === 'clear-all'}
              onClick={() =>
                void runAction(
                  'clear-all',
                  'All Faults Cleared',
                  'Plant & UART restored',
                  () => clearAllSilFaults(),
                )
              }
            >
              Clear All
            </button>
            <div className="toolbar-group">
              <button
                id="btn-reset-plant-25"
                type="button"
                className="btn btn-sm"
                disabled={!canInject || busyKey === 'reset-plant'}
                onClick={() =>
                  void runAction('reset-plant', 'Plant → 25%', 'Reset to 25%', () =>
                    resetSilPlant(25),
                  )
                }
              >
                25%
              </button>
              <button
                id="btn-reset-plant-45"
                type="button"
                className="btn btn-sm"
                disabled={!canInject || busyKey === 'reset-plant'}
                onClick={() =>
                  void runAction('reset-plant', 'Plant → 45%', 'Reset to 45%', () =>
                    resetSilPlant(45),
                  )
                }
              >
                45%
              </button>
              <button
                id="btn-reset-plant-85"
                type="button"
                className="btn btn-sm"
                disabled={!canInject || busyKey === 'reset-plant'}
                onClick={() =>
                  void runAction('reset-plant', 'Plant → 85%', 'Reset to 85%', () =>
                    resetSilPlant(85),
                  )
                }
              >
                85%
              </button>
            </div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span className="mono" style={{ fontSize: 11 }}>
              Level %:
            </span>
            <input
              id="input-reset-plant-level"
              type="number"
              className="field-input"
              style={{ width: 60, padding: '1px 4px', fontSize: 11 }}
              min={0}
              max={100}
              step={1}
              value={customResetLevel}
              onChange={(e) => {
                const v = Number(e.target.value)
                if (Number.isFinite(v)) setCustomResetLevel(Math.max(0, Math.min(100, v)))
              }}
            />
            <button
              id="btn-reset-plant-custom"
              type="button"
              className="btn btn-sm btn-outline-blue"
              disabled={!canInject || busyKey === 'reset-plant'}
              onClick={() =>
                void runAction(
                  'reset-plant',
                  `Plant → ${customResetLevel}%`,
                  `TK-101 set to ${(customResetLevel * 10).toFixed(0)} L`,
                  () => resetSilPlant(customResetLevel),
                )
              }
            >
              Reset
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
