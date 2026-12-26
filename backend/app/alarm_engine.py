"""ISA-18.2 Alarm Management State Machine with async PostgreSQL persistence."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import desc, select, text

from .db import DatabaseManager
from .historian_buffer import format_utc_iso
from .models import Alarm

logger = logging.getLogger(__name__)

# ISA-18.2 Alarm States
STATE_UNACK_ACTIVE = "UNACK_ACTIVE"
STATE_ACK_ACTIVE = "ACK_ACTIVE"
STATE_UNACK_CLEARED = "UNACK_CLEARED"
STATE_CLEARED = "CLEARED"
STATE_SHELVED = "SHELVED"

OPEN_STATES = frozenset({
    STATE_UNACK_ACTIVE,
    STATE_ACK_ACTIVE,
    STATE_UNACK_CLEARED,
    STATE_SHELVED,
})

PRIORITY_ORDER: dict[str, int] = {
    "CRITICAL": 0,
    "HIGH": 1,
    "MEDIUM": 2,
    "LOW": 3,
}

# Bitmask definitions from docs/INTERFACE_CONTRACT.md Section 3
FAULT_BIT_DEFINITIONS: list[tuple[int, str, str, str]] = [
    (0x0001, "ERR_PUMP_DRY_RUN", "CRITICAL", "Pump P-101 dry-run interlock tripped (no level rise while running)"),
    (0x0002, "ERR_HIGH_HIGH_OVERFLOW", "CRITICAL", "Tank TK-101 High-High overflow interlock triggered"),
    (0x0004, "ERR_PIPE_LEAK", "CRITICAL", "Silent pipe leak detected (level dropping with pump OFF and valve CLOSED)"),
    (0x0008, "ERR_SENSOR_OUT_OF_RANGE", "HIGH", "Level transmitter LT-101 out of range (<0% or >105%)"),
    (0x0010, "ERR_SENSOR_SLEW_RATE", "HIGH", "Level transmitter LT-101 sustained impossible slew rate"),
    (0x0020, "ERR_SENSOR_FROZEN", "HIGH", "Level transmitter LT-101 frozen (zero variance while pumping)"),
    (0x0040, "ERR_WATCHDOG_TIMEOUT", "CRITICAL", "STM32F4 FreeRTOS safety watchdog timeout"),
    (0x0080, "ERR_COMMS_TIMEOUT", "HIGH", "STM32F4 UART communications timeout (>2.0 s)"),
    (0x0100, "ERR_LOW_LOW_LEVEL", "HIGH", "Tank TK-101 Low-Low level alarm triggered"),
    (0x0200, "ERR_ESTOP", "CRITICAL", "Emergency Stop (E-STOP) asserted"),
]

# Alarm metadata catalog (firmware faults + process operational limits)
ALARM_CATALOG: dict[str, tuple[str, str]] = {
    code: (priority, message)
    for _, code, priority, message in FAULT_BIT_DEFINITIONS
}
ALARM_CATALOG["ALM_HIGH_LEVEL"] = (
    "MEDIUM",
    "Tank TK-101 level above High operational limit (H)",
)
ALARM_CATALOG["ALM_LOW_LEVEL"] = (
    "MEDIUM",
    "Tank TK-101 level below Low operational limit (L)",
)


class AlarmNotFoundError(LookupError):
    """Raised when an alarm ID does not exist."""


class AlarmTransitionError(ValueError):
    """Raised when an ISA-18.2 operator action is invalid for the current alarm state."""


@dataclass
class AlarmRecord:
    """In-memory authoritative ISA-18.2 alarm record synchronized with PostgreSQL."""

    id: int
    code: str
    priority: str
    state: str
    message: str
    raised_at: datetime
    acked_at: datetime | None = None
    acked_by: str | None = None
    cleared_at: datetime | None = None
    shelved_until: datetime | None = None
    shelved_by: str | None = None
    shelve_reason: str | None = None
    ack_note: str | None = None
    persisted: bool = False
    dirty: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "priority": self.priority,
            "state": self.state,
            "message": self.message,
            "raised_at": format_utc_iso(self.raised_at),
            "acked_at": format_utc_iso(self.acked_at) if self.acked_at else None,
            "acked_by": self.acked_by,
            "cleared_at": format_utc_iso(self.cleared_at) if self.cleared_at else None,
            "shelved_until": format_utc_iso(self.shelved_until) if self.shelved_until else None,
            "shelved_by": self.shelved_by,
            "shelve_reason": self.shelve_reason,
            "ack_note": self.ack_note,
        }


def extract_active_alarm_codes(telemetry: dict[str, Any]) -> set[str]:
    """Decode active firmware faults (masks + name lists) AND process threshold alarms."""
    active: set[str] = set()

    active_mask = int(telemetry.get("active_fault_mask", 0))
    latched_mask = int(telemetry.get("latched_fault_mask", 0))
    combined_mask = active_mask | latched_mask

    for bit, code, _, _ in FAULT_BIT_DEFINITIONS:
        if combined_mask & bit:
            active.add(code)

    for key in ("active_faults", "latched_faults"):
        names = telemetry.get(key)
        if isinstance(names, list):
            for name in names:
                if isinstance(name, str) and name.strip():
                    active.add(name.strip())

    # Process threshold evaluations (LL, L, H, HH) — suppressed during MCU INIT state (ISA-18.2)
    fsm_state = str(telemetry.get("fsm_state", "")).upper()
    level_pct = telemetry.get("level_pct")
    if level_pct is not None and fsm_state != "INIT":
        lvl = float(level_pct)
        thresholds = telemetry.get("thresholds")
        if not isinstance(thresholds, dict):
            thresholds = {}
        ll = float(thresholds.get("ll", 10.0))
        lo = float(thresholds.get("l", 30.0))
        hi = float(thresholds.get("h", 80.0))
        hh = float(thresholds.get("hh", 92.0))

        if lvl >= hh:
            active.add("ERR_HIGH_HIGH_OVERFLOW")
        if lvl >= hi:
            active.add("ALM_HIGH_LEVEL")
        if lvl <= lo:
            active.add("ALM_LOW_LEVEL")
        if lvl <= ll:
            active.add("ERR_LOW_LOW_LEVEL")

    return active


class AlarmEngine:
    """Full ISA-18.2 alarm lifecycle engine with DB-outage-resilient PostgreSQL persistence."""

    def __init__(
        self,
        db: DatabaseManager | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()

        # All alarms by ID (open + recent cleared history)
        self._alarms_by_id: dict[int, AlarmRecord] = {}
        # Currently open (non-CLEARED) alarm per code (at most 1 open per code)
        self._open_by_code: dict[str, AlarmRecord] = {}
        # Live physical/firmware condition active status per code (needed for shelf expiry)
        self._condition_active: dict[str, bool] = {}
        self._next_id: int = 1

    def _now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    async def load_from_db(self, history_limit: int = 200) -> None:
        """Load existing alarms from PostgreSQL on startup without failing if DB is offline."""
        if self._db is None:
            return
        async with self._lock:
            try:
                async with self._db.session_factory() as session:
                    result = await session.execute(
                        select(Alarm).order_by(desc(Alarm.id)).limit(history_limit)
                    )
                    rows = list(result.scalars())
                max_id = 0
                for row in reversed(rows):
                    rec = AlarmRecord(
                        id=row.id,
                        code=row.code,
                        priority=row.priority,
                        state=row.state,
                        message=row.message,
                        raised_at=row.raised_at,
                        acked_at=row.acked_at,
                        acked_by=row.acked_by,
                        cleared_at=row.cleared_at,
                        shelved_until=row.shelved_until,
                        shelved_by=row.shelved_by,
                        shelve_reason=row.shelve_reason,
                        ack_note=row.ack_note,
                        persisted=True,
                        dirty=False,
                    )
                    self._alarms_by_id[rec.id] = rec
                    if rec.state in OPEN_STATES:
                        self._open_by_code[rec.code] = rec
                        self._condition_active[rec.code] = rec.state in (
                            STATE_UNACK_ACTIVE,
                            STATE_ACK_ACTIVE,
                        )
                    if rec.id > max_id:
                        max_id = rec.id
                self._next_id = max(self._next_id, max_id + 1)
                logger.info("Loaded %d alarms from PostgreSQL (%d open).", len(rows), len(self._open_by_code))
            except Exception as exc:
                logger.warning("Could not load alarms from PostgreSQL (%s); starting with empty state.", exc)

    def _lookup_metadata(self, code: str) -> tuple[str, str]:
        if code in ALARM_CATALOG:
            return ALARM_CATALOG[code]
        return ("HIGH", f"Process fault active: {code}")

    def _expire_shelved_unlocked(self, now: datetime) -> list[AlarmRecord]:
        """Check all SHELVED alarms for timer expiration. Caller must hold `_lock`."""
        changed: list[AlarmRecord] = []
        for code, alarm in list(self._open_by_code.items()):
            if alarm.state != STATE_SHELVED:
                continue
            if alarm.shelved_until is not None and now >= alarm.shelved_until:
                self._unshelve_record_unlocked(alarm, now)
                changed.append(alarm)
        return changed

    def _unshelve_record_unlocked(self, alarm: AlarmRecord, now: datetime) -> None:
        """Transition a SHELVED alarm back to active or cleared based on live condition."""
        alarm.shelved_until = None
        alarm.shelved_by = None
        alarm.shelve_reason = None

        is_active = self._condition_active.get(alarm.code, False)
        if is_active:
            alarm.cleared_at = None
            if alarm.acked_at is not None:
                alarm.state = STATE_ACK_ACTIVE
            else:
                alarm.state = STATE_UNACK_ACTIVE
        else:
            alarm.state = STATE_CLEARED
            if alarm.cleared_at is None:
                alarm.cleared_at = now
            self._open_by_code.pop(alarm.code, None)

        alarm.dirty = True

    async def check_shelf_expirations(self) -> bool:
        """Periodically expire shelved alarms; returns True if any alarm changed state."""
        async with self._lock:
            now = self._now()
            changed = self._expire_shelved_unlocked(now)
        if changed:
            await self._persist_records(changed)
            return True
        return False

    async def process_telemetry(self, telemetry: dict[str, Any]) -> bool:
        """Evaluate telemetry faults & thresholds against ISA-18.2 state machine.

        Returns True if any alarm was raised, cleared, re-triggered, or expired.
        """
        active_codes = extract_active_alarm_codes(telemetry)
        changed: list[AlarmRecord] = []

        async with self._lock:
            now = self._now()

            # 1. Update live condition active flags for all known codes
            all_codes = (
                set(self._open_by_code.keys())
                | set(self._condition_active.keys())
                | active_codes
            )
            for code in all_codes:
                self._condition_active[code] = code in active_codes

            # 2. Expire any shelved alarms whose shelf timer has elapsed
            changed.extend(self._expire_shelved_unlocked(now))

            # 3. Handle newly active / continuously active conditions
            for code in sorted(active_codes):
                existing = self._open_by_code.get(code)
                if existing is None:
                    priority, message = self._lookup_metadata(code)
                    rec = AlarmRecord(
                        id=self._next_id,
                        code=code,
                        priority=priority,
                        state=STATE_UNACK_ACTIVE,
                        message=message,
                        raised_at=now,
                        persisted=False,
                        dirty=True,
                    )
                    self._next_id += 1
                    self._alarms_by_id[rec.id] = rec
                    self._open_by_code[code] = rec
                    changed.append(rec)
                elif existing.state == STATE_UNACK_CLEARED:
                    # Re-alarm before operator acknowledged: RTN Unack -> Unack Active
                    existing.state = STATE_UNACK_ACTIVE
                    existing.cleared_at = None
                    existing.dirty = True
                    changed.append(existing)
                elif existing.state == STATE_SHELVED:
                    # Stays shelved while shelf timer is active; reset cleared_at if fault came back
                    if existing.cleared_at is not None:
                        existing.cleared_at = None
                        existing.dirty = True
                # UNACK_ACTIVE / ACK_ACTIVE stay unchanged

            # 4. Handle cleared conditions for currently open alarms
            for code, existing in list(self._open_by_code.items()):
                if code in active_codes:
                    continue
                if existing.state == STATE_UNACK_ACTIVE:
                    existing.state = STATE_UNACK_CLEARED
                    existing.cleared_at = now
                    existing.dirty = True
                    changed.append(existing)
                elif existing.state == STATE_ACK_ACTIVE:
                    existing.state = STATE_CLEARED
                    existing.cleared_at = now
                    existing.dirty = True
                    self._open_by_code.pop(code, None)
                    changed.append(existing)
                elif existing.state == STATE_SHELVED:
                    # Record when condition cleared while shelved; remains SHELVED until unshelve/expiry
                    if existing.cleared_at is None:
                        existing.cleared_at = now
                        existing.dirty = True

        if changed:
            await self._persist_records(changed)
            return True
        return False

    async def acknowledge(
        self, alarm_id: int, username: str, note: str | None = None
    ) -> dict[str, Any]:
        """ISA-18.2 Operator Acknowledge (`UNACK_ACTIVE -> ACK_ACTIVE`, `UNACK_CLEARED -> CLEARED`)."""
        async with self._lock:
            now = self._now()
            self._expire_shelved_unlocked(now)

            alarm = self._alarms_by_id.get(alarm_id)
            if alarm is None:
                raise AlarmNotFoundError(f"Alarm {alarm_id} not found")

            if alarm.state == STATE_UNACK_ACTIVE:
                alarm.state = STATE_ACK_ACTIVE
                alarm.acked_at = now
                alarm.acked_by = username
                alarm.ack_note = note
                alarm.dirty = True
            elif alarm.state == STATE_UNACK_CLEARED:
                alarm.state = STATE_CLEARED
                alarm.acked_at = now
                alarm.acked_by = username
                alarm.ack_note = note
                alarm.dirty = True
                if self._open_by_code.get(alarm.code) is alarm:
                    self._open_by_code.pop(alarm.code, None)
            else:
                raise AlarmTransitionError(
                    f"Cannot acknowledge alarm {alarm_id} in state '{alarm.state}'"
                )

            snapshot = alarm.to_dict()

        await self._persist_records([alarm])
        return snapshot

    async def shelve(
        self,
        alarm_id: int,
        username: str,
        duration_minutes: float,
        reason: str,
    ) -> dict[str, Any]:
        """ISA-18.2 Operator Shelve (`*open -> SHELVED` with expiration timer & reason)."""
        if duration_minutes <= 0:
            raise AlarmTransitionError("Shelve duration must be positive")
        async with self._lock:
            now = self._now()
            self._expire_shelved_unlocked(now)

            alarm = self._alarms_by_id.get(alarm_id)
            if alarm is None:
                raise AlarmNotFoundError(f"Alarm {alarm_id} not found")

            if alarm.state == STATE_CLEARED:
                raise AlarmTransitionError(
                    f"Cannot shelve alarm {alarm_id} in state 'CLEARED'"
                )

            alarm.state = STATE_SHELVED
            alarm.shelved_until = now + timedelta(minutes=duration_minutes)
            alarm.shelved_by = username
            alarm.shelve_reason = reason
            alarm.dirty = True
            snapshot = alarm.to_dict()

        await self._persist_records([alarm])
        return snapshot

    async def unshelve(self, alarm_id: int, username: str) -> dict[str, Any]:
        """ISA-18.2 Operator Unshelve (`SHELVED -> UNACK_ACTIVE / ACK_ACTIVE / CLEARED`)."""
        async with self._lock:
            now = self._now()
            alarm = self._alarms_by_id.get(alarm_id)
            if alarm is None:
                raise AlarmNotFoundError(f"Alarm {alarm_id} not found")

            if alarm.state != STATE_SHELVED:
                raise AlarmTransitionError(
                    f"Cannot unshelve alarm {alarm_id} in state '{alarm.state}'"
                )

            self._unshelve_record_unlocked(alarm, now)
            snapshot = alarm.to_dict()

        await self._persist_records([alarm])
        return snapshot

    async def list_alarms(
        self, active_only: bool = False, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Return alarms sorted by open status, priority, and newest first."""
        async with self._lock:
            now = self._now()
            expired = self._expire_shelved_unlocked(now)
            records = list(self._alarms_by_id.values())
            if active_only:
                records = [r for r in records if r.state in OPEN_STATES]

            def sort_key(r: AlarmRecord) -> tuple[int, int, float]:
                is_cleared = 1 if r.state == STATE_CLEARED else 0
                prio = PRIORITY_ORDER.get(r.priority, 99)
                return (is_cleared, prio, -r.raised_at.timestamp())

            records.sort(key=sort_key)
            result = [r.to_dict() for r in records[:limit]]

        if expired:
            await self._persist_records(expired)
        return result

    def get_open_alarms_sync(self) -> list[dict[str, Any]]:
        """Fast synchronous snapshot of open alarms for 10 Hz WebSocket frames."""
        now = self._now()
        # Expire shelved timers inline if overdue
        for alarm in list(self._open_by_code.values()):
            if (
                alarm.state == STATE_SHELVED
                and alarm.shelved_until is not None
                and now >= alarm.shelved_until
            ):
                self._unshelve_record_unlocked(alarm, now)

        records = list(self._open_by_code.values())
        records.sort(
            key=lambda r: (
                PRIORITY_ORDER.get(r.priority, 99),
                -r.raised_at.timestamp(),
            )
        )
        return [r.to_dict() for r in records]

    def get_summary_counts(self) -> dict[str, int]:
        """Return counts by ISA-18.2 state for diagnostics."""
        counts = {
            "unack_active": 0,
            "ack_active": 0,
            "unack_cleared": 0,
            "shelved": 0,
            "total_open": 0,
        }
        for alarm in self._open_by_code.values():
            if alarm.state == STATE_UNACK_ACTIVE:
                counts["unack_active"] += 1
            elif alarm.state == STATE_ACK_ACTIVE:
                counts["ack_active"] += 1
            elif alarm.state == STATE_UNACK_CLEARED:
                counts["unack_cleared"] += 1
            elif alarm.state == STATE_SHELVED:
                counts["shelved"] += 1
        counts["total_open"] = len(self._open_by_code)
        return counts

    async def _persist_records(self, records: list[AlarmRecord]) -> None:
        """Persist created/updated alarms to PostgreSQL, gracefully degrading on DB outage."""
        if self._db is None or not records:
            return
        unique_records = list({r.id: r for r in records}.values())
        try:
            if not self._db.schema_initialized:
                if not await self._db.ensure_initialized():
                    return
            async with self._db.session_factory() as session:
                async with session.begin():
                    for rec in unique_records:
                        existing = await session.get(Alarm, rec.id)
                        if existing is None:
                            row = Alarm(
                                id=rec.id,
                                code=rec.code,
                                priority=rec.priority,
                                state=rec.state,
                                message=rec.message,
                                raised_at=rec.raised_at,
                                acked_at=rec.acked_at,
                                acked_by=rec.acked_by,
                                cleared_at=rec.cleared_at,
                                shelved_until=rec.shelved_until,
                                shelved_by=rec.shelved_by,
                                shelve_reason=rec.shelve_reason,
                                ack_note=rec.ack_note,
                            )
                            session.add(row)
                        else:
                            existing.priority = rec.priority
                            existing.state = rec.state
                            existing.message = rec.message
                            existing.acked_at = rec.acked_at
                            existing.acked_by = rec.acked_by
                            existing.cleared_at = rec.cleared_at
                            existing.shelved_until = rec.shelved_until
                            existing.shelved_by = rec.shelved_by
                            existing.shelve_reason = rec.shelve_reason
                            existing.ack_note = rec.ack_note
                    await session.flush()
                    # Keep PostgreSQL serial sequence aligned with explicitly assigned IDs
                    if self._db.settings.database_url.startswith("postgresql"):
                        await session.execute(
                            text(
                                "SELECT setval(pg_get_serial_sequence('alarms', 'id'), "
                                "COALESCE((SELECT MAX(id) FROM alarms), 1), true)"
                            )
                        )
            for rec in unique_records:
                rec.persisted = True
                rec.dirty = False
        except Exception as exc:
            logger.warning(
                "Alarm PostgreSQL persistence deferred (%s); %d alarm(s) queued for reconnect sync",
                exc,
                len(unique_records),
            )

    async def sync_pending_to_db(self) -> None:
        """Flush any alarms created/modified during a PostgreSQL outage."""
        async with self._lock:
            dirty = [r for r in self._alarms_by_id.values() if r.dirty or not r.persisted]
        if dirty:
            await self._persist_records(dirty)
