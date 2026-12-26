import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ackAlarm,
  fetchOtaStatus,
  login,
  sendEstopCommand,
  sendModeCommand,
  sendPumpCommand,
  sendResetFaultCommand,
  sendSetpointCommand,
  sendThresholdsCommand,
  sendValveCommand,
  shelveAlarm,
  unshelveAlarm,
} from './api/client'
import { AlarmBanner } from './components/AlarmBanner'
import { AlarmsAuditTab } from './components/AlarmsAuditTab'
import { ConfirmationModal } from './components/ConfirmationModal'
import { DiagnosticsTab } from './components/DiagnosticsTab'
import { EquipmentFaceplate } from './components/EquipmentFaceplate'
import { FaultInjectorDrawer } from './components/FaultInjectorDrawer'
import { HardwareBenchPanel } from './components/HardwareBenchPanel'
import { HistorianTab } from './components/HistorianTab'
import { LoginModal } from './components/LoginModal'
import { PidSchematic } from './components/PidSchematic'
import { TopHeader } from './components/TopHeader'
import { useScadaStream } from './hooks/useScadaStream'
import { IS_STANDALONE } from './sim/standaloneEngine'
import type {
  AuthSession,
  CommandResponse,
  ControlMode,
  EquipmentTag,
  OtaStatusResponse,
  PendingConfirmation,
  TabId,
  Thresholds,
} from './types/scada'
import { formatFirmwareVersion } from './types/scada'

const QUICK_CREDENTIALS: Record<'operator' | 'engineer' | 'viewer', string> = {
  operator: 'scada123',
  engineer: 'eng123',
  viewer: 'view123',
}

function summarizeCmdAck(res: CommandResponse, fallback: string): {
  tone: 'info' | 'warning' | 'error'
  detail: string
} {
  const ackName = res.ack_status_name ?? (res.ok === false ? 'REJECTED' : 'OK')
  const fsmSuffix = res.fsm_state ? ` | ${res.fsm_state}` : ''
  if (res.ok === false || (res.ack_status !== undefined && res.ack_status !== 0)) {
    return {
      tone: 'warning',
      detail: `ACK: ${ackName}${fsmSuffix}`,
    }
  }
  return {
    tone: 'info',
    detail: res.ack_status_name ? `ACK: ${ackName}${fsmSuffix}` : `${fallback}${fsmSuffix}`,
  }
}

