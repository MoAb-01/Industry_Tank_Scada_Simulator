"""Comprehensive tests for the ISA-18.2 Alarm State Machine and API endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.alarm_engine import (
    AlarmEngine,
    AlarmNotFoundError,
    AlarmTransitionError,
    STATE_ACK_ACTIVE,
    STATE_CLEARED,
    STATE_SHELVED,
    STATE_UNACK_ACTIVE,
    STATE_UNACK_CLEARED,
)
from app.config import Settings
from app.db import DatabaseManager
from app.models import Alarm

from .conftest import TEST_DATABASE_URL, make_telemetry


class FakeClock:
    """Deterministic UTC clock for instant ISA-18.2 shelve timer expiry tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 24, 23, 55, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> datetime:
        self.current += timedelta(**kwargs)
        return self.current


@pytest.mark.asyncio
async def test_isa182_ack_while_active_then_clear():
    """Raise -> UNACK_ACTIVE -> ACK -> ACK_ACTIVE -> Clear -> CLEARED."""
    clock = FakeClock()
    engine = AlarmEngine(db=None, now_fn=clock)

    # 1. Fault raises (ERR_PUMP_DRY_RUN bit 0x0001)
    changed = await engine.process_telemetry(make_telemetry(active_fault_mask=0x0001))
    assert changed is True

    alarms = await engine.list_alarms()
    assert len(alarms) == 1
    a = alarms[0]
    assert a["code"] == "ERR_PUMP_DRY_RUN"
    assert a["priority"] == "CRITICAL"
    assert a["state"] == STATE_UNACK_ACTIVE
    assert a["acked_at"] is None
    assert a["cleared_at"] is None

    # 2. Operator ACKs while active -> ACK_ACTIVE
    clock.advance(seconds=10)
    acked = await engine.acknowledge(a["id"], username="operator", note="Checking supply")
    assert acked["state"] == STATE_ACK_ACTIVE
    assert acked["acked_by"] == "operator"
    assert acked["ack_note"] == "Checking supply"
    assert acked["acked_at"] is not None

    # Re-ACK while already ACK_ACTIVE should be rejected
    with pytest.raises(AlarmTransitionError):
        await engine.acknowledge(a["id"], username="operator")

    # 3. Fault clears while ACK_ACTIVE -> CLEARED
    clock.advance(seconds=15)
    changed = await engine.process_telemetry(make_telemetry(active_fault_mask=0))
    assert changed is True

    alarms = await engine.list_alarms()
    assert alarms[0]["state"] == STATE_CLEARED
    assert alarms[0]["cleared_at"] is not None
    assert engine.get_open_alarms_sync() == []


@pytest.mark.asyncio
async def test_isa182_clear_while_unack_stays_unack_cleared_until_ack():
    """Raise -> UNACK_ACTIVE -> Clear -> UNACK_CLEARED (visible!) -> ACK -> CLEARED."""
    clock = FakeClock()
    engine = AlarmEngine(db=None, now_fn=clock)

    await engine.process_telemetry(make_telemetry(active_fault_mask=0x0004))  # ERR_PIPE_LEAK
    open_alarms = engine.get_open_alarms_sync()
    assert len(open_alarms) == 1
    alarm_id = open_alarms[0]["id"]
    assert open_alarms[0]["state"] == STATE_UNACK_ACTIVE

    # Fault clears BEFORE operator acknowledges
    clock.advance(seconds=5)
    changed = await engine.process_telemetry(make_telemetry(active_fault_mask=0))
    assert changed is True

    # Must remain in open banner list as UNACK_CLEARED!
    open_alarms = engine.get_open_alarms_sync()
    assert len(open_alarms) == 1
    assert open_alarms[0]["state"] == STATE_UNACK_CLEARED
    assert open_alarms[0]["cleared_at"] is not None
    assert open_alarms[0]["acked_at"] is None

    # Operator ACKs UNACK_CLEARED -> transitions to CLEARED
    clock.advance(seconds=10)
    cleared = await engine.acknowledge(alarm_id, username="engineer", note="Leak isolated")
    assert cleared["state"] == STATE_CLEARED
    assert cleared["acked_by"] == "engineer"
    assert cleared["ack_note"] == "Leak isolated"
    assert engine.get_open_alarms_sync() == []


