"""Comprehensive tests for Tier 3 SCADA OTA REST API, RBAC, validation, audit trail & WS."""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app

from .conftest import MockPlantBridge, TEST_DATABASE_URL, make_telemetry


def _make_valid_arm_bin(size: int = 2048, tag_byte: int = 0x5A) -> bytes:
    """Create a synthetic STM32F407VG Active Slot binary passing ARM vector table checks."""
    buf = bytearray(size)
    # Initial SP in SRAM (0x20020000), Reset_Handler in Active Slot (0x08020101, Thumb bit=1)
    struct.pack_into("<II", buf, 0, 0x2002_0000, 0x0802_0101)
    for idx in range(8, size):
        buf[idx] = (tag_byte + idx * 17) & 0xFF
    return bytes(buf)


async def _login_headers(async_client, username: str, password: str) -> dict[str, str]:
    resp = await async_client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_ota_status_safety_gate_and_release_discovery(
    async_client, test_settings: Settings, mock_plant: MockPlantBridge
) -> None:
    """GET /api/ota/status returns MCU state, dynamic safety gate, flash map, and releases."""
    releases_dir = Path(test_settings.footprint_json_path).parent / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    fw_v100 = _make_valid_arm_bin(size=2048, tag_byte=0x10)
    fw_v110 = _make_valid_arm_bin(size=2560, tag_byte=0x22)
    fw_bad = _make_valid_arm_bin(size=1024, tag_byte=0x99)
    (releases_dir / "tank_controller_v1.0.0.bin").write_bytes(fw_v100)
    (releases_dir / "tank_controller_v1.1.0.bin").write_bytes(fw_v110)
    (releases_dir / "tank_controller_bad_rollback.bin").write_bytes(fw_bad)

    # 1. Before any telemetry arrives -> safe_to_apply is False
    resp0 = await async_client.get("/api/ota/status")
    assert resp0.status_code == 200
    data0 = resp0.json()
    assert data0["plant_reachable"] is True
    assert data0["mcu_online"] is True
    assert data0["active_version"] == "1.0.0"
    assert data0["ota_state"] == "CONFIRMED"
    assert data0["safe_to_apply"] is False
    assert "bootloader" in data0["flash_layout"]
    assert "active_slot" in data0["flash_layout"]
    assert "staging_slot" in data0["flash_layout"]
    assert "backup_slot" in data0["flash_layout"]

    rel_by_name = {r["name"]: r for r in data0["releases"]}
    assert set(rel_by_name.keys()) == {
        "tank_controller_v1.0.0.bin",
        "tank_controller_v1.1.0.bin",
        "tank_controller_bad_rollback.bin",
    }
    r110 = rel_by_name["tank_controller_v1.1.0.bin"]
    assert r110["version"] == "1.1.0"
    assert r110["size_bytes"] == len(fw_v110)
    assert r110["crc32"] == (zlib.crc32(fw_v110) & 0xFFFFFFFF)
    assert r110["sha256"] == hashlib.sha256(fw_v110).hexdigest()
    assert r110["sha256_prefix"] == hashlib.sha256(fw_v110).hexdigest()[:16]
    assert r110["valid_vector_table"] is True
    assert r110["is_test_rollback"] is False
    assert rel_by_name["tank_controller_bad_rollback.bin"]["is_test_rollback"] is True

    # 2. AUTO_IDLE + actuators OFF -> safe_to_apply is True
    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(fsm_state="AUTO_IDLE", pump_cmd=False, valve_cmd=False),
    )
    assert (await async_client.get("/api/ota/status")).json()["safe_to_apply"] is True

    # 3. AUTO_FILLING + pump ON -> safe_to_apply is False
    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(fsm_state="AUTO_FILLING", pump_cmd=True, valve_cmd=False),
    )
    st_fill = (await async_client.get("/api/ota/status")).json()
    assert st_fill["safe_to_apply"] is False
    assert "P-101 ON" in st_fill["safety_reason"]

    # 4. MANUAL_OVERRIDE + actuators OFF -> safe_to_apply is False (not AUTO_IDLE/FAULT_LATCHED)
    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(fsm_state="MANUAL_OVERRIDE", pump_cmd=False, valve_cmd=False),
    )
    assert (await async_client.get("/api/ota/status")).json()["safe_to_apply"] is False

    # 5. FAULT_LATCHED + actuators OFF -> safe_to_apply is True
    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(fsm_state="FAULT_LATCHED", pump_cmd=False, valve_cmd=False),
    )
    assert (await async_client.get("/api/ota/status")).json()["safe_to_apply"] is True


