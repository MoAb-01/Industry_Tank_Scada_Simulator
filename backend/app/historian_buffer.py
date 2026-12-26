"""Resilient Zero-Drop Store-and-Forward Time-Series Historian backed by SQLite WAL + PostgreSQL."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiosqlite
from sqlalchemy import insert, select

from .config import Settings
from .db import DatabaseManager
from .models import TelemetrySample

logger = logging.getLogger(__name__)

CSV_COLUMNS: tuple[str, ...] = (
    "recorded_at",
    "plant_time_ms",
    "mcu_uptime_ms",
    "fsm_state",
    "control_mode",
    "pump_cmd",
    "valve_cmd",
    "level_pct",
    "raw_level_pct",
    "volume_l",
    "dlevel_dt_lps",
    "inflow_lps",
    "outflow_lps",
    "pressure_kpa",
    "setpoint_pct",
    "active_fault_mask",
    "latched_fault_mask",
    "control_wcet_us",
    "rx_crc_errors",
)


def parse_utc_timestamp(ts: str | datetime | None) -> datetime:
    """Parse an ISO-8601 UTC timestamp string or return current UTC time."""
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)
    if isinstance(ts, str) and ts.strip():
        try:
            cleaned = ts.strip()
            if cleaned.endswith("Z"):
                cleaned = cleaned[:-1] + "+00:00"
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as fixed-width ISO-8601 UTC with 'Z' suffix."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_telemetry_row(
    payload: dict[str, Any], recorded_at: datetime | None = None
) -> dict[str, Any]:
    """Extract the exact historian schema dict from an ingested telemetry payload."""
    dt = recorded_at or parse_utc_timestamp(payload.get("timestamp_utc"))
    diag = payload.get("diagnostics") if isinstance(payload.get("diagnostics"), dict) else {}
    return {
        "recorded_at": format_utc_iso(dt),
        "ts_ms": dt.timestamp() * 1000.0,
        "plant_time_ms": int(payload.get("plant_time_ms", 0)),
        "mcu_uptime_ms": int(payload.get("mcu_uptime_ms", 0)),
        "fsm_state": str(payload.get("fsm_state", "INIT")),
        "control_mode": str(payload.get("control_mode", "AUTO")),
        "pump_cmd": bool(payload.get("pump_cmd", False)),
        "valve_cmd": bool(payload.get("valve_cmd", False)),
        "level_pct": float(payload.get("level_pct", 0.0)),
        "raw_level_pct": float(payload.get("raw_level_pct", 0.0)),
        "volume_l": float(payload.get("volume_l", 0.0)),
        "dlevel_dt_lps": float(payload.get("dlevel_dt_lps", 0.0)),
        "inflow_lps": float(payload.get("inflow_lps", 0.0)),
        "outflow_lps": float(payload.get("outflow_lps", 0.0)),
        "pressure_kpa": float(payload.get("pressure_kpa", 0.0)),
        "setpoint_pct": float(payload.get("setpoint_pct", 60.0)),
        "active_fault_mask": int(payload.get("active_fault_mask", 0)),
        "latched_fault_mask": int(payload.get("latched_fault_mask", 0)),
        "control_wcet_us": float(
            diag.get("control_wcet_us", payload.get("control_wcet_us", 0.0))
        ),
        "rx_crc_errors": int(
            diag.get("rx_crc_errors", payload.get("rx_crc_errors", 0))
        ),
    }


def downsample_extrema(
    points: list[dict[str, Any]], max_points: int
) -> list[dict[str, Any]]:
    """Downsample chronological trend points to <= max_points preserving min/max extrema.

    Uses Min-Max bucketing on `level_pct` so pressure/level spikes and troughs are
    never averaged away in industrial trend charts.
    """
    n = len(points)
    if max_points <= 0 or n <= max_points:
        return points
    if max_points == 1:
        return [points[-1]]
    if max_points == 2:
        return [points[0], points[-1]]
    if max_points == 3:
        return [points[0], points[n // 2], points[-1]]

    # Reserve slots for the first and last point; each middle bucket emits up to 2 points (min & max)
    num_buckets = (max_points - 2) // 2
    middle = points[1:-1]
    m = len(middle)
    bucket_size = m / num_buckets

    result: list[dict[str, Any]] = [points[0]]
    for b in range(num_buckets):
        start_idx = int(b * bucket_size)
        end_idx = int((b + 1) * bucket_size)
        if b == num_buckets - 1:
            end_idx = m
        if start_idx >= end_idx:
            continue
        bucket = middle[start_idx:end_idx]
        min_idx = 0
        max_idx = 0
        min_val = bucket[0]["level_pct"]
        max_val = bucket[0]["level_pct"]
        for i, pt in enumerate(bucket):
            v = pt["level_pct"]
            if v < min_val:
                min_val = v
                min_idx = i
            if v > max_val:
                max_val = v
                max_idx = i
        if min_idx == max_idx:
            result.append(bucket[min_idx])
        elif min_idx < max_idx:
            result.append(bucket[min_idx])
            result.append(bucket[max_idx])
        else:
            result.append(bucket[max_idx])
            result.append(bucket[min_idx])

    result.append(points[-1])
    return result[:max_points]


class HistorianBuffer:
    """Durable store-and-forward historian with SQLite WAL spool + PostgreSQL batch flusher.

    Guarantees ZERO dropped rows during PostgreSQL disconnects:
    1. Every ingested sample is immediately persisted to local SQLite WAL spool AND
       appended to an in-memory rolling ring buffer (default 3600 samples = 6 min @ 10 Hz).
    2. Background flusher drains batches in strict FIFO (`seq_id ASC`) order to PostgreSQL.
    3. Spooled rows are deleted from SQLite ONLY AFTER PostgreSQL `COMMIT` succeeds.
    4. Lock separation ensures `enqueue()` never blocks on PostgreSQL network timeouts.
    """

    def __init__(
        self,
        db: DatabaseManager,
        settings: Settings,
        on_reconnect: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._on_reconnect = on_reconnect

        self._spool_path = Path(settings.spool_db_path)
        self._sqlite: aiosqlite.Connection | None = None
        self._spool_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()

        self._ring_buffer: deque[dict[str, Any]] = deque(
            maxlen=settings.historian_ring_size
        )

        # Publicly observable resilience counters
        self._db_connected: bool = False
        self._buffered_rows: int = 0
        self._total_ingested: int = 0
        self._total_flushed: int = 0
        self._dropped_rows: int = 0

        self._running: bool = False
        self._flusher_task: asyncio.Task[None] | None = None
        self._last_error_log_ts: float = 0.0
        self._last_db_activity_ts: float = 0.0

    @property
    def db_connected(self) -> bool:
        return self._db_connected

    @property
    def buffered_rows(self) -> int:
        return self._buffered_rows

    @property
    def total_ingested(self) -> int:
        return self._total_ingested

    @property
    def total_flushed(self) -> int:
        return self._total_flushed

    @property
    def dropped_rows(self) -> int:
        return self._dropped_rows

    def get_status(self) -> dict[str, Any]:
        """Return historian metrics matching docs/INTERFACE_CONTRACT.md verbatim."""
        return {
            "db_connected": self._db_connected,
            "buffered_rows": self._buffered_rows,
            "total_ingested": self._total_ingested,
            "total_flushed": self._total_flushed,
            "dropped_rows": self._dropped_rows,
        }

    async def start(self) -> None:
        """Open SQLite WAL spool, recover any pre-existing spooled rows, and start flusher."""
        self._spool_path.parent.mkdir(parents=True, exist_ok=True)
        self._sqlite = await aiosqlite.connect(str(self._spool_path))
        await self._sqlite.execute("PRAGMA journal_mode=WAL;")
        await self._sqlite.execute("PRAGMA synchronous=NORMAL;")
        await self._sqlite.execute("PRAGMA busy_timeout=5000;")
        await self._sqlite.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_spool (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        await self._sqlite.commit()

        async with self._spool_lock:
            cursor = await self._sqlite.execute("SELECT COUNT(*) FROM telemetry_spool")
            row = await cursor.fetchone()
            await cursor.close()
            self._buffered_rows = int(row[0]) if row else 0

        # Check initial DB connectivity
        if self._db.schema_initialized:
            self._db_connected = True
        else:
            self._db_connected = await self._db.ping()
            if self._db_connected:
                await self._db.ensure_initialized()

        self._last_db_activity_ts = time.monotonic()
        self._running = True
        self._flusher_task = asyncio.create_task(
            self._flush_loop(), name="historian-flusher"
        )
        logger.info(
            "HistorianBuffer started (spool=%s, recovered_rows=%d, db_connected=%s)",
            self._spool_path,
            self._buffered_rows,
            self._db_connected,
        )

    async def stop(self) -> None:
        """Flush remaining spooled rows if DB is reachable, stop background loop, and close SQLite."""
        self._running = False
        self._wake_event.set()
        if self._flusher_task is not None:
            self._flusher_task.cancel()
            try:
                await self._flusher_task
            except asyncio.CancelledError:
                pass
            self._flusher_task = None

        # Best-effort final drain on graceful shutdown
        if self._sqlite is not None and self._buffered_rows > 0:
            try:
                await self.drain_all()
            except Exception:
                pass

        if self._sqlite is not None:
            await self._sqlite.close()
            self._sqlite = None

    async def enqueue(
        self, payload: dict[str, Any], recorded_at: datetime | None = None
    ) -> dict[str, Any]:
        """Persist a telemetry sample to SQLite WAL spool and ring buffer immediately."""
        row = normalize_telemetry_row(payload, recorded_at=recorded_at)
        self._ring_buffer.append(row)

        if self._sqlite is None:
            raise RuntimeError("HistorianBuffer has not been started")

        serialized = json.dumps(row, separators=(",", ":"))
        async with self._spool_lock:
            await self._sqlite.execute(
                "INSERT INTO telemetry_spool (recorded_at, payload_json) VALUES (?, ?)",
                (row["recorded_at"], serialized),
            )
            await self._sqlite.commit()
            self._total_ingested += 1
            self._buffered_rows += 1

        if (
            self._db_connected
            and self._buffered_rows >= self._settings.historian_batch_size
        ):
            self._wake_event.set()

        return row

    async def flush_once(self, batch_size: int | None = None) -> int:
        """Flush up to `batch_size` FIFO spooled rows to PostgreSQL atomically.

        Deletes rows from SQLite ONLY AFTER PostgreSQL commit succeeds.
        Returns number of rows committed in this batch (0 on empty spool or DB outage).
        """
        if self._sqlite is None:
            return 0

        limit = batch_size or (
            self._settings.historian_drain_batch_size
            if self._buffered_rows > self._settings.historian_batch_size
            else self._settings.historian_batch_size
        )

        async with self._flush_lock:
            # 1. Read FIFO batch from SQLite without holding lock across network I/O
            async with self._spool_lock:
                cursor = await self._sqlite.execute(
                    "SELECT seq_id, recorded_at, payload_json "
                    "FROM telemetry_spool ORDER BY seq_id ASC LIMIT ?",
                    (limit,),
                )
                fetched = await cursor.fetchall()
                await cursor.close()

            if not fetched:
                # Periodically probe DB connectivity when idle or recovering
                now_mono = time.monotonic()
                probe_interval = 0.5 if not self._db_connected else 2.0
                if (now_mono - self._last_db_activity_ts) >= probe_interval:
                    was_connected = self._db_connected
                    ok = await self._db.ping()
                    self._last_db_activity_ts = now_mono
                    if ok:
                        if not self._db.schema_initialized:
                            ok = await self._db.ensure_initialized()
                        self._db_connected = ok
                        if ok and not was_connected:
                            logger.info("PostgreSQL historian connection restored.")
                            await self._fire_reconnect_hook()
                    else:
                        if was_connected:
                            logger.warning("PostgreSQL historian connectivity lost.")
                            await self._db.dispose()
                        self._db_connected = False
                return 0

            seq_ids: list[int] = []
            pg_rows: list[dict[str, Any]] = []
            for seq_id, recorded_at_iso, payload_json in fetched:
                seq_ids.append(int(seq_id))
                data = json.loads(payload_json)
                pg_rows.append(
                    {
                        "recorded_at": parse_utc_timestamp(
                            data.get("recorded_at", recorded_at_iso)
                        ),
                        "plant_time_ms": int(data["plant_time_ms"]),
                        "mcu_uptime_ms": int(data["mcu_uptime_ms"]),
                        "fsm_state": str(data["fsm_state"]),
                        "control_mode": str(data["control_mode"]),
                        "pump_cmd": bool(data["pump_cmd"]),
                        "valve_cmd": bool(data["valve_cmd"]),
                        "level_pct": float(data["level_pct"]),
                        "raw_level_pct": float(data["raw_level_pct"]),
                        "volume_l": float(data["volume_l"]),
                        "dlevel_dt_lps": float(data["dlevel_dt_lps"]),
                        "inflow_lps": float(data["inflow_lps"]),
                        "outflow_lps": float(data["outflow_lps"]),
                        "pressure_kpa": float(data["pressure_kpa"]),
                        "setpoint_pct": float(data["setpoint_pct"]),
                        "active_fault_mask": int(data["active_fault_mask"]),
                        "latched_fault_mask": int(data["latched_fault_mask"]),
                        "control_wcet_us": float(data["control_wcet_us"]),
                        "rx_crc_errors": int(data["rx_crc_errors"]),
                    }
                )

            was_connected = self._db_connected
            # 2. Ensure schema initialized and commit batch atomically to PostgreSQL
            try:
                if not self._db.schema_initialized:
                    if not await self._db.ensure_initialized():
                        raise ConnectionError("PostgreSQL schema not initialized (DB offline)")

                async with self._db.session_factory() as session:
                    async with session.begin():
                        await session.execute(insert(TelemetrySample), pg_rows)
            except Exception as exc:
                self._db_connected = False
                self._last_db_activity_ts = time.monotonic()
                now_mono = time.monotonic()
                if now_mono - self._last_error_log_ts >= 5.0:
                    logger.warning(
                        "PostgreSQL flush failed (%s); preserving %d spooled rows in SQLite WAL",
                        exc,
                        self._buffered_rows,
                    )
                    self._last_error_log_ts = now_mono
                await self._db.dispose()
                return 0

            # 3. ONLY AFTER PostgreSQL commit succeeded: delete committed seq_ids from SQLite
            placeholders = ",".join("?" for _ in seq_ids)
            async with self._spool_lock:
                await self._sqlite.execute(
                    f"DELETE FROM telemetry_spool WHERE seq_id IN ({placeholders})",
                    seq_ids,
                )
                await self._sqlite.commit()
                cursor = await self._sqlite.execute("SELECT COUNT(*) FROM telemetry_spool")
                cnt_row = await cursor.fetchone()
                await cursor.close()
                self._buffered_rows = int(cnt_row[0]) if cnt_row else 0
                self._total_flushed += len(seq_ids)

            self._db_connected = True
            self._last_db_activity_ts = time.monotonic()
            if not was_connected:
                logger.info(
                    "PostgreSQL historian reconnected; flushed %d spooled rows (%d remaining).",
                    len(seq_ids),
                    self._buffered_rows,
                )
                await self._fire_reconnect_hook()

            return len(seq_ids)

    async def drain_all(self, max_batches: int = 200) -> int:
        """Drain all currently spooled rows into PostgreSQL until empty or DB fails."""
        total = 0
        for _ in range(max_batches):
            flushed = await self.flush_once(
                batch_size=self._settings.historian_drain_batch_size
            )
            if flushed <= 0:
                break
            total += flushed
            if self._buffered_rows == 0:
                break
        return total

    async def _fire_reconnect_hook(self) -> None:
        if self._on_reconnect is not None:
            try:
                await self._on_reconnect()
            except Exception as exc:
                logger.warning("Historian reconnect hook error: %s", exc)

    async def _flush_loop(self) -> None:
        """Background batch flusher with fast backoff on DB outage and rapid FIFO drain on recovery."""
        retry_delay = self._settings.historian_retry_min_s
        flush_interval_s = self._settings.historian_flush_interval_ms / 1000.0

        while self._running:
            try:
                flushed = await self.flush_once()
                if flushed > 0:
                    retry_delay = self._settings.historian_retry_min_s
                    # If backlog remains (catching up after outage), drain immediately without sleeping
                    if self._buffered_rows > 0:
                        await asyncio.sleep(0)
                        continue
                elif not self._db_connected:
                    # Wait with bounded fast retry backoff (0.5s .. 1.0s)
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(
                            self._wake_event.wait(), timeout=retry_delay
                        )
                    except asyncio.TimeoutError:
                        pass
                    retry_delay = min(
                        self._settings.historian_retry_max_s,
                        retry_delay + 0.25,
                    )
                    continue

                # Normal connected operation: wait for batch-size wakeup or 250 ms interval
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(), timeout=flush_interval_s
                    )
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Unexpected error in HistorianBuffer flush loop: %s", exc)
                await asyncio.sleep(self._settings.historian_retry_min_s)

    async def _read_unflushed_spool(self, cutoff_dt: datetime) -> list[dict[str, Any]]:
        """Read all un-flushed samples from SQLite spool with recorded_at >= cutoff_dt."""
        if self._sqlite is None:
            return []
        cutoff_iso = format_utc_iso(cutoff_dt)
        async with self._spool_lock:
            cursor = await self._sqlite.execute(
                "SELECT payload_json FROM telemetry_spool "
                "WHERE recorded_at >= ? ORDER BY seq_id ASC",
                (cutoff_iso,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
        result: list[dict[str, Any]] = []
        for (payload_json,) in rows:
            try:
                result.append(json.loads(payload_json))
            except Exception:
                continue
        return result

    async def query_samples(
        self, window_s: int = 300
    ) -> tuple[list[dict[str, Any]], str]:
        """Fetch merged chronological samples from PostgreSQL + un-flushed SQLite spool.

        Falls back seamlessly to SQLite spool + in-memory ring buffer if PostgreSQL is offline.
        Returns `(rows, source_label)`.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(1, window_s))
        pg_points: list[dict[str, Any]] = []
        source = "postgresql+buffer"

        try:
            async with self._db.session_factory() as session:
                stmt = (
                    select(TelemetrySample)
                    .where(TelemetrySample.recorded_at >= cutoff)
                    .order_by(TelemetrySample.recorded_at.asc(), TelemetrySample.id.asc())
                )
                result = await session.execute(stmt)
                for rec in result.scalars():
                    dt = parse_utc_timestamp(rec.recorded_at)
                    pg_points.append(
                        {
                            "recorded_at": format_utc_iso(dt),
                            "ts_ms": dt.timestamp() * 1000.0,
                            "plant_time_ms": rec.plant_time_ms,
                            "mcu_uptime_ms": rec.mcu_uptime_ms,
                            "fsm_state": rec.fsm_state,
                            "control_mode": rec.control_mode,
                            "pump_cmd": rec.pump_cmd,
                            "valve_cmd": rec.valve_cmd,
                            "level_pct": rec.level_pct,
                            "raw_level_pct": rec.raw_level_pct,
                            "volume_l": rec.volume_l,
                            "dlevel_dt_lps": rec.dlevel_dt_lps,
                            "inflow_lps": rec.inflow_lps,
                            "outflow_lps": rec.outflow_lps,
                            "pressure_kpa": rec.pressure_kpa,
                            "setpoint_pct": rec.setpoint_pct,
                            "active_fault_mask": rec.active_fault_mask,
                            "latched_fault_mask": rec.latched_fault_mask,
                            "control_wcet_us": rec.control_wcet_us,
                            "rx_crc_errors": rec.rx_crc_errors,
                        }
                    )
        except Exception as exc:
            logger.warning("PostgreSQL trend query failed (%s); falling back to local buffer", exc)
            source = "local_spool_ring_fallback"

        spool_points = await self._read_unflushed_spool(cutoff)

        if source == "local_spool_ring_fallback":
            cutoff_ms = cutoff.timestamp() * 1000.0
            ring_points = [
                pt for pt in list(self._ring_buffer) if pt.get("ts_ms", 0.0) >= cutoff_ms
            ]
            combined = ring_points + spool_points
        else:
            combined = pg_points + spool_points

        # Deduplicate while preserving strict chronological order
        seen: set[tuple[Any, ...]] = set()
        merged: list[dict[str, Any]] = []
        for pt in combined:
            key = (
                pt["recorded_at"],
                pt["plant_time_ms"],
                pt["mcu_uptime_ms"],
                round(float(pt["level_pct"]), 5),
            )
            if key not in seen:
                seen.add(key)
                merged.append(pt)

        merged.sort(key=lambda p: (p["recorded_at"], p["plant_time_ms"], p["mcu_uptime_ms"]))
        return merged, source

    async def query_trends(
        self, window_s: int = 300, max_points: int = 600
    ) -> dict[str, Any]:
        """Return extrema-preserving downsampled trend data."""
        samples, source = await self.query_samples(window_s=window_s)
        downsampled = downsample_extrema(samples, max_points=max_points)
        return {
            "window_s": window_s,
            "max_points": max_points,
            "total_samples": len(samples),
            "returned_points": len(downsampled),
            "source": source,
            "points": downsampled,
        }

    async def export_csv_chunks(self, window_s: int = 3600):
        """Async generator yielding RFC 4180 CSV chunks (CRLF line endings) with header."""
        samples, _ = await self.query_samples(window_s=window_s)

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(CSV_COLUMNS)
        yield buf.getvalue()

        chunk_size = 200
        for start in range(0, len(samples), chunk_size):
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\r\n")
            for row in samples[start : start + chunk_size]:
                writer.writerow([row.get(col, "") for col in CSV_COLUMNS])
            yield buf.getvalue()
