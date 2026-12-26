import { useCallback, useEffect, useMemo, useState } from 'react'
import { fetchAlarms } from '../api/client'
import type { AlarmRecord, AuthSession } from '../types/scada'
import { formatUtcDateTime } from '../types/scada'
import { AlarmPriorityBadge, AlarmStateTag } from './AlarmBadges'

interface AlarmsAuditTabProps {
  wsAlarms: AlarmRecord[]
  session: AuthSession | null
  busyAction: string | null
  onAckAlarm: (alarmId: number) => Promise<void>
  onShelveAlarm: (alarmId: number, durationMinutes: number, reason: string) => Promise<void>
  onUnshelveAlarm: (alarmId: number) => Promise<void>
}

type AlarmFilter = 'ALL' | 'ACTIVE' | 'UNACK' | 'SHELVED' | 'CLEARED'

const ALARM_FILTERS: ReadonlyArray<{ id: AlarmFilter; label: string }> = [
  { id: 'ALL', label: 'All' },
  { id: 'ACTIVE', label: 'Active' },
  { id: 'UNACK', label: 'Unack' },
  { id: 'SHELVED', label: 'Shelved' },
  { id: 'CLEARED', label: 'Cleared' },
]

export function AlarmsAuditTab({
  wsAlarms,
  session,
  busyAction,
  onAckAlarm,
  onShelveAlarm,
  onUnshelveAlarm,
}: AlarmsAuditTabProps) {
  const [filter, setFilter] = useState<AlarmFilter>('ALL')
  const [allAlarms, setAllAlarms] = useState<AlarmRecord[]>(wsAlarms)
  const [loading, setLoading] = useState(false)

  const [shelveTargetId, setShelveTargetId] = useState<number | null>(null)
  const [shelveMinutes, setShelveMinutes] = useState<number>(15)
  const [shelveReason, setShelveReason] = useState<string>('Maintenance')

  const canOperate = session !== null && session.role !== 'VIEWER'

  const refreshData = useCallback(async () => {
    setLoading(true)
    try {
      const alarmRes = await fetchAlarms().catch(() => null)
      if (alarmRes) setAllAlarms(alarmRes)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    let active = true
    void fetchAlarms()
      .then((alarmRes) => {
        if (active && alarmRes) setAllAlarms(alarmRes)
      })
      .catch(() => undefined)
    return () => {
      active = false
    }
  }, [])

  const mergedAlarms = useMemo(() => {
    const byId = new Map<number, AlarmRecord>()
    for (const a of allAlarms) byId.set(a.id, a)
    for (const a of wsAlarms) byId.set(a.id, a)
    return Array.from(byId.values()).sort(
      (a, b) => Date.parse(b.raised_at || '') - Date.parse(a.raised_at || '') || b.id - a.id,
    )
  }, [allAlarms, wsAlarms])

  const filteredAlarms = useMemo(() => {
    return mergedAlarms.filter((a) => {
      const st = a.state.toUpperCase()
      if (filter === 'ALL') return true
      if (filter === 'ACTIVE') return st === 'UNACK_ACTIVE' || st === 'ACK_ACTIVE'
      if (filter === 'UNACK') return st === 'UNACK_ACTIVE' || st === 'UNACK_CLEARED'
      if (filter === 'SHELVED') return st === 'SHELVED'
      if (filter === 'CLEARED') return st === 'CLEARED' || st === 'UNACK_CLEARED'
      return true
    })
  }, [mergedAlarms, filter])

  const handleConfirmShelve = async (id: number) => {
    await onShelveAlarm(id, shelveMinutes, shelveReason.trim() || 'Shelved')
    setShelveTargetId(null)
    void refreshData()
  }

  return (
    <div className="panel">
        <div className="panel-header">
          <h2 className="panel-title">ALARMS</h2>

          <div className="toolbar-group">
            <div className="segmented-control" role="group" aria-label="Alarm State Filter">
              {ALARM_FILTERS.map((f) => (
                <button
                  key={f.id}
                  id={`btn-alarm-filter-${f.id.toLowerCase()}`}
                  type="button"
                  className={`segmented-btn ${filter === f.id ? 'segmented-btn--active' : ''}`}
                  onClick={() => setFilter(f.id)}
                >
                  {f.label}
                </button>
              ))}
            </div>
            <button
              id="btn-alarms-refresh"
              type="button"
              className="btn btn-sm"
              onClick={() => void refreshData()}
              disabled={loading}
            >
              {loading ? '...' : 'Refresh'}
            </button>
          </div>
        </div>

        <div className="panel-body">
          <div className="data-table-wrap">
            <table className="data-table" id="isa182-alarms-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Prio</th>
                  <th>State</th>
                  <th>Code</th>
                  <th>Message</th>
                  <th>Raised</th>
                  <th>Acked</th>
                  <th>Shelved</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {filteredAlarms.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="table-empty">
                      No alarms ({filter}).
                    </td>
                  </tr>
                ) : (
                  filteredAlarms.map((alarm) => {
                    const st = alarm.state.toUpperCase()
                    const isUnack = st === 'UNACK_ACTIVE' || st === 'UNACK_CLEARED'
                    const isShelved = st === 'SHELVED'
                    const canShelve = st !== 'SHELVED' && st !== 'CLEARED'

                    return (
                      <tr key={alarm.id}>
                        <td className="mono">{alarm.id}</td>
                        <td>
                          <AlarmPriorityBadge priority={alarm.priority} />
                        </td>
                        <td>
                          <AlarmStateTag state={alarm.state} />
                        </td>
                        <td className="mono" style={{ fontWeight: 700 }}>
                          {alarm.code}
                        </td>
                        <td>
                          <div>{alarm.message}</div>
                          {shelveTargetId === alarm.id && (
                            <div className="shelve-inline-form">
                              <select
                                id={`select-shelve-duration-${alarm.id}`}
                                className="field-input"
                                value={shelveMinutes}
                                onChange={(e) => setShelveMinutes(Number(e.target.value))}
                              >
                                <option value={5}>5m</option>
                                <option value={15}>15m</option>
                                <option value={30}>30m</option>
                                <option value={60}>60m</option>
                              </select>
                              <input
                                id={`input-shelve-reason-${alarm.id}`}
                                type="text"
                                className="field-input field-input--text"
                                style={{ flex: 1, minWidth: 140 }}
                                placeholder="Reason"
                                value={shelveReason}
                                onChange={(e) => setShelveReason(e.target.value)}
                              />
                              <button
                                id={`btn-confirm-shelve-${alarm.id}`}
                                type="button"
                                className="btn btn-sm btn-primary"
                                onClick={() => void handleConfirmShelve(alarm.id)}
                              >
                                OK
                              </button>
                              <button
                                type="button"
                                className="btn btn-sm"
                                onClick={() => setShelveTargetId(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          )}
                        </td>
                        <td className="mono" style={{ whiteSpace: 'nowrap' }}>
                          {formatUtcDateTime(alarm.raised_at)}
                        </td>
                        <td className="mono" style={{ whiteSpace: 'nowrap' }}>
                          {alarm.acked_by
                            ? `${alarm.acked_by} (${formatUtcDateTime(alarm.acked_at)})`
                            : '—'}
                        </td>
                        <td className="mono" style={{ whiteSpace: 'nowrap' }}>
                          {alarm.shelved_until ? formatUtcDateTime(alarm.shelved_until) : '—'}
                        </td>
                        <td style={{ whiteSpace: 'nowrap' }}>
                          <div className="toolbar-group">
                            {isUnack && (
                              <button
                                id={`btn-table-ack-${alarm.id}`}
                                type="button"
                                className="btn btn-sm btn-outline-blue"
                                disabled={!canOperate || busyAction === `ack-${alarm.id}`}
                                onClick={async () => {
                                  await onAckAlarm(alarm.id)
                                  void refreshData()
                                }}
                              >
                                ACK
                              </button>
                            )}
                            {canShelve && (
                              <button
                                id={`btn-table-shelve-${alarm.id}`}
                                type="button"
                                className="btn btn-sm"
                                disabled={!canOperate}
                                onClick={() =>
                                  setShelveTargetId((prev) =>
                                    prev === alarm.id ? null : alarm.id,
                                  )
                                }
                              >
                                Shelve
                              </button>
                            )}
                            {isShelved && (
                              <button
                                id={`btn-table-unshelve-${alarm.id}`}
                                type="button"
                                className="btn btn-sm btn-amber"
                                disabled={!canOperate || busyAction === `unshelve-${alarm.id}`}
                                onClick={async () => {
                                  await onUnshelveAlarm(alarm.id)
                                  void refreshData()
                                }}
                              >
                                Unshelve
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    )
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
  )
}