@pytest.mark.asyncio
async def test_ota_rbac_and_confirmation_guard(async_client, test_settings: Settings) -> None:
    """Verify unauthenticated 401, VIEWER 403, confirmed=false 400, and audit trail entries."""
    releases_dir = Path(test_settings.footprint_json_path).parent / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    fw = _make_valid_arm_bin(1024)
    (releases_dir / "tank_controller_v1.1.0.bin").write_bytes(fw)

    # Unauthenticated -> 401
    assert (
        await async_client.post(
            "/api/ota/flash-release",
            json={"release_name": "tank_controller_v1.1.0.bin", "confirmed": True},
        )
    ).status_code == 401
    assert (await async_client.post("/api/ota/abort")).status_code == 401
    assert (
        await async_client.post(
            "/api/ota/upload",
            files={"file": ("fw.bin", fw, "application/octet-stream")},
            data={"version": "1.2.0", "confirmed": "true", "apply_now": "true"},
        )
    ).status_code == 401

    # VIEWER -> 403 on all mutating OTA endpoints
    viewer_hdr = await _login_headers(async_client, "viewer", "view123")
    assert (
        await async_client.post(
            "/api/ota/flash-release",
            json={"release_name": "tank_controller_v1.1.0.bin", "confirmed": True},
            headers=viewer_hdr,
        )
    ).status_code == 403
    assert (await async_client.post("/api/ota/abort", headers=viewer_hdr)).status_code == 403
    assert (
        await async_client.post(
            "/api/ota/upload",
            files={"file": ("fw.bin", fw, "application/octet-stream")},
            data={"version": "1.2.0", "confirmed": "true", "apply_now": "true"},
            headers=viewer_hdr,
        )
    ).status_code == 403

    # OPERATOR with confirmed=false -> 400 + REJECTED_UNCONFIRMED in audit_logs
    op_hdr = await _login_headers(async_client, "operator", "scada123")
    r_unconf_rel = await async_client.post(
        "/api/ota/flash-release",
        json={"release_name": "tank_controller_v1.1.0.bin", "confirmed": False},
        headers=op_hdr,
    )
    assert r_unconf_rel.status_code == 400

    r_unconf_up = await async_client.post(
        "/api/ota/upload",
        files={"file": ("custom.bin", fw, "application/octet-stream")},
        data={"version": "1.2.0", "confirmed": "false", "apply_now": "true"},
        headers=op_hdr,
    )
    assert r_unconf_up.status_code == 400

    logs = (await async_client.get("/api/audit?limit=20")).json()
    rejected = [(row["action"], row["result"]) for row in logs]
    assert ("OTA_FLASH_RELEASE", "REJECTED_UNCONFIRMED") in rejected
    assert ("OTA_UPLOAD_START", "REJECTED_UNCONFIRMED") in rejected


