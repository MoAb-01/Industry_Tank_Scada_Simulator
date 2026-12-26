import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import {
  downloadHistorianCsv,
  fetchHistorianTrends,
} from '../api/client'
import type {
  HistorianStatus,
  LiveSample,
  TelemetryData,
  TrendPoint,
} from '../types/scada'
import { DEFAULT_THRESHOLDS, formatUtcTimeShort } from '../types/scada'

interface HistorianTabProps {
  telemetry: TelemetryData | null
  historian: HistorianStatus | null
  liveSamples: LiveSample[]
  onNotify: (tone: 'info' | 'warning' | 'error', title: string, detail: string) => void
}

const WINDOWS = [
  { label: '1m', seconds: 60 },
  { label: '5m', seconds: 300 },
  { label: '15m', seconds: 900 },
  { label: '1h', seconds: 3600 },
] as const

const CHART_W = 1040
const CHART_H = 340
const PAD_L = 54
const PAD_R = 54
const PAD_T = 18
const PLOT_H = 248
const ACTUATOR_TOP = PAD_T + PLOT_H + 12
const ACTUATOR_H = 30
const PLOT_W = CHART_W - PAD_L - PAD_R

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v))
}

export function HistorianTab({
  telemetry,
  liveSamples,
  onNotify,
}: HistorianTabProps) {
  const [windowSeconds, setWindowSeconds] = useState<number>(300)
  const [autoRefresh, setAutoRefresh] = useState<boolean>(true)
  const [dbPoints, setDbPoints] = useState<TrendPoint[]>([])
  const [loading, setLoading] = useState<boolean>(false)
  const [exporting, setExporting] = useState<boolean>(false)
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  const svgRef = useRef<SVGSVGElement | null>(null)

  const loadTrends = useCallback(async () => {
    setLoading(true)
    try {
      const pts = await fetchHistorianTrends(windowSeconds, 600)
      setDbPoints(pts)
    } catch {
      // Keep live fallback seamlessly if historian endpoint is temporarily restarting
    } finally {
      setLoading(false)
    }
  }, [windowSeconds])

  useEffect(() => {
    let active = true
    const runFetch = () => {
      void fetchHistorianTrends(windowSeconds, 600)
        .then((pts) => {
          if (active) setDbPoints(pts)
        })
        .catch(() => undefined)
    }
    runFetch()
    if (!autoRefresh) {
      return () => {
        active = false
      }
    }
    const interval = window.setInterval(runFetch, 3000)
    return () => {
      active = false
      window.clearInterval(interval)
    }
  }, [windowSeconds, autoRefresh])

  const thresholds = telemetry?.thresholds ?? DEFAULT_THRESHOLDS

  // Merge DB historical points with recent live WebSocket samples
  const points: TrendPoint[] = useMemo(() => {
    const latestLiveTs =
      liveSamples.length > 0 ? liveSamples[liveSamples.length - 1].ts_ms : 0
    const latestDbTs = dbPoints.length > 0 ? dbPoints[dbPoints.length - 1].ts_ms : 0
    const anchorMs = Math.max(latestLiveTs, latestDbTs)
    const cutoffMs = anchorMs > 0 ? anchorMs - windowSeconds * 1000 : 0

    const liveConverted: TrendPoint[] = liveSamples
      .filter((s) => s.ts_ms >= cutoffMs)
      .map((s) => ({
        timestamp_utc: s.timestamp_utc,
        ts_ms: s.ts_ms,
        level_pct: s.level_pct,
        setpoint_pct: s.setpoint_pct,
        inflow_lps: s.inflow_lps,
        outflow_lps: s.outflow_lps,
        pressure_kpa: s.pressure_kpa,
        pump_cmd: s.pump_cmd,
        valve_cmd: s.valve_cmd,
      }))

    if (dbPoints.length === 0) return liveConverted

    const lastDbTs = dbPoints[dbPoints.length - 1].ts_ms
    const recentTail = liveConverted.filter((p) => p.ts_ms > lastDbTs + 80)
    const combined = [...dbPoints.filter((p) => p.ts_ms >= cutoffMs - 5000), ...recentTail]

    const maxPlotPoints = 600
    if (combined.length <= maxPlotPoints) return combined
    // Smooth fixed-count resampling so point count never jumps or halves when live samples arrive
    const step = (combined.length - 1) / (maxPlotPoints - 1)
    const sampled: TrendPoint[] = []
    for (let i = 0; i < maxPlotPoints; i++) {
      sampled.push(combined[Math.round(i * step)])
    }
    return sampled
  }, [dbPoints, liveSamples, windowSeconds])

  const { minTs, spanTs, stats } = useMemo(() => {
    if (points.length === 0) {
      return {
        minTs: 0,
        spanTs: windowSeconds * 1000,
        stats: null,
      }
    }
    const first = points[0].ts_ms
    const last = points[points.length - 1].ts_ms
    let minLvl = Infinity
    let maxLvl = -Infinity
    let sumLvl = 0
    let peakInflow = 0
    for (const p of points) {
      if (p.level_pct < minLvl) minLvl = p.level_pct
      if (p.level_pct > maxLvl) maxLvl = p.level_pct
      sumLvl += p.level_pct
      if (p.inflow_lps > peakInflow) peakInflow = p.inflow_lps
    }
    return {
      minTs: first,
      spanTs: Math.max(1000, last - first),
      stats: {
        minLvl,
        maxLvl,
        avgLvl: sumLvl / points.length,
        peakInflow,
      },
    }
  }, [points, windowSeconds])

  const tsToX = useCallback(
    (ts: number) => PAD_L + ((ts - minTs) / spanTs) * PLOT_W,
    [minTs, spanTs],
  )
  const levelToY = (pct: number) => PAD_T + PLOT_H - (clamp(pct, 0, 100) / 100) * PLOT_H
  const flowToY = (lps: number) => PAD_T + PLOT_H - (clamp(lps, 0, 15) / 15) * PLOT_H

  const levelPath = useMemo(
    () =>
      points
        .map((p) => `${tsToX(p.ts_ms).toFixed(1)},${levelToY(p.level_pct).toFixed(1)}`)
        .join(' '),
    [points, tsToX],
  )

  const spPath = useMemo(
    () =>
      points
        .map((p) => `${tsToX(p.ts_ms).toFixed(1)},${levelToY(p.setpoint_pct).toFixed(1)}`)
        .join(' '),
    [points, tsToX],
  )

  const inflowPath = useMemo(
    () =>
      points
        .map((p) => `${tsToX(p.ts_ms).toFixed(1)},${flowToY(p.inflow_lps).toFixed(1)}`)
        .join(' '),
    [points, tsToX],
  )

  const outflowPath = useMemo(
    () =>
      points
        .map((p) => `${tsToX(p.ts_ms).toFixed(1)},${flowToY(p.outflow_lps).toFixed(1)}`)
        .join(' '),
    [points, tsToX],
  )

  const { pumpBands, valveBands } = useMemo(() => {
    const computeBands = (getter: (p: TrendPoint) => boolean) => {
      const bands: Array<{ x1: number; x2: number }> = []
      let startX: number | null = null
      for (let i = 0; i < points.length; i++) {
        const active = getter(points[i])
        const px = tsToX(points[i].ts_ms)
        if (active && startX === null) {
          startX = px
        } else if (!active && startX !== null) {
          bands.push({ x1: startX, x2: Math.max(startX + 1.5, px) })
          startX = null
        }
      }
      if (startX !== null && points.length > 0) {
        const endX = tsToX(points[points.length - 1].ts_ms)
        bands.push({ x1: startX, x2: Math.max(startX + 1.5, endX) })
      }
      return bands
    }
    return {
      pumpBands: computeBands((p) => p.pump_cmd),
      valveBands: computeBands((p) => p.valve_cmd),
    }
  }, [points, tsToX])

  const handleChartMouseMove = (e: MouseEvent<SVGSVGElement>) => {
    if (!svgRef.current || points.length === 0) return
    const rect = svgRef.current.getBoundingClientRect()
    const svgX = ((e.clientX - rect.left) / rect.width) * CHART_W
    if (svgX < PAD_L || svgX > PAD_L + PLOT_W) {
      setHoverIdx(null)
      return
    }
    const targetTs = minTs + ((svgX - PAD_L) / PLOT_W) * spanTs
    let bestIdx = 0
    let bestDist = Infinity
    for (let i = 0; i < points.length; i++) {
      const d = Math.abs(points[i].ts_ms - targetTs)
      if (d < bestDist) {
        bestDist = d
        bestIdx = i
      }
    }
    setHoverIdx(bestIdx)
  }

  const handleExportCsv = async () => {
    setExporting(true)
    try {
      await downloadHistorianCsv(windowSeconds)
      onNotify('info', 'CSV Exported', `${windowSeconds}s trend window downloaded`)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Export failed'
      onNotify('error', 'CSV Export Error', msg)
    } finally {
      setExporting(false)
    }
  }

  const hoveredPoint = hoverIdx !== null && points[hoverIdx] ? points[hoverIdx] : null
  const hoveredX = hoveredPoint ? tsToX(hoveredPoint.ts_ms) : 0
  const tooltipOnLeft = hoveredX > CHART_W * 0.62

  const xTicks = [0, 0.25, 0.5, 0.75, 1].map((frac) => ({
    x: PAD_L + frac * PLOT_W,
    label: minTs > 0 ? formatUtcTimeShort(minTs + frac * spanTs) : '—',
  }))

  return (
    <div className="panel">
      <div className="panel-header">
        <h2 className="panel-title">TRENDS</h2>

        <div className="toolbar-group">
          <div className="segmented-control" role="group" aria-label="Trend Time Window">
            {WINDOWS.map((w) => (
              <button
                key={w.label}
                id={`btn-trend-window-${w.label}`}
                type="button"
                className={`segmented-btn ${
                  windowSeconds === w.seconds ? 'segmented-btn--active' : ''
                }`}
                onClick={() => setWindowSeconds(w.seconds)}
              >
                {w.label}
              </button>
            ))}
          </div>

          <button
            id="btn-trend-autorefresh"
            type="button"
            className={`btn btn-sm ${autoRefresh ? 'btn-outline-blue' : ''}`}
            onClick={() => setAutoRefresh((prev) => !prev)}
          >
            {autoRefresh ? 'Live' : 'Paused'}
          </button>

          <button
            id="btn-trend-refresh"
            type="button"
            className="btn btn-sm"
            onClick={() => void loadTrends()}
            disabled={loading}
          >
            {loading ? '...' : 'Sync'}
          </button>

          <button
            id="btn-trend-export-csv"
            type="button"
            className="btn btn-sm btn-primary"
            onClick={handleExportCsv}
            disabled={exporting}
          >
            {exporting ? '...' : 'CSV'}
          </button>
        </div>
      </div>

      <div className="panel-body">
        <div className="trend-chart-wrap">
          <svg
            ref={svgRef}
            id="historian-trend-svg"
            className="trend-svg"
            viewBox={`0 0 ${CHART_W} ${CHART_H}`}
            onMouseMove={handleChartMouseMove}
            onMouseLeave={() => setHoverIdx(null)}
            role="img"
            aria-label="Process trends for TK-101 level, setpoint, inflow, outflow, and actuators"
          >
            <rect
              x={PAD_L}
              y={PAD_T}
              width={PLOT_W}
              height={PLOT_H}
              fill="#ffffff"
              stroke="#000000"
              strokeWidth={1.2}
            />

            <rect
              x={PAD_L + 1}
              y={levelToY(thresholds.h)}
              width={PLOT_W - 2}
              height={Math.max(0, levelToY(thresholds.l) - levelToY(thresholds.h))}
              fill="#eef3ee"
            />

            {[0, 20, 40, 60, 80, 100].map((pct) => {
              const y = levelToY(pct)
              const flowVal = (pct / 100) * 15
              return (
                <g key={pct}>
                  <line
                    x1={PAD_L}
                    y1={y}
                    x2={PAD_L + PLOT_W}
                    y2={y}
                    stroke="#dcdcd4"
                    strokeWidth={1}
                  />
                  <text
                    x={PAD_L - 8}
                    y={y + 3.5}
                    textAnchor="end"
                    fill="#000000"
                    fontSize={10}
                    fontFamily="Courier New, monospace"
                  >
                    {pct}%
                  </text>
                  <text
                    x={PAD_L + PLOT_W + 8}
                    y={y + 3.5}
                    textAnchor="start"
                    fill="#333333"
                    fontSize={10}
                    fontFamily="Courier New, monospace"
                  >
                    {flowVal.toFixed(0)} L/s
                  </text>
                </g>
              )
            })}

            {[
              { label: 'HH', val: thresholds.hh, color: '#cc0000', dash: '4 3' },
              { label: 'H', val: thresholds.h, color: '#8a4b00', dash: '3 4' },
              { label: 'L', val: thresholds.l, color: '#8a4b00', dash: '3 4' },
              { label: 'LL', val: thresholds.ll, color: '#cc0000', dash: '4 3' },
            ].map((g) => {
              const gy = levelToY(g.val)
              return (
                <g key={g.label}>
                  <line
                    x1={PAD_L}
                    y1={gy}
                    x2={PAD_L + PLOT_W}
                    y2={gy}
                    stroke={g.color}
                    strokeWidth={1}
                    strokeDasharray={g.dash}
                    opacity={0.75}
                  />
                  <text
                    x={PAD_L + 4}
                    y={gy - 3}
                    fill={g.color}
                    fontSize={9}
                    fontWeight={700}
                    fontFamily="Courier New, monospace"
                  >
                    {g.label} {g.val.toFixed(0)}%
                  </text>
                </g>
              )
            })}

            {xTicks.map((t, i) => (
              <g key={i}>
                <line
                  x1={t.x}
                  y1={PAD_T}
                  x2={t.x}
                  y2={PAD_T + PLOT_H}
                  stroke="#e4e4dc"
                  strokeWidth={1}
                />
                <text
                  x={t.x}
                  y={CHART_H - 6}
                  textAnchor={i === 0 ? 'start' : i === xTicks.length - 1 ? 'end' : 'middle'}
                  fill="#000000"
                  fontSize={10}
                  fontFamily="Courier New, monospace"
                >
                  {t.label}
                </text>
              </g>
            ))}

            {points.length >= 2 && (
              <>
                <polyline
                  fill="none"
                  stroke="#8a4b00"
                  strokeWidth={1.4}
                  strokeDasharray="4 3"
                  points={outflowPath}
                />
                <polyline
                  fill="none"
                  stroke="#006600"
                  strokeWidth={1.5}
                  points={inflowPath}
                />
                <polyline
                  fill="none"
                  stroke="#0000cc"
                  strokeWidth={1.4}
                  strokeDasharray="6 4"
                  points={spPath}
                />
                <polyline
                  fill="none"
                  stroke="#000000"
                  strokeWidth={2}
                  strokeLinejoin="miter"
                  points={levelPath}
                />
              </>
            )}

            {points.length < 2 && (
              <text
                x={PAD_L + PLOT_W / 2}
                y={PAD_T + PLOT_H / 2}
                textAnchor="middle"
                fill="#404040"
                fontSize={12}
                fontFamily="Courier New, monospace"
              >
                AWAITING TELEMETRY...
              </text>
            )}

            <g aria-label="Actuator Duty Step Band">
              <rect
                x={PAD_L}
                y={ACTUATOR_TOP}
                width={PLOT_W}
                height={ACTUATOR_H}
                fill="#f4f4ee"
                stroke="#000000"
                strokeWidth={1}
              />
              <line
                x1={PAD_L}
                y1={ACTUATOR_TOP + ACTUATOR_H / 2}
                x2={PAD_L + PLOT_W}
                y2={ACTUATOR_TOP + ACTUATOR_H / 2}
                stroke="#b0b0a8"
                strokeWidth={1}
              />
              <text
                x={PAD_L - 8}
                y={ACTUATOR_TOP + 11}
                textAnchor="end"
                fill="#000000"
                fontSize={9.5}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                P-101
              </text>
              <text
                x={PAD_L - 8}
                y={ACTUATOR_TOP + 26}
                textAnchor="end"
                fill="#000000"
                fontSize={9.5}
                fontWeight={700}
                fontFamily="Courier New, monospace"
              >
                XV-101
              </text>
              {pumpBands.map((b, i) => (
                <rect
                  key={`p-${i}`}
                  x={b.x1}
                  y={ACTUATOR_TOP + 2}
                  width={Math.max(1.5, b.x2 - b.x1)}
                  height={ACTUATOR_H / 2 - 4}
                  fill="#006600"
                />
              ))}
              {valveBands.map((b, i) => (
                <rect
                  key={`v-${i}`}
                  x={b.x1}
                  y={ACTUATOR_TOP + ACTUATOR_H / 2 + 2}
                  width={Math.max(1.5, b.x2 - b.x1)}
                  height={ACTUATOR_H / 2 - 4}
                  fill="#8a4b00"
                />
              ))}
            </g>

            {hoveredPoint && (
              <g>
                <line
                  x1={hoveredX}
                  y1={PAD_T}
                  x2={hoveredX}
                  y2={ACTUATOR_TOP + ACTUATOR_H}
                  stroke="#000080"
                  strokeWidth={1}
                  strokeDasharray="3 2"
                />
                <rect
                  x={hoveredX - 3.5}
                  y={levelToY(hoveredPoint.level_pct) - 3.5}
                  width={7}
                  height={7}
                  fill="#000000"
                  stroke="#ffffff"
                  strokeWidth={1}
                />
                <rect
                  x={hoveredX - 3}
                  y={flowToY(hoveredPoint.inflow_lps) - 3}
                  width={6}
                  height={6}
                  fill="#006600"
                  stroke="#ffffff"
                  strokeWidth={1}
                />
              </g>
            )}
          </svg>

          {hoveredPoint && (
            <div
              className="trend-tooltip"
              style={tooltipOnLeft ? { left: 68 } : { right: 68 }}
            >
              <div
                style={{
                  fontWeight: 700,
                  marginBottom: 3,
                  borderBottom: '1px solid #808080',
                  paddingBottom: 2,
                }}
              >
                {formatUtcTimeShort(hoveredPoint.ts_ms)} UTC
              </div>
              <div>LT-101: {hoveredPoint.level_pct.toFixed(2)} %</div>
              <div>SP:     {hoveredPoint.setpoint_pct.toFixed(1)} %</div>
              <div>FT-101: {hoveredPoint.inflow_lps.toFixed(2)} L/s</div>
              <div>FT-102: {hoveredPoint.outflow_lps.toFixed(2)} L/s</div>
              <div>
                P-101: {hoveredPoint.pump_cmd ? 'ON' : 'OFF'} | XV-101:{' '}
                {hoveredPoint.valve_cmd ? 'OPEN' : 'CLOSED'}
              </div>
            </div>
          )}

          <div className="trend-legend">
            <div className="legend-items">
              <span className="legend-item">
                <span className="legend-swatch" style={{ backgroundColor: '#000000' }} />
                LT-101 %
              </span>
              <span className="legend-item">
                <span
                  className="legend-swatch"
                  style={{ borderTop: '2px dashed #0000cc', height: 0 }}
                />
                SP %
              </span>
              <span className="legend-item">
                <span className="legend-swatch" style={{ backgroundColor: '#006600' }} />
                FT-101 L/s
              </span>
              <span className="legend-item">
                <span
                  className="legend-swatch"
                  style={{ borderTop: '2px dashed #8a4b00', height: 0 }}
                />
                FT-102 L/s
              </span>
              <span className="legend-item">
                <span className="legend-swatch" style={{ backgroundColor: '#006600', height: 8 }} />
                P-101
              </span>
              <span className="legend-item">
                <span className="legend-swatch" style={{ backgroundColor: '#8a4b00', height: 8 }} />
                XV-101
              </span>
            </div>
            <div className="mono" style={{ fontSize: 11, color: '#000000' }}>
              {stats
                ? `MIN ${stats.minLvl.toFixed(1)}% | AVG ${stats.avgLvl.toFixed(1)}% | MAX ${stats.maxLvl.toFixed(1)}% | PEAK ${stats.peakInflow.toFixed(2)} L/s`
                : '—'}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