export function App() {
  const stream = useScadaStream()

  const [activeTab, setActiveTab] = useState<TabId>('pid')
  const [selectedEquipment, setSelectedEquipment] = useState<EquipmentTag | null>(null)
  const [faultDrawerOpen, setFaultDrawerOpen] = useState(false)
  const [loginModalOpen, setLoginModalOpen] = useState(false)
  const [loginError, setLoginError] = useState<string | null>(null)
  const [session, setSession] = useState<AuthSession | null>(null)
  const [authBusy, setAuthBusy] = useState(false)
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirmation | null>(null)
  const [otaStatus, setOtaStatus] = useState<OtaStatusResponse | null>(null)
  const [otaFastGrace, setOtaFastGrace] = useState(false)

  const autoLoginAttemptedRef = useRef(false)
  const otaInFlightRef = useRef(false)
  const prevOtaInProgressRef = useRef(false)
  const otaFastGraceTimerRef = useRef<number | null>(null)

  const pushToast = useCallback(
    (_tone: 'info' | 'warning' | 'error', _title: string, _detail: string) => {
      // Notifications intentionally suppressed for clean bench UI
    },
    [],
  )

  const triggerFastOtaPoll = useCallback(() => {
    setOtaFastGrace(true)
    if (otaFastGraceTimerRef.current !== null) {
      window.clearTimeout(otaFastGraceTimerRef.current)
    }
    otaFastGraceTimerRef.current = window.setTimeout(() => {
      setOtaFastGrace(false)
      otaFastGraceTimerRef.current = null
    }, 6000)
  }, [])

  useEffect(() => {
    return () => {
      if (otaFastGraceTimerRef.current !== null) {
        window.clearTimeout(otaFastGraceTimerRef.current)
      }
    }
  }, [])

  const applyOtaSnapshot = useCallback(
    (next: OtaStatusResponse) => {
      const wasInProgress = prevOtaInProgressRef.current
      prevOtaInProgressRef.current = Boolean(next.in_progress)
      setOtaStatus(next)

      if (wasInProgress && !next.in_progress) {
        const upperPhase = next.phase.toUpperCase()
        const upperState = next.ota_state.toUpperCase()
        if (upperState === 'ROLLED_BACK') {
          pushToast(
            'warning',
            'OTA Rollback',
            `Restored ${formatFirmwareVersion(next.active_version)} (rollbacks: ${next.rollback_count})`,
          )
        } else if (upperPhase === 'COMPLETE') {
          const detail =
            upperState === 'READY'
              ? `Staged in Sector 6 (${next.ota_state})`
              : `Running ${formatFirmwareVersion(next.active_version)} (${next.ota_state})`
          pushToast('info', 'OTA Complete', detail)
        } else if (upperPhase === 'FAILED') {
          pushToast('error', 'OTA Failed', next.error ?? 'Transfer or verification failed')
        }
      }
    },
    [pushToast],
  )

  const refreshOtaStatus = useCallback(async () => {
    if (otaInFlightRef.current) return
    otaInFlightRef.current = true
    try {
      const next = await fetchOtaStatus()
      applyOtaSnapshot(next)
    } catch {
      // Preserve last known OTA snapshot while backend/plant reconnects
    } finally {
      otaInFlightRef.current = false
    }
  }, [applyOtaSnapshot])

  const openDiagnosticsTab = useCallback(() => {
    setActiveTab('diagnostics')
    void refreshOtaStatus()
  }, [refreshOtaStatus])

  const otaPollingFast = Boolean(otaStatus?.in_progress) || otaFastGrace

  // Poll GET /api/ota/status at 4 Hz (250 ms) during active transfer, 0.3 Hz (3333 ms) when idle
  useEffect(() => {
    let active = true
    const poll = () => {
      if (otaInFlightRef.current) return
      otaInFlightRef.current = true
      void fetchOtaStatus()
        .then((next) => {
          if (active) {
            applyOtaSnapshot(next)
          }
        })
        .catch(() => undefined)
        .finally(() => {
          otaInFlightRef.current = false
        })
    }
    poll()
    const intervalMs = otaPollingFast ? 250 : 3333
    const timer = window.setInterval(poll, intervalMs)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [otaPollingFast, applyOtaSnapshot])

  const performLogin = useCallback(
    async (username: string, password: string, silent = false) => {
      setAuthBusy(true)
      setLoginError(null)
      try {
        const s = await login(username, password)
        setSession(s)
        setLoginModalOpen(false)
        if (!silent) {
          pushToast('info', 'Session Active', `${s.username} [${s.role}]`)
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : 'Authentication failed'
        if (!silent) {
          setLoginError(msg)
          pushToast('error', 'Login Failed', msg)
        }
      } finally {
        setAuthBusy(false)
      }
    },
    [pushToast],
  )

  // Auto-login as operator/scada123 on startup and retry cleanly once backend WS connects
  useEffect(() => {
    if (session) return
    if (autoLoginAttemptedRef.current && stream.status !== 'CONNECTED') return
    autoLoginAttemptedRef.current = true
    let active = true
    void login('operator', QUICK_CREDENTIALS.operator)
      .then((s) => {
        if (active) setSession(s)
      })
      .catch(() => {
        // Will retry automatically when WS connects
      })
    return () => {
      active = false
    }
  }, [stream.status, session])

  const handleQuickRoleSwitch = useCallback(
    (user: 'operator' | 'engineer' | 'viewer') => {
      void performLogin(user, QUICK_CREDENTIALS[user], false)
    },
    [performLogin],
  )

  // --- Commands ---

  const handleChangeMode = useCallback(
    async (mode: ControlMode) => {
      setBusyAction('mode')
      try {
        const res = await sendModeCommand(mode)
        const { tone, detail } = summarizeCmdAck(res, `Mode ${mode}`)
        pushToast(tone, `Mode -> ${mode}`, detail)
      } catch (err) {
        pushToast('error', 'Mode Switch Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleApplySetpoint = useCallback(
    async (sp: number) => {
      setBusyAction('setpoint')
      try {
        const res = await sendSetpointCommand(sp)
        const { tone, detail } = summarizeCmdAck(res, `SP ${sp.toFixed(1)}%`)
        pushToast(tone, `SP ${sp.toFixed(1)}%`, detail)
      } catch (err) {
        pushToast('error', 'Setpoint Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleApplyThresholds = useCallback(
    async (thresholds: Partial<Thresholds>) => {
      setBusyAction('thresholds')
      try {
        const res = await sendThresholdsCommand(thresholds)
        const { tone, detail } = summarizeCmdAck(res, 'Limits updated')
        pushToast(tone, 'Limits Updated', detail)
      } catch (err) {
        pushToast('error', 'Limits Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleResetFaults = useCallback(async () => {
    setBusyAction('reset-fault')
    try {
      const res = await sendResetFaultCommand('Operator ACK & Reset')
      const { tone, detail } = summarizeCmdAck(res, 'Faults cleared')
      pushToast(tone, 'Fault Reset', detail)
    } catch (err) {
      pushToast('error', 'Fault Reset Failed', err instanceof Error ? err.message : 'Error')
    } finally {
      setBusyAction(null)
    }
  }, [pushToast])

  // --- Confirmation-Guarded Actions (Manual Pump, Manual Valve, E-STOP) ---

  const handleRequestPumpAction = useCallback(
    (action: 'START' | 'STOP', interlockSummary: string) => {
      setPendingConfirm({
        kind: 'PUMP',
        equipmentTag: 'P-101',
        equipmentName: 'Inlet Feed Pump',
        actionLabel: `MANUAL ${action}`,
        actionValue: action,
        severity: 'operator',
        description: `P-101 ${action} (PD12)`,
        interlockSummary,
        onConfirm: async () => {
          try {
            const res = await sendPumpCommand(action)
            const { tone, detail } = summarizeCmdAck(res, `P-101 ${action}`)
            pushToast(tone, `P-101 ${action}`, detail)
            setPendingConfirm(null)
          } catch (err) {
            pushToast('error', `P-101 ${action} Failed`, err instanceof Error ? err.message : 'Error')
            setPendingConfirm(null)
          }
        },
      })
    },
    [pushToast],
  )

  const handleRequestValveAction = useCallback(
    (action: 'OPEN' | 'CLOSE', interlockSummary: string) => {
      setPendingConfirm({
        kind: 'VALVE',
        equipmentTag: 'XV-101',
        equipmentName: 'Drain Control Valve',
        actionLabel: `MANUAL ${action}`,
        actionValue: action,
        severity: 'operator',
        description: `XV-101 ${action} (PD13)`,
        interlockSummary,
        onConfirm: async () => {
          try {
            const res = await sendValveCommand(action)
            const { tone, detail } = summarizeCmdAck(res, `XV-101 ${action}`)
            pushToast(tone, `XV-101 ${action}`, detail)
            setPendingConfirm(null)
          } catch (err) {
            pushToast('error', `XV-101 ${action} Failed`, err instanceof Error ? err.message : 'Error')
            setPendingConfirm(null)
          }
        },
      })
    },
    [pushToast],
  )

  const handleRequestEstop = useCallback(() => {
    setPendingConfirm({
      kind: 'ESTOP',
      equipmentTag: 'TK-101',
      equipmentName: 'Emergency Stop',
      actionLabel: 'ASSERT E-STOP (LATCH FAULT)',
      actionValue: 'ESTOP',
      severity: 'critical',
      description: 'De-energizes P-101, closes XV-101, latches ERR_ESTOP.',
      interlockSummary: 'IMMEDIATE SAFE STATE (ERR_ESTOP)',
      requiresReason: true,
      onConfirm: async (reason?: string) => {
        try {
          const res = await sendEstopCommand(reason ?? 'Operator E-STOP')
          const { tone, detail } = summarizeCmdAck(res, 'E-STOP latched')
          pushToast(tone === 'info' ? 'warning' : tone, 'E-STOP Asserted', detail)
          setPendingConfirm(null)
        } catch (err) {
          pushToast('error', 'E-STOP Failed', err instanceof Error ? err.message : 'Error')
          setPendingConfirm(null)
        }
      },
    })
  }, [pushToast])

  const handleRequestOtaConfirmation = useCallback((confirm: PendingConfirmation) => {
    setPendingConfirm({
      ...confirm,
      onConfirm: async (reason?: string) => {
        try {
          await confirm.onConfirm(reason)
        } finally {
          setPendingConfirm(null)
        }
      },
    })
  }, [])

  // --- ISA-18.2 Alarm Lifecycle Actions ---

  const handleAckAlarm = useCallback(
    async (alarmId: number) => {
      setBusyAction(`ack-${alarmId}`)
      try {
        await ackAlarm(alarmId)
        pushToast('info', 'Alarm ACK', `Alarm #${alarmId}`)
      } catch (err) {
        pushToast('error', 'ACK Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleShelveAlarm = useCallback(
    async (alarmId: number, durationMinutes: number, reason: string) => {
      setBusyAction(`shelve-${alarmId}`)
      try {
        await shelveAlarm(alarmId, durationMinutes, reason)
        pushToast('info', 'Alarm Shelved', `#${alarmId} (${durationMinutes}m)`)
      } catch (err) {
        pushToast('error', 'Shelve Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleUnshelveAlarm = useCallback(
    async (alarmId: number) => {
      setBusyAction(`unshelve-${alarmId}`)
      try {
        await unshelveAlarm(alarmId)
        pushToast('info', 'Alarm Unshelved', `Alarm #${alarmId}`)
      } catch (err) {
        pushToast('error', 'Unshelve Failed', err instanceof Error ? err.message : 'Error')
      } finally {
        setBusyAction(null)
      }
    },
    [pushToast],
  )

  const handleSelectEquipment = useCallback((tag: EquipmentTag) => {
    setSelectedEquipment((prev) => (prev === tag ? null : tag))
  }, [])

  const unackCount = stream.alarms.filter((a) => {
    const s = a.state.toUpperCase()
    return s === 'UNACK_ACTIVE' || s === 'UNACK_CLEARED'
  }).length

  return (
    <div className="hmi-shell">
      <TopHeader
        telemetry={stream.telemetry}
        historian={stream.historian}
        otaStatus={otaStatus}
        streamStatus={stream.status}
        frameRateHz={stream.frameRateHz}
        session={session}
        authBusy={authBusy}
        onQuickRoleSwitch={handleQuickRoleSwitch}
        onOpenLoginModal={() => {
          setLoginError(null)
          setLoginModalOpen(true)
        }}
        onOpenFaultDrawer={() => setFaultDrawerOpen(true)}
        onNavigateDiagnostics={openDiagnosticsTab}
        onRequestEstop={handleRequestEstop}
      />

      <AlarmBanner
        alarms={stream.alarms}
        telemetry={stream.telemetry}
        session={session}
        busyAction={busyAction}
        onAckAlarm={(id) => void handleAckAlarm(id)}
        onShelveAlarm={(id, mins, reason) => void handleShelveAlarm(id, mins, reason)}
        onResetFaults={() => void handleResetFaults()}
        onNavigateAlarmsTab={() => setActiveTab('alarms')}
      />

      {stream.status !== 'CONNECTED' && (
        <div id="ws-connection-banner" className="connection-banner" role="status">
          <span className="mono">
            {stream.status === 'CONNECTING'
              ? 'CONNECTING TO /ws/telemetry...'
              : `RECONNECTING (#${stream.reconnectAttempt})...`}
          </span>
        </div>
      )}

      <nav className="nav-bar" aria-label="HMI Navigation">
        <div className="nav-tabs" role="tablist">
          <button
            id="nav-tab-pid"
            type="button"
            role="tab"
            aria-selected={activeTab === 'pid'}
            className={`nav-tab ${activeTab === 'pid' ? 'nav-tab--active' : ''}`}
            onClick={() => setActiveTab('pid')}
          >
            Process
          </button>

          <button
            id="nav-tab-historian"
            type="button"
            role="tab"
            aria-selected={activeTab === 'historian'}
            className={`nav-tab ${activeTab === 'historian' ? 'nav-tab--active' : ''}`}
            onClick={() => setActiveTab('historian')}
          >
            Trends
          </button>

          <button
            id="nav-tab-alarms"
            type="button"
            role="tab"
            aria-selected={activeTab === 'alarms'}
            className={`nav-tab ${activeTab === 'alarms' ? 'nav-tab--active' : ''}`}
            onClick={() => setActiveTab('alarms')}
          >
            <span>Alarms</span>
            {unackCount > 0 && <span className="nav-tab-badge mono">{unackCount}</span>}
          </button>

          <button
            id="nav-tab-diagnostics"
            type="button"
            role="tab"
            aria-selected={activeTab === 'diagnostics'}
            className={`nav-tab ${activeTab === 'diagnostics' ? 'nav-tab--active' : ''}`}
            onClick={openDiagnosticsTab}
          >
            MCU
          </button>
        </div>
      </nav>

      <main className="hmi-main">
        {activeTab === 'pid' && (
          <div
            className={`pid-workspace ${
              selectedEquipment ? 'pid-workspace--with-faceplate' : ''
            }`}
          >
            <div className="pid-stage-wrap">
              <PidSchematic
                telemetry={stream.telemetry}
                liveSamples={stream.liveSamples}
                selectedEquipment={selectedEquipment}
                session={session}
                busyAction={busyAction}
                onSelectEquipment={handleSelectEquipment}
                onChangeMode={(mode) => void handleChangeMode(mode)}
                onApplySetpoint={(sp) => void handleApplySetpoint(sp)}
                onApplyThresholds={(th) => void handleApplyThresholds(th)}
              />

              <HardwareBenchPanel
                telemetry={stream.telemetry}
                session={session}
                busyAction={busyAction}
                onChangeMode={(mode) => void handleChangeMode(mode)}
                onSelectEquipment={handleSelectEquipment}
                onRequestPumpAction={handleRequestPumpAction}
                onRequestValveAction={handleRequestValveAction}
                onOpenFaultDrawer={() => setFaultDrawerOpen(true)}
              />
            </div>

            {selectedEquipment && (
              <EquipmentFaceplate
                equipment={selectedEquipment}
                telemetry={stream.telemetry}
                session={session}
                busyAction={busyAction}
                onClose={() => setSelectedEquipment(null)}
                onChangeMode={(mode) => void handleChangeMode(mode)}
                onRequestPumpAction={handleRequestPumpAction}
                onRequestValveAction={handleRequestValveAction}
              />
            )}
          </div>
        )}

        {activeTab === 'historian' && (
          <HistorianTab
            telemetry={stream.telemetry}
            historian={stream.historian}
            liveSamples={stream.liveSamples}
            onNotify={pushToast}
          />
        )}

        {activeTab === 'alarms' && (
          <AlarmsAuditTab
            wsAlarms={stream.alarms}
            session={session}
            busyAction={busyAction}
            onAckAlarm={handleAckAlarm}
            onShelveAlarm={handleShelveAlarm}
            onUnshelveAlarm={handleUnshelveAlarm}
          />
        )}

        {activeTab === 'diagnostics' && (
          <DiagnosticsTab
            telemetry={stream.telemetry}
            glassLatencyMs={stream.glassLatencyMs}
            frameRateHz={stream.frameRateHz}
            session={session}
            otaStatus={otaStatus}
            otaPollingFast={otaPollingFast}
            onRefreshOta={refreshOtaStatus}
            onTriggerFastPoll={triggerFastOtaPoll}
            onRequestOtaConfirmation={handleRequestOtaConfirmation}
            onNotify={pushToast}
          />
        )}
      </main>

      <ConfirmationModal
        pending={pendingConfirm}
        telemetry={stream.telemetry}
        session={session}
        onCancel={() => setPendingConfirm(null)}
      />

      <LoginModal
        open={loginModalOpen}
        session={session}
        errorMessage={loginError}
        busy={authBusy}
        onClose={() => setLoginModalOpen(false)}
        onSubmitLogin={(u, p) => performLogin(u, p, false)}
      />

      <FaultInjectorDrawer
        open={faultDrawerOpen}
        injectedFaults={stream.telemetry?.injected_faults ?? null}
        session={session}
        onClose={() => setFaultDrawerOpen(false)}
        onNotify={pushToast}
      />

      <footer
        style={{
          padding: '4px 10px',
          borderTop: '1px solid #808080',
          boxShadow: 'inset 0 1px 0 #ffffff',
          backgroundColor: 'var(--win-face)',
          fontSize: 11,
          color: '#222222',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 10,
          flexWrap: 'wrap',
        }}
      >
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
          🔻 Bu proje Mohamed Abdou tarafından geliştirilmiştir.
          <svg
            width="16"
            height="11"
            viewBox="0 0 16 11"
            aria-label="Pyramid"
            style={{ display: 'inline-block', verticalAlign: 'middle' }}
          >
            <polygon points="8,0.5 0.5,10.5 8,10.5" fill="#e0b050" stroke="#5a4318" strokeWidth="0.6" />
            <polygon points="8,0.5 15.5,10.5 8,10.5" fill="#b8862e" stroke="#5a4318" strokeWidth="0.6" />
          </svg>
        </span>
        <span>|</span>
        <a
          href="https://www.linkedin.com/in/contact-mohamed-abdou/"
          target="_blank"
          rel="noopener noreferrer"
          style={{ color: '#0000cc', fontWeight: 700 }}
        >
          LinkedIn
        </a>
        <span>|</span>
        <a
          href="https://github.com/MoAb-01"
          target="_blank"
          rel="noopener noreferrer"
          style={{ color: '#0000cc', fontWeight: 700 }}
        >
          GitHub
        </a>
        {IS_STANDALONE && (
          <>
            <span>|</span>
            <span
              className="mono"
              style={{
                backgroundColor: '#ffffcc',
                border: '1px solid #808080',
                padding: '0px 5px',
                fontWeight: 700,
                color: '#333300',
              }}
            >
              WEB PREVIEW (Browser SIL) — Full STM32F407VG + Renode stack on{' '}
              <a
                href="https://github.com/MoAb-01/Industry_Tank_Scada_Simulator"
                target="_blank"
                rel="noopener noreferrer"
                style={{ color: '#0000cc' }}
              >
                GitHub
              </a>
            </span>
          </>
        )}
      </footer>
    </div>
  )
}

export default App
