"""Tests for zero-drop historian buffering across DB outages, downsampling, and CSV export."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import DatabaseManager
from app.historian_buffer import CSV_COLUMNS, HistorianBuffer, downsample_extrema
from app.main import create_app
from app.models import TelemetrySample

from .conftest import TEST_DATABASE_URL, make_telemetry


@pytest.mark.asyncio
async def test_zero_drop_historian_disconnect_reconnect_200_rows(tmp_path):
    """Simulate PostgreSQL outage, ingest 200 rows -> 0 dropped, restore DB -> all 200 in exact FIFO order!"""
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        spool_db_path=str(tmp_path / "resilience_spool.db"),
        historian_flush_interval_ms=100,
        historian_batch_size=25,
        historian_drain_batch_size=100,
        historian_retry_min_s=0.1,
        historian_retry_max_s=0.2,
    )
    db = DatabaseManager(settings)
    assert await db.init_db() is True

    historian = HistorianBuffer(db=db, settings=settings)
    await historian.start()
    try:
        assert historian.db_connected is True
        assert historian.dropped_rows == 0

        # --- SIMULATE POSTGRESQL DISCONNECT ---
        real_session_factory = db.session_factory
        real_ping = db.ping

        class _BrokenSessionCtx:
            async def __aenter__(self):
                raise ConnectionRefusedError("Simulated PostgreSQL 16 server disconnect")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        async def _broken_ping() -> bool:
            return False

        db.session_factory = lambda: _BrokenSessionCtx()  # type: ignore[assignment]
        db.ping = _broken_ping  # type: ignore[assignment]

        base_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
        for i in range(200):
            ts = (base_dt + timedelta(milliseconds=100 * i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            level = round(20.0 + (i * 0.35), 3)
            await historian.enqueue(
                make_telemetry(
                    plant_time_ms=(i + 1) * 100,
                    mcu_uptime_ms=(i + 1) * 100,
                    level_pct=level,
                    timestamp_utc=ts,
                )
            )

        # Explicitly run flush attempts during outage — must NOT lose a single row
        flushed_during_outage = await historian.flush_once()
        assert flushed_during_outage == 0
        status_outage = historian.get_status()
        assert status_outage["db_connected"] is False
        assert status_outage["buffered_rows"] == 200
        assert status_outage["total_ingested"] == 200
        assert status_outage["total_flushed"] == 0
        assert status_outage["dropped_rows"] == 0

        # Live trends MUST remain responsive via local spool/ring fallback during DB outage!
        trends_outage = await historian.query_trends(window_s=300, max_points=600)
        assert trends_outage["source"] == "local_spool_ring_fallback"
        assert trends_outage["returned_points"] == 200

        # Verify PostgreSQL still has 0 rows committed while disconnected
        async with real_session_factory() as check_session:
            pg_before = list((await check_session.execute(select(TelemetrySample))).scalars())
            assert len(pg_before) == 0

        # --- RESTORE POSTGRESQL CONNECTION ---
        db.session_factory = real_session_factory
        db.ping = real_ping

        # Allow background flusher to automatically reconnect & drain all 200 rows
        deadline = asyncio.get_running_loop().time() + 5.0
        while historian.buffered_rows > 0 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)

        status_recovered = historian.get_status()
        assert status_recovered["db_connected"] is True
        assert status_recovered["buffered_rows"] == 0
        assert status_recovered["total_ingested"] == 200
        assert status_recovered["total_flushed"] == 200
        assert status_recovered["dropped_rows"] == 0

        # Verify EVERY SINGLE ONE of the 200 rows exists in PostgreSQL in EXACT FIFO order!
        async with db.session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(TelemetrySample).order_by(TelemetrySample.id.asc())
                    )
                ).scalars()
            )
            assert len(rows) == 200
            assert [r.plant_time_ms for r in rows] == [(i + 1) * 100 for i in range(200)]
            assert [round(r.level_pct, 3) for r in rows] == [
                round(20.0 + (i * 0.35), 3) for i in range(200)
            ]
    finally:
        await historian.stop()
        await db.dispose()


@pytest.mark.asyncio
async def test_graceful_startup_when_postgresql_unreachable(tmp_path):
    """Backend must start cleanly, spool telemetry, and allow operator login even if PG is down."""
    offline_settings = Settings(
        database_url="postgresql+asyncpg://scada@127.0.0.1:59999/tank_scada",
        spool_db_path=str(tmp_path / "offline_spool.db"),
        db_connect_timeout_s=0.3,
        historian_flush_interval_ms=200,
        historian_retry_min_s=0.2,
        historian_retry_max_s=0.3,
    )
    app = create_app(settings=offline_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Ingest works with zero errors and spools locally
            resp = await client.post("/api/internal/ingest", json=make_telemetry(level_pct=42.5))
            assert resp.status_code == 200

            status_resp = await client.get("/api/historian/status")
            assert status_resp.status_code == 200
            st = status_resp.json()
            assert st["db_connected"] is False
            assert st["buffered_rows"] == 1
            assert st["dropped_rows"] == 0

            # Emergency login fallback works even when PostgreSQL is unreachable
            login_resp = await client.post(
                "/api/auth/login", json={"username": "operator", "password": "scada123"}
            )
            assert login_resp.status_code == 200
            assert login_resp.json()["role"] == "OPERATOR"


def test_extrema_preserving_downsampling():
    """Min-Max downsampling must keep len <= max_points while preserving exact spikes & troughs."""
    points = []
    for i in range(1000):
        lvl = 50.0 + (i % 10) * 0.1
        if i == 333:
            lvl = 98.75  # sharp spike
        elif i == 777:
            lvl = 3.25  # sharp trough
        points.append({"plant_time_ms": i * 100, "level_pct": lvl})

    sampled = downsample_extrema(points, max_points=100)
    assert len(sampled) <= 100
    assert sampled[0]["plant_time_ms"] == 0
    assert sampled[-1]["plant_time_ms"] == 99900
    # Chronological ordering strictly preserved
    times = [p["plant_time_ms"] for p in sampled]
    assert times == sorted(times)
    # Exact spike and trough preserved
    levels = {p["level_pct"] for p in sampled}
    assert 98.75 in levels
    assert 3.25 in levels


@pytest.mark.asyncio
async def test_csv_export_rfc4180_format_and_headers(async_client, scada_app):
    """GET /api/historian/export.csv returns valid RFC 4180 CSV with exact attachment header & rows."""
    base_dt = datetime.now(timezone.utc) - timedelta(seconds=10)
    for i in range(15):
        ts = (base_dt + timedelta(milliseconds=100 * i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        resp = await async_client.post(
            "/api/internal/ingest",
            json=make_telemetry(
                plant_time_ms=(i + 1) * 100,
                mcu_uptime_ms=(i + 1) * 100,
                level_pct=40.0 + i,
                timestamp_utc=ts,
            ),
        )
        assert resp.status_code == 200

    # Flush to PostgreSQL so we test DB + buffer export
    await scada_app.state.historian.drain_all()

    csv_resp = await async_client.get("/api/historian/export.csv?window_s=3600")
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert (
        csv_resp.headers["content-disposition"]
        == 'attachment; filename="tk101_historian.csv"'
    )

    raw_csv = csv_resp.text
    assert "\r\n" in raw_csv  # RFC 4180 CRLF line endings

    reader = csv.DictReader(io.StringIO(raw_csv))
    assert tuple(reader.fieldnames or ()) == CSV_COLUMNS
    rows = list(reader)
    assert len(rows) == 15
    assert [int(r["plant_time_ms"]) for r in rows] == [(i + 1) * 100 for i in range(15)]
    assert [float(r["level_pct"]) for r in rows] == [40.0 + i for i in range(15)]


@pytest.mark.asyncio
async def test_spool_survives_process_restart_and_drains_on_recovery(tmp_path):
    """Rows spooled to SQLite WAL during DB outage survive backend restart and drain FIFO."""
    spool_file = str(tmp_path / "durable_restart_spool.db")

    # Instance 1: PostgreSQL is unreachable; ingest 50 rows and shut down cleanly
    offline_settings = Settings(
        database_url="postgresql+asyncpg://scada@127.0.0.1:59999/tank_scada",
        spool_db_path=spool_file,
        db_connect_timeout_s=0.2,
        historian_flush_interval_ms=200,
    )
    db_offline = DatabaseManager(offline_settings)
    await db_offline.init_db()
    hist1 = HistorianBuffer(db=db_offline, settings=offline_settings)
    await hist1.start()
    for i in range(50):
        await hist1.enqueue(
            make_telemetry(plant_time_ms=(i + 1) * 100, level_pct=30.0 + i * 0.5)
        )
    assert hist1.buffered_rows == 50
    assert hist1.dropped_rows == 0
    await hist1.stop()
    await db_offline.dispose()

    # Instance 2: Starts on SAME spool file once PostgreSQL is reachable
    online_settings = Settings(
        database_url=TEST_DATABASE_URL,
        spool_db_path=spool_file,
        historian_flush_interval_ms=100,
        historian_retry_min_s=0.1,
        historian_retry_max_s=0.2,
    )
    db_online = DatabaseManager(online_settings)
    await db_online.init_db()
    hist2 = HistorianBuffer(db=db_online, settings=online_settings)
    await hist2.start()
    try:
        assert hist2.buffered_rows == 50
        await hist2.drain_all()
        assert hist2.buffered_rows == 0
        assert hist2.total_flushed == 50
        assert hist2.dropped_rows == 0

        async with db_online.session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(TelemetrySample).order_by(TelemetrySample.id.asc())
                    )
                ).scalars()
            )
            assert len(rows) == 50
            assert [r.plant_time_ms for r in rows] == [(i + 1) * 100 for i in range(50)]
    finally:
        await hist2.stop()
        await db_online.dispose()

