"""Shared pytest fixtures for SCADA Backend tests with clean PostgreSQL hygiene."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

# Ensure `backend/` is importable regardless of pytest working directory
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Base  # noqa: E402

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://scada@127.0.0.1:5432/tank_scada_test",
)
_ADMIN_DATABASE_URL = "postgresql+asyncpg://scada@127.0.0.1:5432/postgres"
_TEST_DB_READY: set[str] = set()


async def _ensure_test_database(database_url: str) -> None:
    """Create isolated PostgreSQL test database once so pytest never collides with live stack."""
    if database_url in _TEST_DB_READY:
        return
    db_name = database_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if db_name and db_name != "tank_scada":
        admin_engine = create_async_engine(_ADMIN_DATABASE_URL, isolation_level="AUTOCOMMIT")
        try:
            async with admin_engine.connect() as conn:
                exists = await conn.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": db_name},
                )
                if not exists:
                    await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        finally:
            await admin_engine.dispose()
    _TEST_DB_READY.add(database_url)


async def clean_scada_tables(database_url: str = TEST_DATABASE_URL) -> None:
    """Truncate runtime tables (telemetry_samples, alarms, audit_logs) cleanly."""
    await _ensure_test_database(database_url)
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "TRUNCATE TABLE telemetry_samples, alarms, audit_logs "
                    "RESTART IDENTITY CASCADE"
                )
            )
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def clean_db_between_tests():
    """Ensure every test starts and ends with tidy PostgreSQL tables."""
    await clean_scada_tables()
    yield
    await clean_scada_tables()


def make_telemetry(
    *,
    plant_time_ms: int = 1000,
    mcu_uptime_ms: int = 1000,
    level_pct: float = 55.0,
    raw_level_pct: float | None = None,
    fsm_state: str = "AUTO_IDLE",
    control_mode: str = "AUTO",
    pump_cmd: bool = False,
    valve_cmd: bool = False,
    active_fault_mask: int = 0,
    latched_fault_mask: int = 0,
    active_faults: list[str] | None = None,
    latched_faults: list[str] | None = None,
    timestamp_utc: str | None = None,
    plant_ingest_monotonic_ms: float = 12345.67,
    setpoint_pct: float = 60.0,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Build a valid telemetry dict matching docs/INTERFACE_CONTRACT.md verbatim."""
    raw_lvl = raw_level_pct if raw_level_pct is not None else level_pct
    ts = timestamp_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {
        "timestamp_utc": ts,
        "plant_ingest_monotonic_ms": plant_ingest_monotonic_ms,
        "plant_time_ms": plant_time_ms,
        "mcu_uptime_ms": mcu_uptime_ms,
        "fsm_state": fsm_state,
        "control_mode": control_mode,
        "pump_cmd": pump_cmd,
        "valve_cmd": valve_cmd,
        "pump_actual_flow_lps": 12.0 if pump_cmd else 0.0,
        "level_pct": level_pct,
        "raw_level_pct": raw_lvl,
        "volume_l": level_pct * 10.0,
        "dlevel_dt_lps": 11.2 if pump_cmd else 0.0,
        "inflow_lps": 12.0 if pump_cmd else 0.0,
        "outflow_lps": 6.0 if valve_cmd else 0.0,
        "pressure_kpa": round(level_pct * 0.1962, 3),
        "setpoint_pct": setpoint_pct,
        "thresholds": thresholds or {"ll": 10.0, "l": 30.0, "h": 80.0, "hh": 92.0},
        "active_faults": active_faults or [],
        "latched_faults": latched_faults or [],
        "active_fault_mask": active_fault_mask,
        "latched_fault_mask": latched_fault_mask,
        "pump_cycles": 2,
        "pump_runtime_s": 45,
        "valve_cycles": 1,
        "valve_runtime_s": 15,
        "anti_chatter_rem_s": 0,
        "diagnostics": {
            "control_wcet_cycles": 3240,
            "control_last_cycles": 2880,
            "control_wcet_us": 45.0,
            "control_max_jitter_us": 8,
            "control_loop_count": 250,
            "rx_ok_frames": 1250,
            "rx_crc_errors": 0,
            "host_rx_ok_frames": 250,
            "host_rx_crc_errors": 0,
            "stack_hwm_safety": 310,
            "stack_hwm_control": 295,
            "stack_hwm_filter": 338,
            "stack_hwm_comms": 274,
            "iwdg_ok": True,
            "renode_connected": True,
        },
        "injected_faults": {
            "dry_supply": False,
            "pipe_burst_lps": 0.0,
            "sensor_freeze": False,
            "sensor_spike": False,
            "uart_drop_rate": 0.0,
            "uart_bit_flip_rate": 0.0,
        },
    }


