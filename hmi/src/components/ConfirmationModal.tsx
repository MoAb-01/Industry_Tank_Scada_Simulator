import { useEffect, useState } from 'react'
import type { AuthSession, PendingConfirmation, TelemetryData } from '../types/scada'

interface ConfirmationModalProps {
  pending: PendingConfirmation | null
  telemetry: TelemetryData | null
  session: AuthSession | null
  onCancel: () => void
}

export function ConfirmationModal({
  pending,
  telemetry,
  session,
  onCancel,
}: ConfirmationModalProps) {
  if (!pending) return null
  return (
    <ConfirmationDialogInner
      key={`${pending.kind}-${pending.equipmentTag}-${pending.actionValue}`}
      pending={pending}
      telemetry={telemetry}
      session={session}
      onCancel={onCancel}
    />
  )
}

function ConfirmationDialogInner({
  pending,
  telemetry,
  session,
  onCancel,
}: {
  pending: PendingConfirmation
  telemetry: TelemetryData | null
  session: AuthSession | null
  onCancel: () => void
}) {
  const [submitting, setSubmitting] = useState(false)
  const [reason, setReason] = useState('')

  useEffect(() => {
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) {
        onCancel()
      }
    }
    window.addEventListener('keydown', handleKey)
    return () => window.removeEventListener('keydown', handleKey)
  }, [submitting, onCancel])

  const isCritical = pending.severity === 'critical'

  const handleConfirm = async () => {
    setSubmitting(true)
    try {
      await pending.onConfirm(reason.trim() || undefined)
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      id="safety-confirmation-modal"
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="confirm-modal-title"
    >
      <div className="modal-dialog">
        <div
          className={`modal-header ${
            isCritical ? 'modal-header--critical' : 'modal-header--operator'
          }`}
        >
          <h2 id="confirm-modal-title" className="modal-title">
            {isCritical ? 'CONFIRM E-STOP' : 'CONFIRM ACTION'}
          </h2>
          <span className="mono" style={{ fontSize: 11, fontWeight: 700 }}>
            {pending.equipmentTag}
          </span>
        </div>

        <div className="modal-body">
          <table className="modal-table">
            <tbody>
              <tr>
                <th>Target</th>
                <td className="mono" style={{ fontWeight: 700 }}>
                  {pending.equipmentTag} — {pending.equipmentName}
                </td>
              </tr>
              <tr>
                <th>Action</th>
                <td
                  className="mono"
                  style={{
                    fontWeight: 700,
                    color: isCritical ? 'var(--isa-red)' : 'var(--isa-blue)',
                  }}
                >
                  {pending.actionLabel}
                </td>
              </tr>
              <tr>
                <th>Level</th>
                <td className="mono">
                  {telemetry
                    ? `${telemetry.level_pct.toFixed(1)}% (${telemetry.volume_l.toFixed(0)} L)`
                    : '—'}
                </td>
              </tr>
              <tr>
                <th>Mode / FSM</th>
                <td className="mono">
                  {telemetry
                    ? `${telemetry.control_mode} / ${telemetry.fsm_state}`
                    : '—'}
                </td>
              </tr>
              <tr>
                <th>Interlock</th>
                <td className="mono">{pending.interlockSummary}</td>
              </tr>
              <tr>
                <th>Operator</th>
                <td className="mono">
                  {session ? `${session.username} [${session.role}]` : 'UNAUTH'}
                </td>
              </tr>
            </tbody>
          </table>

          {pending.requiresReason && (
            <label style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
              <span className="kv-label">Reason</span>
              <input
                id="input-confirm-reason"
                type="text"
                className="field-input field-input--text"
                placeholder="Audit reason (optional)"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                disabled={submitting}
              />
            </label>
          )}
        </div>

        <div className="modal-footer">
          <button
            id="btn-confirm-cancel"
            type="button"
            className="btn"
            onClick={onCancel}
            disabled={submitting}
          >
            Cancel
          </button>
          <button
            id="btn-confirm-execute"
            type="button"
            className={`btn ${isCritical ? 'btn-danger' : 'btn-primary'}`}
            onClick={handleConfirm}
            disabled={submitting}
          >
            {submitting ? 'Executing...' : 'Confirm'}
          </button>
        </div>
      </div>
    </div>
  )
}
