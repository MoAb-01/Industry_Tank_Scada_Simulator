import { useMemo, useState } from 'react'
import type { AlarmRecord, AuthSession, TelemetryData } from '../types/scada'
import { formatUtcTimeShort } from '../types/scada'
import { AlarmPriorityBadge, AlarmStateTag } from './AlarmBadges'

interface AlarmBannerProps {
  alarms: AlarmRecord[]
  telemetry: TelemetryData | null
  session: AuthSession | null
  busyAction: string | null
  onAckAlarm: (alarmId: number) => void
  onShelveAlarm: (alarmId: number, minutes: number, reason: string) => void
  onResetFaults: () => void
  onNavigateAlarmsTab: () => void
}

function priorityRank(priority: string): number {
  const p = priority.toUpperCase()
  if (p === 'CRITICAL' || p === 'CRIT') return 0
  if (p === 'HIGH') return 1
  if (p === 'MEDIUM' || p === 'MED') return 2
  return 3
}

function stateRank(state: string): number {
  const s = state.toUpperCase()
  if (s === 'UNACK_ACTIVE') return 0
  if (s === 'ACK_ACTIVE') return 1
  if (s === 'UNACK_CLEARED') return 2
  if (s === 'SHELVED') return 3
  return 4
}

export function AlarmBanner({
  alarms,
  telemetry,
  session,
  busyAction,
  onAckAlarm,
  onShelveAlarm,
  onResetFaults,
  onNavigateAlarmsTab,
}: AlarmBannerProps) {
  const [expanded, setExpanded] = useState(false)

  const canOperate = session !== null && session.role !== 'VIEWER'
  const isFaultLatched =
    telemetry?.fsm_state === 'FAULT_LATCHED' || (telemetry?.latched_faults?.length ?? 0) > 0

  const { unackCount, activeCount, shelvedCount, bannerAlarms, highestSeverity } = useMemo(() => {
    let unack = 0
    let active = 0
    let shelved = 0
    const visible: AlarmRecord[] = []

    for (const a of alarms) {
      const st = a.state.toUpperCase()
      if (st === 'UNACK_ACTIVE' || st === 'UNACK_CLEARED') unack += 1
      if (st === 'UNACK_ACTIVE' || st === 'ACK_ACTIVE') active += 1
      if (st === 'SHELVED') shelved += 1
      if (st === 'UNACK_ACTIVE' || st === 'ACK_ACTIVE' || st === 'UNACK_CLEARED') {
        visible.push(a)
      }
    }

    visible.sort((a, b) => {
      const pr = priorityRank(a.priority) - priorityRank(b.priority)
      if (pr !== 0) return pr
      const sr = stateRank(a.state) - stateRank(b.state)
      if (sr !== 0) return sr
      return Date.parse(b.raised_at || '') - Date.parse(a.raised_at || '')
    })

    let severity: 'normal' | 'warn' | 'crit' = 'normal'
    if (isFaultLatched || visible.some((a) => priorityRank(a.priority) === 0)) {
      severity = 'crit'
    } else if (visible.length > 0) {
      severity = 'warn'
    }

    return {
      unackCount: unack,
      activeCount: active,
      shelvedCount: shelved,
      bannerAlarms: visible,
      highestSeverity: severity,
    }
  }, [alarms, isFaultLatched])

  const isQuiet = bannerAlarms.length === 0 && !isFaultLatched

  if (isQuiet) {
    return (
      <section
        id="isa182-alarm-banner"
        aria-label="Alarm Summary"
        className="alarm-banner alarm-banner--quiet"
      >
        <div className="alarm-quiet-left">
          <span id="alarm-banner-normal-msg" className="alarm-quiet-label mono">
            ALARMS: 0
          </span>
        </div>

        <button
          id="btn-banner-open-alarms"
          type="button"
          className="alarm-quiet-counts mono"
          onClick={onNavigateAlarmsTab}
          title="Open Alarms Log"
        >
          <span>
            UNACK <strong id="alarm-count-unack">{unackCount}</strong>
          </span>
          <span className="kv-sep">|</span>
          <span>
            ACT <strong id="alarm-count-active">{activeCount}</strong>
          </span>
          <span className="kv-sep">|</span>
          <span className={shelvedCount > 0 ? 'alarm-quiet-shelved' : undefined}>
            SHLV <strong id="alarm-count-shelved">{shelvedCount}</strong>
          </span>
        </button>
      </section>
    )
  }

  const shownAlarms = expanded ? bannerAlarms : bannerAlarms.slice(0, 3)

  return (
    <section
      id="isa182-alarm-banner"
      aria-label="Active Alarms"
      className={`alarm-banner ${
        highestSeverity === 'crit'
          ? 'alarm-banner--crit'
          : highestSeverity === 'warn'
            ? 'alarm-banner--warn'
            : ''
      }`}
    >
      <div className="alarm-counters">
        <button
          id="btn-banner-open-alarms"
          type="button"
          className={`alarm-counter-box ${unackCount > 0 ? 'alarm-counter-box--unack' : ''}`}
          onClick={onNavigateAlarmsTab}
          style={{ cursor: 'pointer' }}
          title="Open Alarms Log"
        >
          <span>UNACK</span>
          <span className="alarm-counter-val" id="alarm-count-unack">
            {unackCount}
          </span>
        </button>
        <div
          className={`alarm-counter-box ${activeCount > 0 ? 'alarm-counter-box--active' : ''}`}
          title="Active Alarms"
        >
          <span>ACT</span>
          <span className="alarm-counter-val" id="alarm-count-active">
            {activeCount}
          </span>
        </div>
        <div
          className={`alarm-counter-box ${shelvedCount > 0 ? 'alarm-counter-box--shelved' : ''}`}
          title="Shelved Alarms"
        >
          <span>SHLV</span>
          <span className="alarm-counter-val" id="alarm-count-shelved">
            {shelvedCount}
          </span>
        </div>
      </div>

      <div className="alarm-list-strip">
        {bannerAlarms.length === 0 ? (
          <div className="alarm-row alarm-row--ack-crit" id="alarm-banner-normal-msg">
            <span className="mono" style={{ fontWeight: 700, color: 'var(--isa-red)' }}>
              FAULT LATCHED: {(telemetry?.latched_faults ?? []).join(', ') || 'MCU FAULT'}
            </span>
          </div>
        ) : (
          <>
            {shownAlarms.map((alarm) => {
              const st = alarm.state.toUpperCase()
              const isCrit = priorityRank(alarm.priority) === 0
              const isUnack = st === 'UNACK_ACTIVE' || st === 'UNACK_CLEARED'
              let rowCls = 'alarm-row'
              if (isUnack && isCrit) rowCls += ' alarm-row--unack-crit'
              else if (isUnack) rowCls += ' alarm-row--unack-high'
              else if (isCrit) rowCls += ' alarm-row--ack-crit'
              else rowCls += ' alarm-row--ack-high'

              return (
                <div key={alarm.id} className={rowCls} data-alarm-code={alarm.code}>
                  <div className="alarm-row-left">
                    <AlarmPriorityBadge priority={alarm.priority} />
                    <span className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                      {formatUtcTimeShort(alarm.raised_at)}
                    </span>
                    <AlarmStateTag state={alarm.state} />
                    <span className="alarm-code-text">{alarm.code}</span>
                    <span className="alarm-msg-text" title={alarm.message}>
                      {alarm.message}
                    </span>
                  </div>
                  <div className="alarm-row-actions">
                    {isUnack && (
                      <button
                        id={`btn-banner-ack-${alarm.id}`}
                        type="button"
                        className="btn btn-sm btn-outline-blue"
                        disabled={!canOperate || busyAction === `ack-${alarm.id}`}
                        onClick={() => onAckAlarm(alarm.id)}
                      >
                        ACK
                      </button>
                    )}
                    {st !== 'SHELVED' && st !== 'CLEARED' && (
                      <button
                        id={`btn-banner-shelve-${alarm.id}`}
                        type="button"
                        className="btn btn-sm"
                        disabled={!canOperate || busyAction === `shelve-${alarm.id}`}
                        onClick={() =>
                          onShelveAlarm(alarm.id, 15, 'Banner quick-shelve (15m)')
                        }
                        title="Shelve 15m"
                      >
                        SHLV 15m
                      </button>
                    )}
                  </div>
                </div>
              )
            })}
            {bannerAlarms.length > 3 && (
              <div>
                <button
                  id="btn-banner-expand-alarms"
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setExpanded((prev) => !prev)}
                >
                  {expanded ? 'COLLAPSE' : `+${bannerAlarms.length - 3} MORE`}
                </button>
              </div>
            )}
          </>
        )}
      </div>

      {isFaultLatched && (
        <div className="alarm-banner-right">
          <button
            id="btn-banner-reset-controller"
            type="button"
            className="btn btn-sm btn-danger"
            disabled={!canOperate || busyAction === 'reset-fault'}
            onClick={onResetFaults}
            title="Clear latched MCU faults (CMD_ACK_AND_RESET)"
          >
            {busyAction === 'reset-fault' ? 'RESETTING...' : 'ACK & RESET'}
          </button>
        </div>
      )}
    </section>
  )
}
