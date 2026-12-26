export function AlarmPriorityBadge({ priority }: { priority: string }) {
  const p = priority.toUpperCase()
  if (p === 'CRITICAL' || p === 'CRIT') {
    return (
      <span className="alarm-prio-badge alarm-prio-badge--crit" title="ISA-18.2 Priority 1: Critical">
        <span aria-hidden="true">▲</span> CRIT
      </span>
    )
  }
  if (p === 'HIGH') {
    return (
      <span className="alarm-prio-badge alarm-prio-badge--high" title="ISA-18.2 Priority 2: High">
        <span aria-hidden="true">■</span> HIGH
      </span>
    )
  }
  return (
    <span className="alarm-prio-badge alarm-prio-badge--med" title="ISA-18.2 Priority 3: Medium">
      <span aria-hidden="true">●</span> MED
    </span>
  )
}

export function AlarmStateTag({ state }: { state: string }) {
  const s = state.toUpperCase()
  let cls = 'alarm-state-tag'
  if (s === 'UNACK_ACTIVE') cls += ' alarm-state-tag--unack'
  else if (s === 'UNACK_CLEARED') cls += ' alarm-state-tag--cleared'
  else if (s === 'SHELVED') cls += ' alarm-state-tag--shelved'
  return <span className={cls}>{s}</span>
}