@pytest.mark.asyncio
async def test_isa182_realarm_from_unack_cleared():
    """UNACK_CLEARED re-triggers before ACK -> returns to UNACK_ACTIVE without duplicate."""
    clock = FakeClock()
    engine = AlarmEngine(db=None, now_fn=clock)

    await engine.process_telemetry(make_telemetry(active_fault_mask=0x0008))  # SENSOR_OUT_OF_RANGE
    alarm_id = engine.get_open_alarms_sync()[0]["id"]

    clock.advance(seconds=2)
    await engine.process_telemetry(make_telemetry(active_fault_mask=0))
    assert engine.get_open_alarms_sync()[0]["state"] == STATE_UNACK_CLEARED

    clock.advance(seconds=2)
    await engine.process_telemetry(make_telemetry(active_fault_mask=0x0008))
    open_alarms = engine.get_open_alarms_sync()
    assert len(open_alarms) == 1
    assert open_alarms[0]["id"] == alarm_id
    assert open_alarms[0]["state"] == STATE_UNACK_ACTIVE
    assert open_alarms[0]["cleared_at"] is None


@pytest.mark.asyncio
async def test_isa182_shelve_expiry_active_and_cleared():
    """Verify SHELVE timer expiry returns to active when fault persists, or CLEARED when resolved."""
    clock = FakeClock()
    engine = AlarmEngine(db=None, now_fn=clock)

    # Case A: Shelved while UNACK_ACTIVE; fault stays active through expiry -> returns to UNACK_ACTIVE
    await engine.process_telemetry(make_telemetry(level_pct=85.0))  # ALM_HIGH_LEVEL (MEDIUM)
    a1 = engine.get_open_alarms_sync()[0]
    assert a1["code"] == "ALM_HIGH_LEVEL"
    assert a1["priority"] == "MEDIUM"

    shelved = await engine.shelve(
        a1["id"], username="operator", duration_minutes=10, reason="Maintenance calibration"
    )
    assert shelved["state"] == STATE_SHELVED
    assert shelved["shelved_by"] == "operator"
    assert shelved["shelve_reason"] == "Maintenance calibration"
    assert shelved["shelved_until"] is not None

    # 5 minutes later: fault still active, alarm must STAY SHELVED
    clock.advance(minutes=5)
    await engine.process_telemetry(make_telemetry(level_pct=86.0))
    assert engine.get_open_alarms_sync()[0]["state"] == STATE_SHELVED

    # 5 more minutes (total 10 min): shelf expires -> automatically returns to UNACK_ACTIVE
    clock.advance(minutes=5)
    expired = await engine.check_shelf_expirations()
    assert expired is True
    open_after = engine.get_open_alarms_sync()
    assert len(open_after) == 1
    assert open_after[0]["state"] == STATE_UNACK_ACTIVE
    assert open_after[0]["shelved_until"] is None

    # Case B: ACK -> SHELVE -> fault clears while shelved -> shelf expires -> CLEARED
    await engine.acknowledge(a1["id"], username="operator", note="Acknowledged")
    await engine.shelve(a1["id"], username="operator", duration_minutes=5, reason="Suppress during drain")
    clock.advance(minutes=2)
    await engine.process_telemetry(make_telemetry(level_pct=55.0))  # level normal
    assert engine.get_open_alarms_sync()[0]["state"] == STATE_SHELVED

    clock.advance(minutes=3)
    await engine.check_shelf_expirations()
    assert engine.get_open_alarms_sync() == []
    all_alarms = await engine.list_alarms()
    assert all_alarms[0]["state"] == STATE_CLEARED


