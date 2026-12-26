"""Tests for JWT authentication, RBAC enforcement, command confirmation, and Audit Logs."""

from __future__ import annotations

import pytest


async def _login(client, username: str, password: str) -> dict:
    resp = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    return resp


@pytest.mark.asyncio
async def test_seeded_users_login_and_me(async_client):
    """Default seeded accounts (operator, engineer, viewer) authenticate via HS256 JWT."""
    for username, password, expected_role in [
        ("operator", "scada123", "OPERATOR"),
        ("engineer", "eng123", "ENGINEER"),
        ("viewer", "view123", "VIEWER"),
    ]:
        resp = await _login(async_client, username, password)
        assert resp.status_code == 200
        data = resp.json()
        assert data["token_type"] == "bearer"
        assert data["username"] == username
        assert data["role"] == expected_role
        assert len(data["access_token"]) > 20

        me_resp = await async_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {data['access_token']}"},
        )
        assert me_resp.status_code == 200
        me = me_resp.json()
        assert me["username"] == username
        assert me["role"] == expected_role

    # Bad credentials -> 401
    bad_resp = await _login(async_client, "operator", "wrongpass")
    assert bad_resp.status_code == 401

    # Unauthenticated /api/auth/me -> 401
    no_auth = await async_client.get("/api/auth/me")
    assert no_auth.status_code == 401


@pytest.mark.asyncio
async def test_read_endpoints_open_for_hmi(async_client):
    """Read endpoints must work smoothly without blocking for HMI monitoring."""
    for path in [
        "/health",
        "/api/process/state",
        "/api/alarms",
        "/api/historian/status",
        "/api/historian/trends?window_s=60&max_points=100",
        "/api/historian/export.csv?window_s=60",
        "/api/diagnostics",
        "/api/audit?limit=10",
        "/api/sil/faults",
    ]:
        resp = await async_client.get(path)
        assert resp.status_code == 200, f"GET {path} returned {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_rbac_viewer_blocked_operator_and_engineer_allowed(async_client, mock_plant):
    """VIEWER is blocked (403) from all mutating endpoints; OPERATOR & ENGINEER are allowed."""
    viewer_token = (await _login(async_client, "viewer", "view123")).json()["access_token"]
    operator_token = (await _login(async_client, "operator", "scada123")).json()["access_token"]
    engineer_token = (await _login(async_client, "engineer", "eng123")).json()["access_token"]

    viewer_hdr = {"Authorization": f"Bearer {viewer_token}"}
    operator_hdr = {"Authorization": f"Bearer {operator_token}"}
    engineer_hdr = {"Authorization": f"Bearer {engineer_token}"}

    # Unauthenticated mutation -> 401
    unauth = await async_client.post("/api/commands/mode", json={"mode": "MANUAL"})
    assert unauth.status_code == 401

    # VIEWER blocked on commands and SIL fault injection -> 403
    assert (
        await async_client.post("/api/commands/mode", json={"mode": "MANUAL"}, headers=viewer_hdr)
    ).status_code == 403
    assert (
        await async_client.post(
            "/api/commands/pump",
            json={"action": "START", "confirmed": True},
            headers=viewer_hdr,
        )
    ).status_code == 403
    assert (
        await async_client.post(
            "/api/sil/faults/dry-supply", json={"enabled": True}, headers=viewer_hdr
        )
    ).status_code == 403

    # Raise an alarm via ingest so we can test alarm RBAC too
    from .conftest import make_telemetry

    await async_client.post(
        "/api/internal/ingest",
        json=make_telemetry(active_fault_mask=0x0001),
    )
    alarms = (await async_client.get("/api/alarms")).json()
    alarm_id = alarms[0]["id"]

    # VIEWER blocked from ACK / SHELVE
    assert (
        await async_client.post(
            f"/api/alarms/{alarm_id}/ack", json={"note": "nope"}, headers=viewer_hdr
        )
    ).status_code == 403
    assert (
        await async_client.post(
            f"/api/alarms/{alarm_id}/shelve",
            json={"duration_minutes": 5, "reason": "nope"},
            headers=viewer_hdr,
        )
    ).status_code == 403

    # OPERATOR allowed on commands, alarm ACK, and SIL faults
    mode_resp = await async_client.post(
        "/api/commands/mode", json={"mode": "MANUAL"}, headers=operator_hdr
    )
    assert mode_resp.status_code == 200
    assert mode_resp.json()["ok"] is True

    ack_resp = await async_client.post(
        f"/api/alarms/{alarm_id}/ack",
        json={"note": "Operator investigating dry run"},
        headers=operator_hdr,
    )
    assert ack_resp.status_code == 200
    assert ack_resp.json()["state"] == "ACK_ACTIVE"
    assert ack_resp.json()["acked_by"] == "operator"

    # ENGINEER allowed on SHELVE / UNSHELVE / SIL fault injection
    shelve_resp = await async_client.post(
        f"/api/alarms/{alarm_id}/shelve",
        json={"duration_minutes": 10, "reason": "Pump maintenance"},
        headers=engineer_hdr,
    )
    assert shelve_resp.status_code == 200
    assert shelve_resp.json()["state"] == "SHELVED"

    unshelve_resp = await async_client.post(
        f"/api/alarms/{alarm_id}/unshelve", headers=engineer_hdr
    )
    assert unshelve_resp.status_code == 200
    assert unshelve_resp.json()["state"] == "ACK_ACTIVE"

    sil_resp = await async_client.post(
        "/api/sil/faults/dry-supply", json={"enabled": True}, headers=engineer_hdr
    )
    assert sil_resp.status_code == 200
    assert mock_plant.active_faults["dry_supply"] is True


