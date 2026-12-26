interface SparklineProps {
  values: number[]
  min: number
  max: number
  normalLow?: number
  normalHigh?: number
  setpoint?: number
  width?: number
  height?: number
  statusTone?: 'normal' | 'warn' | 'crit'
  embeddedInSvg?: boolean
  x?: number
  y?: number
}

export function Sparkline({
  values,
  min,
  max,
  normalLow,
  normalHigh,
  setpoint,
  width = 112,
  height = 30,
  statusTone = 'normal',
  embeddedInSvg = false,
  x = 0,
  y = 0,
}: SparklineProps) {
  const padX = 2
  const padY = 2
  const innerW = Math.max(10, width - padX * 2)
  const innerH = Math.max(8, height - padY * 2)
  const span = Math.max(0.0001, max - min)

  const toY = (v: number) => {
    const clamped = Math.max(min, Math.min(max, v))
    return padY + innerH - ((clamped - min) / span) * innerH
  }

  const sampled =
    values.length > 90
      ? values.filter((_, i) => i % Math.ceil(values.length / 90) === 0 || i === values.length - 1)
      : values

  const points =
    sampled.length >= 2
      ? sampled
          .map((val, idx) => {
            const px = padX + (idx / (sampled.length - 1)) * innerW
            const py = toY(val)
            return `${px.toFixed(1)},${py.toFixed(1)}`
          })
          .join(' ')
      : sampled.length === 1
        ? `${padX},${toY(sampled[0]).toFixed(1)} ${padX + innerW},${toY(sampled[0]).toFixed(1)}`
        : ''

  const lastVal = sampled.length > 0 ? sampled[sampled.length - 1] : null
  const traceColor =
    statusTone === 'crit'
      ? '#ff4444'
      : statusTone === 'warn'
        ? '#ffcc00'
        : '#00ff66'

  const bandTop = normalHigh !== undefined ? toY(normalHigh) : null
  const bandBottom = normalLow !== undefined ? toY(normalLow) : null
  const spY = setpoint !== undefined ? toY(setpoint) : null

  // Classic dark CRT oscilloscope box with phosphor graticule
  const innerContent = (
    <>
      <rect
        x={0}
        y={0}
        width={width}
        height={height}
        fill="#00140a"
        stroke="#000000"
        strokeWidth={1.2}
      />
      {/* Graticule hairlines */}
      <line x1={1} y1={height * 0.25} x2={width - 1} y2={height * 0.25} stroke="#0a3c22" strokeWidth={0.7} />
      <line x1={1} y1={height * 0.5} x2={width - 1} y2={height * 0.5} stroke="#0e4f2d" strokeWidth={0.8} />
      <line x1={1} y1={height * 0.75} x2={width - 1} y2={height * 0.75} stroke="#0a3c22" strokeWidth={0.7} />
      <line x1={width * 0.25} y1={1} x2={width * 0.25} y2={height - 1} stroke="#0a3c22" strokeWidth={0.7} />
      <line x1={width * 0.5} y1={1} x2={width * 0.5} y2={height - 1} stroke="#0e4f2d" strokeWidth={0.8} />
      <line x1={width * 0.75} y1={1} x2={width * 0.75} y2={height - 1} stroke="#0a3c22" strokeWidth={0.7} />

      {bandTop !== null && bandBottom !== null && bandBottom > bandTop && (
        <rect
          x={1}
          y={bandTop}
          width={width - 2}
          height={bandBottom - bandTop}
          fill="#004422"
          opacity={0.35}
        />
      )}
      {spY !== null && (
        <line
          x1={1}
          y1={spY}
          x2={width - 1}
          y2={spY}
          stroke="#33ccff"
          strokeWidth={1}
          strokeDasharray="3 2"
        />
      )}
      {points ? (
        <polyline
          fill="none"
          stroke={traceColor}
          strokeWidth={1.6}
          strokeLinejoin="miter"
          points={points}
        />
      ) : (
        <line
          x1={padX}
          y1={height / 2}
          x2={width - padX}
          y2={height / 2}
          stroke="#227744"
          strokeWidth={1}
          strokeDasharray="2 3"
        />
      )}
      {lastVal !== null && (
        <rect
          x={padX + innerW - 2.5}
          y={toY(lastVal) - 2.5}
          width={5}
          height={5}
          fill={traceColor}
          stroke="#000000"
          strokeWidth={0.8}
        />
      )}
    </>
  )

  if (embeddedInSvg) {
    return <g transform={`translate(${x}, ${y})`}>{innerContent}</g>
  }

  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Process 60-second CRT trend sparkline"
      style={{ display: 'block' }}
    >
      {innerContent}
    </svg>
  )
}