@pytest.mark.asyncio
async def test_ota_upload_validation_flash_release_abort_and_audit(
    async_client, test_settings: Settings, mock_plant: MockPlantBridge
) -> None:
    """Verify ARM validation, size limits, upload/release forwarding, 409 busy, abort, and audit."""
    releases_dir = Path(test_settings.footprint_json_path).parent / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    fw_v110 = _make_valid_arm_bin(size=3072, tag_byte=0x77)
    (releases_dir / "tank_controller_v1.1.0.bin").write_bytes(fw_v110)

    eng_hdr = await _login_headers(async_client, "engineer", "eng123")

    # 1. Oversized (> 128 KB) image rejected with 400
    oversized = _make_valid_arm_bin(size=1024) + b"\xff" * 131_072
    r_big = await async_client.post(
        "/api/ota/upload",
        files={"file": ("too_big.bin", oversized, "application/octet-stream")},
        data={"version": "1.2.0", "confirmed": "true", "apply_now": "true"},
        headers=eng_hdr,
    )
    assert r_big.status_code == 400
    assert "128 KB" in r_big.json()["detail"]

    # 2. Invalid ARM vector table rejected with 400
    bad_vec = b"\x00" * 1024
    r_vec = await async_client.post(
        "/api/ota/upload",
        files={"file": ("bad_vec.bin", bad_vec, "application/octet-stream")},
        data={"version": "1.2.0", "confirmed": "true", "apply_now": "true"},
        headers=eng_hdr,
    )
    assert r_vec.status_code == 400

    # 3. Path traversal in release_name rejected with 400; missing release -> 404
    assert (
        await async_client.post(
            "/api/ota/flash-release",
            json={"release_name": "../../etc/passwd", "confirmed": True},
            headers=eng_hdr,
        )
    ).status_code == 400
    assert (
        await async_client.post(
            "/api/ota/flash-release",
            json={"release_name": "does_not_exist.bin", "confirmed": True},
            headers=eng_hdr,
        )
    ).status_code == 404

    # 4. Valid multipart upload starts OTA transfer and logs OTA_UPLOAD_START
    custom_fw = _make_valid_arm_bin(size=2048, tag_byte=0x33)
    r_up = await async_client.post(
        "/api/ota/upload",
        files={"file": ("custom_v1.2.0.bin", custom_fw, "application/octet-stream")},
        data={"version": "v1.2.0", "confirmed": "true", "apply_now": "true"},
        headers=eng_hdr,
    )
    assert r_up.status_code == 200
    up_body = r_up.json()
    assert up_body["ok"] is True
    assert up_body["version"] == "1.2.0"
    assert up_body["size_bytes"] == len(custom_fw)
    assert up_body["sha256_prefix"] == hashlib.sha256(custom_fw).hexdigest()[:16]
    assert isinstance(up_body["audit_id"], int)

    # 5. Concurrent flash while transfer active returns 409 Conflict
    r_busy = await async_client.post(
        "/api/ota/flash-release",
        json={"release_name": "tank_controller_v1.1.0.bin", "confirmed": True},
        headers=eng_hdr,
    )
    assert r_busy.status_code == 409

    # 6. Abort cancels active transfer and logs OTA_ABORT
    r_abort = await async_client.post("/api/ota/abort", headers=eng_hdr)
    assert r_abort.status_code == 200
    assert r_abort.json()["status"]["phase"] == "ABORTED"

    # 7. Flash pre-built release succeeds (by exact filename) and logs OTA_FLASH_RELEASE
    r_rel = await async_client.post(
        "/api/ota/flash-release",
        json={
            "release_name": "tank_controller_v1.1.0.bin",
            "confirmed": True,
            "apply_now": True,
        },
        headers=eng_hdr,
    )
    assert r_rel.status_code == 200
    rel_body = r_rel.json()
    assert rel_body["ok"] is True
    assert rel_body["release_name"] == "tank_controller_v1.1.0.bin"
    assert rel_body["version"] == "1.1.0"
    assert rel_body["size_bytes"] == len(fw_v110)

    # Verify audit trail recorded every OTA event accurately
    logs = (await async_client.get("/api/audit?limit=30")).json()
    action_results = {(row["action"], row["result"]) for row in logs}
    assert ("OTA_UPLOAD_START", "REJECTED_INVALID_IMAGE") in action_results
    assert ("OTA_UPLOAD_START", "OK") in action_results
    assert ("OTA_FLASH_RELEASE", "REJECTED_BUSY") in action_results
    assert ("OTA_ABORT", "OK") in action_results
    assert ("OTA_FLASH_RELEASE", "OK") in action_results


def test_websocket_telemetry_includes_compact_ota_status(tmp_path: Path) -> None:
    """/ws/telemetry emits non-breaking compact 'ota' object alongside telemetry/alarms/historian."""
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        plant_url="http://mock-plant:8001",
        spool_db_path=str(tmp_path / "ws_ota_spool.db"),
        footprint_json_path=str(tmp_path / "footprint.json"),
        ws_broadcast_hz=10.0,
    )
    mock_plant = MockPlantBridge()
    plant_client = mock_plant.create_client()
    app = create_app(settings=settings, plant_http_client=plant_client)

    with TestClient(app) as client:
        # Refresh OTA cache via status call
        assert client.get("/api/ota/status").status_code == 200

        with client.websocket_connect("/ws/telemetry") as ws_sub:
            msg = ws_sub.receive_json()
            assert msg["type"] == "telemetry"
            assert "ota" in msg
            ota = msg["ota"]
            assert ota["active_version"] == "1.0.0"
            assert ota["ota_state"] == "CONFIRMED"
            assert ota["in_progress"] is False
            assert ota["safe_to_apply"] is False

            # Ingest SAFE AUTO_IDLE telemetry -> WS frame updates ota.safe_to_apply to True
            client.post(
                "/api/internal/ingest",
                json=make_telemetry(fsm_state="AUTO_IDLE", pump_cmd=False, valve_cmd=False),
            )
            msg2 = ws_sub.receive_json()
            assert msg2["ota"]["safe_to_apply"] is True
            assert msg2["ota"]["active_version"] == "1.0.0"