@pytest.mark.asyncio
async def test_manual_pump_valve_confirmation_and_audit_log_persistence(async_client, mock_plant):
    """Manual pump/valve require confirmed=true; every action persists in PostgreSQL audit_logs."""
    token = (await _login(async_client, "operator", "scada123")).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # confirmed=False rejected with 400 and NOT sent to Plant
    unconf_pump = await async_client.post(
        "/api/commands/pump",
        json={"action": "START", "confirmed": False},
        headers=headers,
    )
    assert unconf_pump.status_code == 400
    assert len(mock_plant.received_commands) == 0

    unconf_valve = await async_client.post(
        "/api/commands/valve",
        json={"action": "OPEN", "confirmed": False},
        headers=headers,
    )
    assert unconf_valve.status_code == 400
    assert len(mock_plant.received_commands) == 0

    # confirmed=True forwarded with exact OP_CMD codes
    ok_pump = await async_client.post(
        "/api/commands/pump",
        json={"action": "START", "confirmed": True},
        headers=headers,
    )
    assert ok_pump.status_code == 200
    assert ok_pump.json()["ack_status_name"] == "OK"

    ok_valve = await async_client.post(
        "/api/commands/valve",
        json={"action": "OPEN", "confirmed": True},
        headers=headers,
    )
    assert ok_valve.status_code == 200
    assert mock_plant.received_commands[0] == {"cmd_type": 2, "param_u8": 1, "param_f32": 0.0}
    assert mock_plant.received_commands[1] == {"cmd_type": 3, "param_u8": 1, "param_f32": 0.0}

    # Verify audit trail persisted and retrievable via GET /api/audit
    audit_resp = await async_client.get("/api/audit?limit=50")
    assert audit_resp.status_code == 200
    logs = audit_resp.json()
    actions = [(e["username"], e["role"], e["action"], e["result"]) for e in logs]

    assert ("operator", "OPERATOR", "CMD_MANUAL_PUMP", "REJECTED_UNCONFIRMED") in actions
    assert ("operator", "OPERATOR", "CMD_MANUAL_VALVE", "REJECTED_UNCONFIRMED") in actions
    assert ("operator", "OPERATOR", "CMD_MANUAL_PUMP", "OK") in actions
    assert ("operator", "OPERATOR", "CMD_MANUAL_VALVE", "OK") in actions
    assert ("operator", "OPERATOR", "AUTH_LOGIN", "OK") in actions
