import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import type { AuthSession } from '../types/scada'

interface LoginModalProps {
  open: boolean
  session: AuthSession | null
  errorMessage: string | null
  busy: boolean
  onClose: () => void
  onSubmitLogin: (username: string, password: string) => Promise<void>
}

export function LoginModal({
  open,
  session,
  errorMessage,
  busy,
  onClose,
  onSubmitLogin,
}: LoginModalProps) {
  const [username, setUsername] = useState(session?.username ?? 'operator')
  const [password, setPassword] = useState('scada123')

  useEffect(() => {
    if (!open) return
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        onClose()
      }
    }
    window.addEventListener('keydown', handleKey)
    return () => window.removeEventListener('keydown', handleKey)
  }, [open, busy, onClose])

  if (!open) return null

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    await onSubmitLogin(username.trim(), password)
  }

  const applyPreset = (u: string, p: string) => {
    setUsername(u)
    setPassword(p)
  }

  return (
    <div
      id="operator-login-modal"
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="login-modal-title"
    >
      <div className="modal-dialog modal-dialog--sm">
        <div className="modal-header">
          <h2 id="login-modal-title" className="modal-title">
            OPERATOR LOGIN
          </h2>
          <button
            id="btn-login-close"
            type="button"
            className="btn btn-sm"
            onClick={onClose}
            aria-label="Close"
          >
            X
          </button>
        </div>

        <form onSubmit={handleSubmit}>
          <div className="modal-body">
            <div className="toolbar-group">
              <span className="kv-label">Preset:</span>
              <button
                id="btn-preset-operator"
                type="button"
                className="btn btn-sm"
                onClick={() => applyPreset('operator', 'scada123')}
              >
                operator
              </button>
              <button
                id="btn-preset-engineer"
                type="button"
                className="btn btn-sm"
                onClick={() => applyPreset('engineer', 'eng123')}
              >
                engineer
              </button>
              <button
                id="btn-preset-viewer"
                type="button"
                className="btn btn-sm"
                onClick={() => applyPreset('viewer', 'view123')}
              >
                viewer
              </button>
            </div>

            <table className="modal-table">
              <tbody>
                <tr>
                  <th>
                    <label htmlFor="input-login-username">Username</label>
                  </th>
                  <td>
                    <input
                      id="input-login-username"
                      type="text"
                      className="field-input login-table-input"
                      value={username}
                      onChange={(e) => setUsername(e.target.value)}
                      required
                      autoComplete="username"
                    />
                  </td>
                </tr>
                <tr>
                  <th>
                    <label htmlFor="input-login-password">Password</label>
                  </th>
                  <td>
                    <input
                      id="input-login-password"
                      type="password"
                      className="field-input login-table-input"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      required
                      autoComplete="current-password"
                    />
                  </td>
                </tr>
              </tbody>
            </table>

            {errorMessage && (
              <div className="faceplate-notice faceplate-notice--crit">{errorMessage}</div>
            )}
          </div>

          <div className="modal-footer">
            <button
              id="btn-login-cancel"
              type="button"
              className="btn"
              onClick={onClose}
              disabled={busy}
            >
              Cancel
            </button>
            <button
              id="btn-login-submit"
              type="submit"
              className="btn btn-primary"
              disabled={busy}
            >
              {busy ? 'Signing in...' : 'Sign In'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
