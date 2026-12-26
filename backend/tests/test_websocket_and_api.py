"""End-to-end tests for WebSockets (/ws/ingest -> /ws/telemetry), commands, diagnostics, and SIL proxy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app

from .conftest import MockPlantBridge, TEST_DATABASE_URL, make_telemetry


def test_websocket_ingest_to_telemetry_end_to_end(tmp_path: Path):
    """Streaming from /ws/ingest pushes sub-ms telemetry, alarms, and historian status to /ws/telemetry."""
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        plant_url="http://mock-plant:8001",
        spool_db_path=str(tmp_path / "ws_spool.db"),
        footprint_json_path=str(tmp_path / "footprint.json"),
        ws_broadcast_hz=10.0,
    )
    mock_plant = MockPlantBridge()
    plant_client = mock_plant.create_client()
    app = create_app(settings=settings, plant_http_client=plant_client)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/telemetry") as ws_sub:
            # Consume initial snapshot (telemetry=None before first ingest)
            init_msg = ws_sub.receive_json()
            assert init_msg["type"] == "telemetry"
            assert "server_ts_ms" in init_msg
            assert "historian" in init_msg

            with client.websocket_connect("/ws/ingest") as ws_pub:
                # 1. Send normal JSON text frame
                frame1 = make_telemetry(
                    plant_time_ms=1000,
                    level_pct=62.5,
                    fsm_state="AUTO_FILLING",
                    pump_cmd=True,
                    plant_ingest_monotonic_ms=98765.43,
                )
                ws_pub.send_text(json.dumps(frame1))

                msg1 = ws_sub.receive_json()
                assert msg1["type"] == "telemetry"
                assert isinstance(msg1["server_ts_ms"], float)
                assert msg1["plant_ingest_monotonic_ms"] == pytest.approx(98765.43)
                assert msg1["telemetry"]["level_pct"] == pytest.approx(62.5)
                assert msg1["telemetry"]["fsm_state"] == "AUTO_FILLING"
                assert msg1["telemetry"]["plant_ingest_monotonic_ms"] == pytest.approx(98765.43)
                assert msg1["historian"]["total_ingested"] >= 1
                assert msg1["historian"]["dropped_rows"] == 0

                # 2. Send binary UTF-8 JSON frame raising a CRITICAL fault (ERR_PUMP_DRY_RUN)
                frame2 = make_telemetry(
                    plant_time_ms=1100,
                    level_pct=62.5,
                    fsm_state="FAULT_LATCHED",
                    pump_cmd=False,
                    active_fault_mask=0x0001,
                    latched_fault_mask=0x0001,
                    active_faults=["ERR_PUMP_DRY_RUN"],
                    latched_faults=["ERR_PUMP_DRY_RUN"],
                    plant_ingest_monotonic_ms=98865.43,
                )
                ws_pub.send_bytes(json.dumps(frame2).encode("utf-8"))

                # Immediate on-change push includes the new CRITICAL UNACK_ACTIVE alarm!
                msg2 = ws_sub.receive_json()
                assert msg2["telemetry"]["fsm_state"] == "FAULT_LATCHED"
                assert len(msg2["alarms"]) == 1
                assert msg2["alarms"][0]["code"] == "ERR_PUMP_DRY_RUN"
                assert msg2["alarms"][0]["priority"] == "CRITICAL"
                assert msg2["alarms"][0]["state"] == "UNACK_ACTIVE"


@pytest.mark.asyncio
async def test_diagnostics_merges_mcu_footprint_and_historian(
    async_client, test_settings: Settings
):
    """GET /api/diagnostics merges live MCU diagnostics, firmware footprint.json, and historian."""
    footprint_path = Path(test_settings.footprint_json_path)
    footprint_data = {
        "flash_bytes": 42180,
        "flash_max_bytes": 1048576,
        "ram_bytes": 28640,
        "ram_max_bytes": 131072,
    }
    footprint_path.write_text(json.dumps(footprint_data), encoding="utf-8")

    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(plant_time_ms=5000, mcu_uptime_ms=4990, level_pct=58.0),
    )

    resp = await async_client.get("/api/diagnostics")
    assert resp.status_code == 200
    diag = resp.json()
    assert diag["has_telemetry"] is True
    assert diag["mcu"]["control_wcet_us"] == pytest.approx(45.0)
    assert diag["mcu"]["iwdg_ok"] is True
    assert diag["mcu"]["renode_connected"] is True
    assert diag["firmware_footprint"] == footprint_data
    assert diag["historian"]["dropped_rows"] == 0
    assert diag["alarms"]["total_open"] == 0


@pytest.mark.asyncio
async def test_all_commands_and_sil_fault_proxy_endpoints(async_client, mock_plant):
    """Verify every command opcode and SIL fault proxy route forwards properly and audits."""
    token = (
        await async_client.post(
            "/api/auth/login", json={"username": "engineer", "password": "eng123"}
        )
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Commands
    assert (
        await async_client.post(
            "/api/commands/setpoint", json={"setpoint_pct": 65.0}, headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/commands/thresholds",
            json={"ll": 12.0, "l": 28.0, "h": 78.0, "hh": 90.0},
            headers=headers,
        )
    ).status_code == 200
    # Invalid threshold ordering rejected
    assert (
        await async_client.post(
            "/api/commands/thresholds",
            json={"ll": 50.0, "l": 30.0},
            headers=headers,
        )
    ).status_code == 422
    assert (
        await async_client.post(
            "/api/commands/reset-fault", json={"reason": "Cleared dry run"}, headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/commands/estop", json={"reason": "Safety drill"}, headers=headers
        )
    ).status_code == 200

    cmd_types = [c["cmd_type"] for c in mock_plant.received_commands]
    # SET_SETPOINT(4), 4x SET_THRESHOLDS(5), ACK_AND_RESET(6), EMERGENCY_STOP(7)
    assert cmd_types == [4, 5, 5, 5, 5, 6, 7]

    # All SIL Fault Proxy endpoints
    assert (
        await async_client.post(
            "/api/sil/faults/dry-supply", json={"enabled": True}, headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/sil/faults/pipe-burst", json={"rate_lps": 4.5}, headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/sil/faults/sensor-freeze", json={"enabled": True}, headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/sil/faults/sensor-spike",
            json={"enabled": True, "magnitude_pct": 55.0, "duration_ms": 200},
            headers=headers,
        )
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/sil/faults/uart-corruption",
            json={"drop_rate": 0.05, "bit_flip_rate": 0.01},
            headers=headers,
        )
    ).status_code == 200

    faults_get = await async_client.get("/api/sil/faults")
    assert faults_get.status_code == 200
    assert faults_get.json()["active_faults"]["pipe_burst_lps"] == pytest.approx(4.5)

    assert (
        await async_client.post("/api/sil/faults/clear", headers=headers)
    ).status_code == 200
    assert (
        await async_client.post(
            "/api/sil/reset-plant", json={"initial_level_pct": 50.0}, headers=headers
        )
    ).status_code == 200

    paths_called = [p for p, _ in mock_plant.received_sil_calls]
    assert paths_called == [
        "/faults/dry-supply",
        "/faults/pipe-burst",
        "/faults/sensor-freeze",
        "/faults/sensor-spike",
        "/faults/uart-corruption",
        "/faults/clear",
        "/reset-plant",
    ]


@pytest.mark.asyncio
async def test_cors_headers_for_hmi_origins(async_client):
    """CORS must allow http://localhost:5173 and http://127.0.0.1:5173."""
    for origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
        resp = await async_client.options(
            "/api/process/state",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == origin