@pytest.mark.asyncio
async def test_isa182_manual_unshelve_and_invalid_transitions():
    """Verify operator UNSHELVE restores active/cleared state and invalid actions raise errors."""
    clock = FakeClock()
    engine = AlarmEngine(db=None, now_fn=clock)

    await engine.process_telemetry(make_telemetry(active_fault_mask=0x0200))  # ERR_ESTOP
    alarm = engine.get_open_alarms_sync()[0]

    # Cannot unshelve an unshelved alarm
    with pytest.raises(AlarmTransitionError):
        await engine.unshelve(alarm["id"], username="engineer")

    # Unknown ID raises AlarmNotFoundError
    with pytest.raises(AlarmNotFoundError):
        await engine.acknowledge(99999, username="engineer")

    await engine.shelve(alarm["id"], username="engineer", duration_minutes=15, reason="Testing")
    assert engine.get_open_alarms_sync()[0]["state"] == STATE_SHELVED

    restored = await engine.unshelve(alarm["id"], username="engineer")
    assert restored["state"] == STATE_UNACK_ACTIVE
    assert restored["shelved_until"] is None
    assert restored["shelve_reason"] is None


@pytest.mark.asyncio
async def test_priority_mapping_all_faults_and_thresholds():
    """Verify every firmware fault and operational threshold maps to its exact ISA-18.2 priority."""
    engine = AlarmEngine(db=None)

    # Trigger all 10 firmware bits simultaneously
    all_bits = 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0010 | 0x0020 | 0x0040 | 0x0080 | 0x0100 | 0x0200
    await engine.process_telemetry(make_telemetry(active_fault_mask=all_bits, level_pct=55.0))
    # Also trigger H and L process limits
    await engine.process_telemetry(make_telemetry(active_fault_mask=all_bits, level_pct=85.0))
    await engine.process_telemetry(make_telemetry(active_fault_mask=all_bits, level_pct=25.0))

    by_code = {a["code"]: a["priority"] for a in await engine.list_alarms()}

    expected_critical = {
        "ERR_PUMP_DRY_RUN",
        "ERR_HIGH_HIGH_OVERFLOW",
        "ERR_PIPE_LEAK",
        "ERR_WATCHDOG_TIMEOUT",
        "ERR_ESTOP",
    }
    expected_high = {
        "ERR_SENSOR_OUT_OF_RANGE",
        "ERR_SENSOR_SLEW_RATE",
        "ERR_SENSOR_FROZEN",
        "ERR_COMMS_TIMEOUT",
        "ERR_LOW_LOW_LEVEL",
    }
    expected_medium = {"ALM_HIGH_LEVEL", "ALM_LOW_LEVEL"}

    for code in expected_critical:
        assert by_code[code] == "CRITICAL", f"{code} should be CRITICAL"
    for code in expected_high:
        assert by_code[code] == "HIGH", f"{code} should be HIGH"
    for code in expected_medium:
        assert by_code[code] == "MEDIUM", f"{code} should be MEDIUM"


@pytest.mark.asyncio
async def test_alarm_postgresql_persistence_and_reload(tmp_path):
    """Verify alarms persist to PostgreSQL and reload accurately across engine restart."""
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        spool_db_path=str(tmp_path / "spool.db"),
    )
    db = DatabaseManager(settings)
    await db.init_db()
    try:
        engine1 = AlarmEngine(db=db)
        await engine1.process_telemetry(make_telemetry(active_fault_mask=0x0001))
        a = engine1.get_open_alarms_sync()[0]
        await engine1.acknowledge(a["id"], username="operator", note="Verified in PG")

        # Inspect PostgreSQL directly
        async with db.session_factory() as session:
            rows = list((await session.execute(select(Alarm))).scalars())
            assert len(rows) == 1
            assert rows[0].code == "ERR_PUMP_DRY_RUN"
            assert rows[0].state == STATE_ACK_ACTIVE
            assert rows[0].acked_by == "operator"
            assert rows[0].ack_note == "Verified in PG"

        # New engine instance reloads existing open alarms from PostgreSQL
        engine2 = AlarmEngine(db=db)
        await engine2.load_from_db()
        reloaded = engine2.get_open_alarms_sync()
        assert len(reloaded) == 1
        assert reloaded[0]["id"] == a["id"]
        assert reloaded[0]["state"] == STATE_ACK_ACTIVE
        assert reloaded[0]["acked_by"] == "operator"
    finally:
        await db.dispose()
