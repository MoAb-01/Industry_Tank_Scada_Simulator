import { useEffect, useRef, useState } from 'react'
import { IS_STANDALONE, standaloneEngine } from '../sim/standaloneEngine'
import type {
  AlarmRecord,
  HistorianStatus,
  LiveSample,
  StreamStatus,
  TelemetryData,
  WsTelemetryMessage,
} from '../types/scada'

const MAX_LIVE_SAMPLES = 600 // 60 seconds at 10 Hz

export interface ScadaStreamState {
  status: StreamStatus
  telemetry: TelemetryData | null
  alarms: AlarmRecord[]
  historian: HistorianStatus | null
  liveSamples: LiveSample[]
  glassLatencyMs: number | null
  frameRateHz: number
  lastMessageAtMs: number | null
  reconnectAttempt: number
}

export function useScadaStream(): ScadaStreamState {
  const [status, setStatus] = useState<StreamStatus>('CONNECTING')
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null)
  const [alarms, setAlarms] = useState<AlarmRecord[]>([])
  const [historian, setHistorian] = useState<HistorianStatus | null>(null)
  const [liveSamples, setLiveSamples] = useState<LiveSample[]>([])
  const [glassLatencyMs, setGlassLatencyMs] = useState<number | null>(null)
  const [frameRateHz, setFrameRateHz] = useState<number>(0)
  const [lastMessageAtMs, setLastMessageAtMs] = useState<number | null>(null)
  const [reconnectAttempt, setReconnectAttempt] = useState<number>(0)

  const frameTimestampsRef = useRef<number[]>([])
  const samplesRef = useRef<LiveSample[]>([])

  useEffect(() => {
    let active = true

    const handleParsedMessage = (parsed: WsTelemetryMessage) => {
      if (!active || !parsed || parsed.type !== 'telemetry') return
      const nowMs = Date.now()
      if (Array.isArray(parsed.alarms)) {
        setAlarms(parsed.alarms)
      }
      if (parsed.historian) {
        setHistorian(parsed.historian)
      }
      setLastMessageAtMs(nowMs)

      if (typeof parsed.server_ts_ms === 'number' && Number.isFinite(parsed.server_ts_ms)) {
        const rawLatency = nowMs - parsed.server_ts_ms
        setGlassLatencyMs(
          rawLatency >= 0 && rawLatency < 60000
            ? rawLatency
            : Math.max(0, Math.round(Math.abs(rawLatency) % 1000)),
        )
      }

      if (!parsed.telemetry) {
        return
      }

      setTelemetry(parsed.telemetry)

      // Compute rolling 2-second frame rate in Hz
      const stamps = frameTimestampsRef.current
      stamps.push(nowMs)
      const cutoff = nowMs - 2000
      while (stamps.length > 0 && stamps[0] < cutoff) {
        stamps.shift()
      }
      if (stamps.length >= 2) {
        const spanSec = Math.max(0.2, (stamps[stamps.length - 1] - stamps[0]) / 1000)
        setFrameRateHz((stamps.length - 1) / spanSec)
      }

      // Append to 60-second ring buffer for inline sparklines
      const t = parsed.telemetry
      const nextSample: LiveSample = {
        ts_ms: nowMs,
        timestamp_utc: t.timestamp_utc,
        level_pct: t.level_pct,
        raw_level_pct: t.raw_level_pct,
        setpoint_pct: t.setpoint_pct,
        inflow_lps: t.inflow_lps,
        outflow_lps: t.outflow_lps,
        pressure_kpa: t.pressure_kpa,
        dlevel_dt_lps: t.dlevel_dt_lps,
        pump_cmd: t.pump_cmd,
        valve_cmd: t.valve_cmd,
      }
      const nextBuf =
        samplesRef.current.length >= MAX_LIVE_SAMPLES
          ? [...samplesRef.current.slice(samplesRef.current.length - MAX_LIVE_SAMPLES + 1), nextSample]
          : [...samplesRef.current, nextSample]
      samplesRef.current = nextBuf
      setLiveSamples(nextBuf)
    }

    if (IS_STANDALONE) {
      setStatus('CONNECTED')
      setReconnectAttempt(0)
      const unsubscribe = standaloneEngine.subscribe(handleParsedMessage)
      return () => {
        active = false
        unsubscribe()
      }
    }

    let ws: WebSocket | null = null
    let retryTimer: number | null = null
    let attempt = 0

    const getWsUrl = () => {
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      return `${protocol}//${window.location.host}/ws/telemetry`
    }

    const scheduleReconnect = () => {
      if (!active) return
      attempt += 1
      setReconnectAttempt(attempt)
      setStatus('RECONNECTING')
      const delayMs = Math.min(3000, 500 * Math.pow(1.4, Math.min(attempt - 1, 5)))
      retryTimer = window.setTimeout(connect, delayMs)
    }

    const connect = () => {
      if (!active) return
      setStatus(attempt === 0 ? 'CONNECTING' : 'RECONNECTING')
      try {
        ws = new WebSocket(getWsUrl())
      } catch {
        scheduleReconnect()
        return
      }

      ws.onopen = () => {
        if (!active) return
        attempt = 0
        setReconnectAttempt(0)
        setStatus('CONNECTED')
      }

      ws.onmessage = (event) => {
        if (!active) return
        try {
          const parsed = JSON.parse(String(event.data)) as WsTelemetryMessage
          handleParsedMessage(parsed)
        } catch {
          // Ignore malformed keepalive frames
        }
      }

      ws.onerror = () => {
        if (!active) return
        ws?.close()
      }

      ws.onclose = () => {
        if (!active) return
        setFrameRateHz(0)
        scheduleReconnect()
      }
    }

    connect()

    return () => {
      active = false
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer)
      }
      if (ws) {
        ws.onopen = null
        ws.onmessage = null
        ws.onerror = null
        ws.onclose = null
        ws.close()
      }
    }
  }, [])

  return {
    status,
    telemetry,
    alarms,
    historian,
    liveSamples,
    glassLatencyMs,
    frameRateHz,
    lastMessageAtMs,
    reconnectAttempt,
  }
}
