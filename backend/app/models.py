"""SQLAlchemy 2.0 ORM models for the TK-101 SCADA Historian, Alarms, Audit, and Auth."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base for all SCADA PostgreSQL tables."""


class TelemetrySample(Base):
    """Time-series historian table for 10 Hz STM32F4 / Plant telemetry."""

    __tablename__ = "telemetry_samples"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True, default=utcnow
    )
    plant_time_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mcu_uptime_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    fsm_state: Mapped[str] = mapped_column(String(32), nullable=False, default="INIT")
    control_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="AUTO")
    pump_cmd: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    valve_cmd: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    level_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    raw_level_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    volume_l: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    dlevel_dt_lps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    inflow_lps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    outflow_lps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    pressure_kpa: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    setpoint_pct: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)
    active_fault_mask: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latched_fault_mask: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    control_wcet_us: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    rx_crc_errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        Index("ix_telemetry_samples_recorded_at_id", "recorded_at", "id"),
    )


class Alarm(Base):
    """ISA-18.2 alarm lifecycle records."""

    __tablename__ = "alarms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    raised_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True, default=utcnow
    )
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    shelved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    shelved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shelve_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ack_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(Base):
    """Immutable operator and system audit trail."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True, default=utcnow
    )
    username: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target: Mapped[str] = mapped_column(String(128), nullable=False)
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result: Mapped[str] = mapped_column(String(128), nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class User(Base):
    """RBAC operator accounts."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