class MockPlantBridge:
    """In-process mock of Tier 2 Plant & SIL Bridge using httpx.MockTransport."""

    def __init__(self) -> None:
        self.received_commands: list[dict[str, Any]] = []
        self.received_sil_calls: list[tuple[str, dict[str, Any]]] = []
        self.received_ota_calls: list[tuple[str, dict[str, Any]]] = []
        self.active_faults: dict[str, Any] = {
            "dry_supply": False,
            "pipe_burst_lps": 0.0,
            "sensor_freeze": False,
            "sensor_spike": False,
            "uart_drop_rate": 0.0,
            "uart_bit_flip_rate": 0.0,
        }
        self.ota_status: dict[str, Any] = {
            "in_progress": False,
            "phase": "IDLE",
            "bytes_sent": 0,
            "total_bytes": 0,
            "percent": 0.0,
            "chunks_sent": 0,
            "total_chunks": 0,
            "retries": 0,
            "target_version": None,
            "active_version": "1.0.0",
            "active_crc32": 0x12345678,
            "active_crc32_hex": "0x12345678",
            "active_sha256_prefix": "a1b2c3d4e5f60708",
            "ota_state": "CONFIRMED",
            "ota_state_code": 5,
            "boot_attempts": 1,
            "rollback_count": 0,
            "error": None,
            "elapsed_s": 0.0,
            "reboot_transition_s": None,
            "mcu_online": True,
        }
        self._cmd_id = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if path == "/command" and request.method == "POST":
            self._cmd_id += 1
            self.received_commands.append(body)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "ack_status": 0,
                    "ack_status_name": "OK",
                    "fsm_state": "MANUAL_OVERRIDE" if body.get("cmd_type") == 1 and body.get("param_u8") == 1 else "AUTO_IDLE",
                    "cmd_id": self._cmd_id,
                },
            )

        if path == "/state" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "plant": {"level_pct": 55.0},
                    "telemetry": {},
                    "active_faults": self.active_faults,
                    "protocol_stats": {"rx_ok": 100, "rx_crc_errors": 0},
                },
            )

        if path == "/ota/status" and request.method == "GET":
            return httpx.Response(200, json=dict(self.ota_status))

        if path == "/ota/flash" and request.method == "POST":
            self.received_ota_calls.append((path, body))
            if self.ota_status.get("in_progress"):
                return httpx.Response(409, json={"detail": "OTA transfer already in progress"})
            raw = base64.b64decode(body.get("firmware_b64", ""))
            crc = zlib.crc32(raw) & 0xFFFFFFFF
            sha_prefix = hashlib.sha256(raw).hexdigest()[:16]
            self.ota_status.update(
                {
                    "in_progress": True,
                    "phase": "TRANSFERRING",
                    "bytes_sent": 0,
                    "total_bytes": len(raw),
                    "percent": 0.0,
                    "chunks_sent": 0,
                    "total_chunks": max(1, (len(raw) + 95) // 96),
                    "retries": 0,
                    "target_version": body.get("version", "1.1.0"),
                    "ota_state": "RECEIVING",
                    "ota_state_code": 1,
                    "error": None,
                    "active_crc32": crc,
                    "active_crc32_hex": f"0x{crc:08X}",
                    "active_sha256_prefix": sha_prefix,
                }
            )
            return httpx.Response(
                200,
                json={"ok": True, "started": True, "status": dict(self.ota_status)},
            )

        if path == "/ota/abort" and request.method == "POST":
            self.received_ota_calls.append((path, body))
            self.ota_status.update(
                {
                    "in_progress": False,
                    "phase": "ABORTED",
                    "ota_state": "CONFIRMED",
                    "ota_state_code": 5,
                    "error": "OTA transfer aborted by operator",
                }
            )
            return httpx.Response(200, json={"ok": True, "status": dict(self.ota_status)})

        if path.startswith("/faults/") or path == "/reset-plant":
            self.received_sil_calls.append((path, body))
            if path == "/faults/dry-supply":
                self.active_faults["dry_supply"] = bool(body.get("enabled", False))
            elif path == "/faults/pipe-burst":
                self.active_faults["pipe_burst_lps"] = float(body.get("rate_lps", 0.0))
            elif path == "/faults/sensor-freeze":
                self.active_faults["sensor_freeze"] = bool(body.get("enabled", False))
            elif path == "/faults/sensor-spike":
                self.active_faults["sensor_spike"] = bool(body.get("enabled", False))
            elif path == "/faults/uart-corruption":
                self.active_faults["uart_drop_rate"] = float(body.get("drop_rate", 0.0))
                self.active_faults["uart_bit_flip_rate"] = float(body.get("bit_flip_rate", 0.0))
            elif path == "/faults/clear":
                for k in self.active_faults:
                    self.active_faults[k] = 0.0 if isinstance(self.active_faults[k], float) else False
            return httpx.Response(200, json={"ok": True, "active_faults": self.active_faults})

        return httpx.Response(404, json={"detail": f"Unknown mock path: {path}"})

    def create_client(self) -> httpx.AsyncClient:
        transport = httpx.MockTransport(self.handler)
        return httpx.AsyncClient(base_url="http://mock-plant:8001", transport=transport)


@pytest.fixture
def mock_plant() -> MockPlantBridge:
    return MockPlantBridge()


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        plant_url="http://mock-plant:8001",
        spool_db_path=str(tmp_path / "test_historian_spool.db"),
        footprint_json_path=str(tmp_path / "footprint.json"),
        historian_flush_interval_ms=100,
        historian_batch_size=25,
        historian_retry_min_s=0.1,
        historian_retry_max_s=0.2,
    )


@pytest_asyncio.fixture
async def scada_app(test_settings: Settings, mock_plant: MockPlantBridge):
    """Create and start a full FastAPI app instance with isolated spool & mock Plant."""
    plant_client = mock_plant.create_client()
    app = create_app(settings=test_settings, plant_http_client=plant_client)
    async with app.router.lifespan_context(app):
        yield app
    await plant_client.aclose()


@pytest_asyncio.fixture
async def async_client(scada_app):
    transport = httpx.ASGITransport(app=scada_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
