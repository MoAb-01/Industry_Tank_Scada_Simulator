import { IS_STANDALONE, standaloneEngine } from '../sim/standaloneEngine'
import type {
  AlarmRecord,
  AuditLogEntry,
  AuthSession,
  CommandResponse,
  ControlMode,
  DiagnosticsEndpointResponse,
  HistorianStatus,
  InjectedFaultsData,
  OtaAbortResponse,
  OtaFlashReleaseResponse,
  OtaStatusResponse,
  OtaUploadResponse,
  Thresholds,
  TrendPoint,
  UserRole,
} from '../types/scada'

let authToken: string | null = null

export function setAuthToken(token: string | null): void {
  authToken = token
}

export function getAuthToken(): string | null {
  return authToken
}

export class ApiError extends Error {
  status: number
  payload: unknown

  constructor(message: string, status: number, payload?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
  }
}

async function apiFetch<T>(
  path: string,
  init: RequestInit & { requireAuth?: boolean } = {},
): Promise<T> {
  const { requireAuth, ...fetchInit } = init
  const method = (fetchInit.method ?? 'GET').toUpperCase()
  const attachAuth = requireAuth ?? method !== 'GET'

  const headers = new Headers(fetchInit.headers)
  if (
    !headers.has('Content-Type') &&
    fetchInit.body !== undefined &&
    !(fetchInit.body instanceof FormData)
  ) {
    headers.set('Content-Type', 'application/json')
  }
  if (attachAuth && authToken && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${authToken}`)
  }

  const res = await fetch(path, {
    ...fetchInit,
    headers,
  })

  const contentType = res.headers.get('content-type') ?? ''
  let data: unknown = null
  if (contentType.includes('application/json')) {
    data = await res.json().catch(() => null)
  } else {
    const text = await res.text().catch(() => '')
    data = text
  }

  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    if (data && typeof data === 'object') {
      const obj = data as Record<string, unknown>
      if (typeof obj.detail === 'string') detail = obj.detail
      else if (typeof obj.message === 'string') detail = obj.message
      else if (typeof obj.ack_status_name === 'string') detail = obj.ack_status_name
    } else if (typeof data === 'string' && data.trim()) {
      detail = data.trim()
    }
    throw new ApiError(detail, res.status, data)
  }

  return data as T
}

function normalizeRole(raw: unknown): UserRole {
  const upper = String(raw ?? 'VIEWER').toUpperCase()
  if (upper === 'OPERATOR' || upper === 'ENGINEER' || upper === 'VIEWER') {
    return upper
  }
  return 'VIEWER'
}

export async function login(username: string, password: string): Promise<AuthSession> {
  if (IS_STANDALONE) {
    const session = standaloneEngine.login(username)
    setAuthToken(session.access_token)
    return session
  }
  const res = await apiFetch<{
    access_token: string
    token_type?: string
    username?: string
    role?: string
  }>('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify({ username, password }),
  })
  const session: AuthSession = {
    access_token: res.access_token,
    token_type: res.token_type ?? 'bearer',
    username: res.username ?? username,
    role: normalizeRole(res.role),
  }
  setAuthToken(session.access_token)
  return session
}

// --- Commands ---

export function sendModeCommand(mode: ControlMode): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setMode(mode))
  return apiFetch<CommandResponse>('/api/commands/mode', {
    method: 'POST',
    body: JSON.stringify({ mode }),
  })
}

export function sendPumpCommand(action: 'START' | 'STOP'): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setPumpCommand(action))
  return apiFetch<CommandResponse>('/api/commands/pump', {
    method: 'POST',
    body: JSON.stringify({ action, confirmed: true }),
  })
}

export function sendValveCommand(action: 'OPEN' | 'CLOSE'): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setValveCommand(action))
  return apiFetch<CommandResponse>('/api/commands/valve', {
    method: 'POST',
    body: JSON.stringify({ action, confirmed: true }),
  })
}

export function sendSetpointCommand(setpoint_pct: number): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setSetpoint(setpoint_pct))
  return apiFetch<CommandResponse>('/api/commands/setpoint', {
    method: 'POST',
    body: JSON.stringify({ setpoint_pct }),
  })
}

export function sendThresholdsCommand(thresholds: Partial<Thresholds>): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setThresholds(thresholds))
  return apiFetch<CommandResponse>('/api/commands/thresholds', {
    method: 'POST',
    body: JSON.stringify(thresholds),
  })
}

export function sendResetFaultCommand(reason = 'Operator alarm acknowledgement & reset'): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.resetFaults(reason))
  return apiFetch<CommandResponse>('/api/commands/reset-fault', {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })
}

export function sendEstopCommand(reason = 'Operator Emergency Stop asserted from HMI'): Promise<CommandResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.assertEstop(reason))
  return apiFetch<CommandResponse>('/api/commands/estop', {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })
}

// --- Alarms (ISA-18.2) ---

export async function fetchAlarms(): Promise<AlarmRecord[]> {
  if (IS_STANDALONE) return standaloneEngine.getAlarms()
  const data = await apiFetch<unknown>('/api/alarms')
  if (Array.isArray(data)) return data as AlarmRecord[]
  if (data && typeof data === 'object') {
    const obj = data as Record<string, unknown>
    if (Array.isArray(obj.alarms)) return obj.alarms as AlarmRecord[]
    if (Array.isArray(obj.items)) return obj.items as AlarmRecord[]
  }
  return []
}

export function ackAlarm(id: number, note = 'Acknowledged by HMI operator'): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.ackAlarm(id))
  return apiFetch(`/api/alarms/${id}/ack`, {
    method: 'POST',
    body: JSON.stringify({ note }),
  })
}

export function shelveAlarm(id: number, duration_minutes: number, reason: string): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.shelveAlarm(id, duration_minutes, reason))
  return apiFetch(`/api/alarms/${id}/shelve`, {
    method: 'POST',
    body: JSON.stringify({ duration_minutes, reason }),
  })
}

export function unshelveAlarm(id: number): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.unshelveAlarm(id))
  return apiFetch(`/api/alarms/${id}/unshelve`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
}

// --- Historian & Audit ---

export async function fetchHistorianTrends(windowSeconds: number, maxPoints = 600): Promise<TrendPoint[]> {
  if (IS_STANDALONE) return standaloneEngine.getHistorianTrends(windowSeconds, maxPoints)
  const data = await apiFetch<unknown>(
    `/api/historian/trends?window_s=${encodeURIComponent(windowSeconds)}&max_points=${encodeURIComponent(maxPoints)}`,
  )
  let rawList: unknown[] = []
  if (Array.isArray(data)) {
    rawList = data
  } else if (data && typeof data === 'object') {
    const obj = data as Record<string, unknown>
    if (Array.isArray(obj.points)) rawList = obj.points
    else if (Array.isArray(obj.data)) rawList = obj.data
    else if (Array.isArray(obj.rows)) rawList = obj.rows
    else if (Array.isArray(obj.samples)) rawList = obj.samples
  }

  return rawList
    .map((item): TrendPoint | null => {
      if (!item || typeof item !== 'object') return null
      const r = item as Record<string, unknown>
      const tsStr = String(
        r.recorded_at ?? r.timestamp_utc ?? r.ts ?? r.time ?? r.created_at ?? '',
      )
      const parsedMs =
        typeof r.ts_ms === 'number'
          ? r.ts_ms
          : tsStr
            ? Date.parse(tsStr)
            : Number.NaN
      if (Number.isNaN(parsedMs)) return null
      return {
        timestamp_utc: tsStr || new Date(parsedMs).toISOString(),
        ts_ms: parsedMs,
        level_pct: Number(r.level_pct ?? r.filtered_level_pct ?? 0),
        setpoint_pct: Number(r.setpoint_pct ?? 60),
        inflow_lps: Number(r.inflow_lps ?? r.pump_actual_flow_lps ?? 0),
        outflow_lps: Number(r.outflow_lps ?? 0),
        pressure_kpa: Number(r.pressure_kpa ?? 0),
        pump_cmd: Boolean(r.pump_cmd ?? false),
        valve_cmd: Boolean(r.valve_cmd ?? false),
        fsm_state: typeof r.fsm_state === 'string' ? r.fsm_state : undefined,
      }
    })
    .filter((pt): pt is TrendPoint => pt !== null)
    .sort((a, b) => a.ts_ms - b.ts_ms)
}

export async function downloadHistorianCsv(windowSeconds: number): Promise<void> {
  if (IS_STANDALONE) {
    const csv = standaloneEngine.buildHistorianCsv(windowSeconds)
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
    const objectUrl = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = objectUrl
    const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
    link.download = `tk101_historian_${windowSeconds}s_${stamp}Z.csv`
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(objectUrl)
    return
  }
  const url = `/api/historian/export.csv?window_s=${encodeURIComponent(windowSeconds)}`
  const headers = new Headers()
  if (authToken) {
    headers.set('Authorization', `Bearer ${authToken}`)
  }
  const res = await fetch(url, { headers })
  if (!res.ok) {
    throw new ApiError(`CSV export failed (HTTP ${res.status})`, res.status)
  }
  const blob = await res.blob()
  const objectUrl = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = objectUrl
  const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
  link.download = `tk101_historian_${windowSeconds}s_${stamp}Z.csv`
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(objectUrl)
}

export function fetchHistorianStatus(): Promise<HistorianStatus> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.getHistorianStatus())
  return apiFetch<HistorianStatus>('/api/historian/status')
}

export async function fetchAuditLog(limit = 100): Promise<AuditLogEntry[]> {
  if (IS_STANDALONE) return standaloneEngine.getAuditLog(limit)
  const data = await apiFetch<unknown>(`/api/audit?limit=${encodeURIComponent(limit)}`)
  let rawList: unknown[] = []
  if (Array.isArray(data)) {
    rawList = data
  } else if (data && typeof data === 'object') {
    const obj = data as Record<string, unknown>
    if (Array.isArray(obj.entries)) rawList = obj.entries
    else if (Array.isArray(obj.items)) rawList = obj.items
    else if (Array.isArray(obj.logs)) rawList = obj.logs
    else if (Array.isArray(obj.audit)) rawList = obj.audit
  }

  return rawList
    .map((item, idx): AuditLogEntry | null => {
      if (!item || typeof item !== 'object') return null
      const r = item as Record<string, unknown>
      const rawDetails = r.details ?? r.payload ?? r.parameters ?? ''
      const detailsStr =
        typeof rawDetails === 'string'
          ? rawDetails
          : rawDetails
            ? JSON.stringify(rawDetails)
            : '—'
      return {
        id: Number(r.id ?? idx + 1),
        timestamp_utc: String(r.timestamp_utc ?? r.created_at ?? r.ts ?? ''),
        username: String(r.username ?? r.actor ?? r.user ?? 'system'),
        role: String(r.role ?? r.user_role ?? '—'),
        action: String(r.action ?? r.command ?? r.event_type ?? '—'),
        target: String(r.target ?? r.equipment ?? r.resource ?? 'TK-101'),
        details: detailsStr,
        result: String(r.result ?? r.ack_status_name ?? r.status ?? 'OK'),
      }
    })
    .filter((entry): entry is AuditLogEntry => entry !== null)
}

// --- Diagnostics & SIL Fault Proxy ---

export function fetchDiagnostics(): Promise<DiagnosticsEndpointResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.getDiagnostics())
  return apiFetch<DiagnosticsEndpointResponse>('/api/diagnostics')
}

export function fetchSilFaults(): Promise<InjectedFaultsData> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.getSilFaults())
  return apiFetch<InjectedFaultsData>('/api/sil/faults')
}

export function setFaultDrySupply(enabled: boolean): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setFaultDrySupply(enabled))
  return apiFetch('/api/sil/faults/dry-supply', {
    method: 'POST',
    body: JSON.stringify({ enabled }),
  })
}

export function setFaultPipeBurst(rate_lps: number): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setFaultPipeBurst(rate_lps))
  return apiFetch('/api/sil/faults/pipe-burst', {
    method: 'POST',
    body: JSON.stringify({ rate_lps }),
  })
}

export function setFaultSensorFreeze(enabled: boolean): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setFaultSensorFreeze(enabled))
  return apiFetch('/api/sil/faults/sensor-freeze', {
    method: 'POST',
    body: JSON.stringify({ enabled }),
  })
}

export function setFaultSensorSpike(payload: {
  enabled: boolean
  magnitude_pct?: number
  duration_ms?: number
  persistent?: boolean
}): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.setFaultSensorSpike(payload))
  return apiFetch('/api/sil/faults/sensor-spike', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function setFaultUartCorruption(drop_rate: number, bit_flip_rate: number): Promise<unknown> {
  if (IS_STANDALONE) {
    return Promise.resolve(standaloneEngine.setFaultUartCorruption(drop_rate, bit_flip_rate))
  }
  return apiFetch('/api/sil/faults/uart-corruption', {
    method: 'POST',
    body: JSON.stringify({ drop_rate, bit_flip_rate }),
  })
}

export function clearAllSilFaults(): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.clearAllSilFaults())
  return apiFetch('/api/sil/faults/clear', {
    method: 'POST',
    body: JSON.stringify({}),
  })
}

export function resetSilPlant(initial_level_pct?: number): Promise<unknown> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.resetPlant(initial_level_pct))
  return apiFetch('/api/sil/reset-plant', {
    method: 'POST',
    body: JSON.stringify(
      initial_level_pct === undefined ? {} : { initial_level_pct },
    ),
  })
}

// --- Remote / Wireless OTA Firmware Update Manager ---

export function fetchOtaStatus(): Promise<OtaStatusResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.getOtaStatus())
  return apiFetch<OtaStatusResponse>('/api/ota/status')
}

export function flashOtaRelease(payload: {
  release_name: string
  confirmed: true
  apply_now: boolean
}): Promise<OtaFlashReleaseResponse> {
  if (IS_STANDALONE) {
    try {
      return Promise.resolve(standaloneEngine.flashOtaRelease(payload))
    } catch (err) {
      return Promise.reject(
        new ApiError(err instanceof Error ? err.message : 'OTA blocked', 409),
      )
    }
  }
  return apiFetch<OtaFlashReleaseResponse>('/api/ota/flash-release', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function uploadOtaFirmware(payload: {
  file: File
  version: string
  apply_now: boolean
  confirmed: true
}): Promise<OtaUploadResponse> {
  if (IS_STANDALONE) {
    try {
      return Promise.resolve(standaloneEngine.uploadOtaFirmware(payload))
    } catch (err) {
      return Promise.reject(
        new ApiError(err instanceof Error ? err.message : 'OTA blocked', 409),
      )
    }
  }
  const form = new FormData()
  form.append('file', payload.file, payload.file.name)
  form.append('version', payload.version.trim())
  form.append('apply_now', payload.apply_now ? 'true' : 'false')
  form.append('confirmed', payload.confirmed ? 'true' : 'false')
  return apiFetch<OtaUploadResponse>('/api/ota/upload', {
    method: 'POST',
    body: form,
    requireAuth: true,
  })
}

export function abortOtaTransfer(): Promise<OtaAbortResponse> {
  if (IS_STANDALONE) return Promise.resolve(standaloneEngine.abortOta())
  return apiFetch<OtaAbortResponse>('/api/ota/abort', {
    method: 'POST',
    requireAuth: true,
  })
}

