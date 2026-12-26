interface SevenSegmentDisplayProps {
  value: string
  digits?: number
  color?: 'red' | 'amber' | 'green' | 'cyan'
  label?: string
  unit?: string
  ariaLabel?: string
  id?: string
}

// Segment bitmasks: [a, b, c, d, e, f, g]
const CHAR_SEGMENTS: Record<string, [number, number, number, number, number, number, number]> = {
  '0': [1, 1, 1, 1, 1, 1, 0],
  '1': [0, 1, 1, 0, 0, 0, 0],
  '2': [1, 1, 0, 1, 1, 0, 1],
  '3': [1, 1, 1, 1, 0, 0, 1],
  '4': [0, 1, 1, 0, 0, 1, 1],
  '5': [1, 0, 1, 1, 0, 1, 1],
  '6': [1, 0, 1, 1, 1, 1, 1],
  '7': [1, 1, 1, 0, 0, 0, 0],
  '8': [1, 1, 1, 1, 1, 1, 1],
  '9': [1, 1, 1, 1, 0, 1, 1],
  '-': [0, 0, 0, 0, 0, 0, 1],
  ' ': [0, 0, 0, 0, 0, 0, 0],
  'E': [1, 0, 0, 1, 1, 1, 1],
  'r': [0, 0, 0, 0, 1, 0, 1],
}

const LIT_COLORS: Record<NonNullable<SevenSegmentDisplayProps['color']>, { on: string; glow: string }> = {
  red: { on: '#ff3b3b', glow: '#ff8888' },
  amber: { on: '#ffbb22', glow: '#ffe088' },
  green: { on: '#33ff66', glow: '#aaffbb' },
  cyan: { on: '#33eeff', glow: '#aaeeff' },
}

interface ParsedCell {
  ch: string
  dp: boolean
}

function parseCells(raw: string, digits: number): ParsedCell[] {
  const cells: ParsedCell[] = []
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i]
    if (c === '.') {
      if (cells.length > 0) {
        cells[cells.length - 1].dp = true
      } else {
        cells.push({ ch: ' ', dp: true })
      }
    } else {
      cells.push({ ch: c, dp: false })
    }
  }
  while (cells.length < digits) {
    cells.unshift({ ch: ' ', dp: false })
  }
  return cells.slice(-digits)
}

export function SevenSegmentDisplay({
  value,
  digits = 4,
  color = 'green',
  label,
  unit,
  ariaLabel,
  id,
}: SevenSegmentDisplayProps) {
  const cells = parseCells(value, digits)
  const palette = LIT_COLORS[color]
  const offColor = '#1c1c1c'

  const cellW = 36
  const viewW = digits * cellW + 14
  const viewH = 54
  const showHeader = Boolean(label || unit)

  return (
    <div
      id={id}
      className="seven-seg-module"
      aria-label={ariaLabel ?? `${label ?? ''} ${value} ${unit ?? ''}`.trim()}
    >
      {showHeader && (
        <div className="seven-seg-label">
          <span>{label}</span>
          <span className="seven-seg-unit">{unit}</span>
        </div>
      )}
      <svg
        viewBox={`0 0 ${viewW} ${viewH}`}
        width={digits * 22}
        height="28"
        role="img"
        aria-hidden="true"
        style={{ display: 'block' }}
      >
        <g transform="translate(8, 3) skewX(-10)">
          {cells.map((cell, idx) => {
            const segs = CHAR_SEGMENTS[cell.ch] ?? CHAR_SEGMENTS[' ']
            const ox = idx * cellW
            const fillFor = (bit: number) => (bit ? palette.on : offColor)
            return (
              <g key={idx} transform={`translate(${ox}, 0)`}>
                {/* a (top) */}
                <polygon points="5,2 23,2 20,6 8,6" fill={fillFor(segs[0])} />
                {/* b (top-right) */}
                <polygon points="24,3 27,6 25,21 21,19 22,7" fill={fillFor(segs[1])} />
                {/* c (bottom-right) */}
                <polygon points="25,25 23,41 20,44 19,39 21,27" fill={fillFor(segs[2])} />
                {/* d (bottom) */}
                <polygon points="4,45 19,45 17,41 7,41" fill={fillFor(segs[3])} />
                {/* e (bottom-left) */}
                <polygon points="3,43 5,25 8,27 7,39" fill={fillFor(segs[4])} />
                {/* f (top-left) */}
                <polygon points="5,21 7,6 10,8 8,19" fill={fillFor(segs[5])} />
                {/* g (middle) */}
                <polygon points="6,23 9,20 20,20 23,23 20,26 9,26" fill={fillFor(segs[6])} />
                {/* decimal point */}
                <circle
                  cx={29}
                  cy={43}
                  r={2.5}
                  fill={cell.dp ? palette.glow : '#1c1f1c'}
                />
              </g>
            )
          })}
        </g>
      </svg>
    </div>
  )
}
