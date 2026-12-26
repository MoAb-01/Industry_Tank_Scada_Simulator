"""Tier 3: FastAPI SCADA Backend, PostgreSQL Historian, ISA-18.2 Alarms, Auth & 10 Hz WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .alarm_engine import (
    AlarmEngine,
    AlarmNotFoundError,
    AlarmTransitionError,
)
from .audit import AuditLogger
from .auth import AuthenticatedUser, AuthService, get_current_user, require_roles
from .config import Settings
from .db import DatabaseManager
from .historian_buffer import HistorianBuffer, parse_utc_timestamp
from .schemas import (
    AlarmAckRequest,
    AlarmResponse,
    AlarmShelveRequest,
    AuditLogResponse,
    DrySupplyFaultRequest,
    EstopCommandRequest,
    HistorianStatusResponse,
    LoginResponse,
    ModeCommandRequest,
    PipeBurstFaultRequest,
    PumpCommandRequest,
    ResetFaultCommandRequest,
    ResetPlantRequest,
    SensorFreezeFaultRequest,
    SensorSpikeFaultRequest,
    SetpointCommandRequest,
    TelemetryIngest,
    ThresholdsCommandRequest,
    UartCorruptionFaultRequest,
    UserInfo,
    ValveCommandRequest,
)
from .ota import OtaService, create_ota_router, resolve_default_releases_dir
from .ws_manager import TelemetryWSManager

logger = logging.getLogger(__name__)

# Command opcodes matching docs/INTERFACE_CONTRACT.md Section 3 (OP_CMD)
CMD_SET_MODE = 1
CMD_MANUAL_PUMP = 2
CMD_MANUAL_VALVE = 3
CMD_SET_SETPOINT = 4
CMD_SET_THRESHOLDS = 5
CMD_ACK_AND_RESET = 6
CMD_EMERGENCY_STOP = 7

OPERATOR_OR_ENGINEER = require_roles({"OPERATOR", "ENGINEER"})


class ScadaRuntimeState:
    """Mutable live runtime state shared across HTTP and WebSocket handlers."""

    def __init__(self) -> None:
        self.started_mono: float = time.monotonic()
        self.latest_telemetry: dict[str, Any] | None = None
        self.latest_recorded_at: datetime | None = None
        self.latest_ingest_ts_ms: float | None = None
        self.last_state_signature: tuple[Any, ...] | None = None
        self.thresholds: dict[str, float] = {
            "ll": 10.0,
            "l": 30.0,
            "h": 80.0,
            "hh": 92.0,
        }


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return None


def _read_firmware_footprint(path_str: str) -> dict[str, Any] | None:
    path = Path(path_str)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse firmware footprint JSON at %s: %s", path, exc)
        return None


def create_app(
    settings: Settings | None = None,
    plant_http_client: httpx.AsyncClient | None = None,
    alarm_now_fn=None,
    ota_releases_dir: str | Path | None = None,
) -> FastAPI:
    """Application factory creating a fully wired SCADA FastAPI instance."""
    cfg = settings or Settings()

    auth_service = AuthService(cfg)
    db_manager = DatabaseManager(cfg, auth_service=auth_service)
    alarm_engine = AlarmEngine(db=db_manager, now_fn=alarm_now_fn)
    audit_logger = AuditLogger(db=db_manager)
    runtime = ScadaRuntimeState()
    releases_path = (
        Path(ota_releases_dir)
        if ota_releases_dir is not None
        else resolve_default_releases_dir(cfg.footprint_json_path)
    )
    ota_service = OtaService(releases_dir=releases_path, plant_url=cfg.plant_url)

    async def _on_db_reconnect() -> None:
        await alarm_engine.sync_pending_to_db()
        await audit_logger.sync_pending()

    historian = HistorianBuffer(
        db=db_manager,
        settings=cfg,
        on_reconnect=_on_db_reconnect,
    )

    def _build_ws_snapshot() -> dict[str, Any]:
        telem = runtime.latest_telemetry
        return {
            "type": "telemetry",
            "server_ts_ms": round(time.time() * 1000.0, 3),
            "plant_ingest_monotonic_ms": (
                telem.get("plant_ingest_monotonic_ms") if telem else None
            ),
            "telemetry": telem,
            "alarms": alarm_engine.get_open_alarms_sync(),
            "historian": historian.get_status(),
            "ota": ota_service.get_compact_ws_status(telem),
        }

    ws_manager = TelemetryWSManager(
        snapshot_builder=_build_ws_snapshot,
        broadcast_hz=cfg.ws_broadcast_hz,
    )

    owns_http_client = plant_http_client is None

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        http_client = plant_http_client or httpx.AsyncClient(
            base_url=cfg.plant_url.rstrip("/"),
            timeout=httpx.Timeout(cfg.plant_timeout_s),
        )
        application.state.http_client = http_client

        # Graceful startup even if PostgreSQL is temporarily down
        await db_manager.init_db()
        await alarm_engine.load_from_db()
        await historian.start()
        await ws_manager.start()

        shelf_watcher_running = True

        async def _shelf_watcher() -> None:
            while shelf_watcher_running:
                try:
                    await asyncio.sleep(1.0)
                    changed = await alarm_engine.check_shelf_expirations()
                    if changed:
                        await ws_manager.broadcast_snapshot()
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("Alarm shelf watcher error: %s", exc)

        async def _ota_watcher() -> None:
            last_sig: tuple[Any, ...] | None = None
            while shelf_watcher_running:
                try:
                    interval = 0.25 if ota_service.in_progress else 3.0
                    await asyncio.sleep(interval)
                    if not shelf_watcher_running:
                        break
                    if not ota_service.in_progress and ws_manager.client_count == 0:
                        continue
                    query_mcu = (
                        not ota_service.in_progress
                        and ota_service.active_version == "unknown"
                    )
                    status_dict, reachable = await ota_service.refresh_from_plant(
                        http_client, query_mcu=query_mcu
                    )
                    if reachable:
                        sig = (
                            status_dict.get("in_progress"),
                            status_dict.get("phase"),
                            status_dict.get("percent"),
                            status_dict.get("active_version"),
                            status_dict.get("ota_state"),
                            status_dict.get("rollback_count"),
                            status_dict.get("error"),
                        )
                        if sig != last_sig:
                            last_sig = sig
                            await ws_manager.broadcast_snapshot()
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("OTA watcher error: %s", exc)

        watcher_task = asyncio.create_task(_shelf_watcher(), name="alarm-shelf-watcher")
        ota_watcher_task = asyncio.create_task(_ota_watcher(), name="ota-status-watcher")
        try:
            yield
        finally:
            shelf_watcher_running = False
            for bg_task in (watcher_task, ota_watcher_task):
                bg_task.cancel()
                try:
                    await bg_task
                except asyncio.CancelledError:
                    pass
            await ws_manager.stop()
            await historian.stop()
            if owns_http_client:
                await http_client.aclose()
            await db_manager.dispose()

    app = FastAPI(
        title="TK-101 Industrial Tank SCADA Backend",
        version="1.0.0",
        description=(
            "Tier 3 FastAPI SCADA Backend with PostgreSQL 16 Zero-Drop Historian, "
            "ISA-18.2 Alarm Management, JWT/RBAC Auth, Audit Trail, and 10 Hz WebSockets."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_origin_regex=r".*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Expose services on app.state for dependencies and test inspection
    app.state.settings = cfg
    app.state.auth_service = auth_service
    app.state.db = db_manager
    app.state.alarm_engine = alarm_engine
    app.state.audit_logger = audit_logger
    app.state.historian = historian
    app.state.ws_manager = ws_manager
    app.state.runtime = runtime
    app.state.ota_service = ota_service

    app.include_router(
        create_ota_router(
            ota_service=ota_service,
            audit_logger=audit_logger,
            get_latest_telemetry=lambda: runtime.latest_telemetry,
            broadcast_ws=ws_manager.broadcast_snapshot,
        )
    )

    # -----------------------------------------------------------------------
    # Shared helpers
    # -----------------------------------------------------------------------

    async def _ingest_telemetry_payload(raw_data: dict[str, Any]) -> dict[str, Any]:
        model = TelemetryIngest.model_validate(raw_data)
        payload = model.model_dump()
        recorded_at = parse_utc_timestamp(payload.get("timestamp_utc"))

        # Track latest thresholds from telemetry
        th = payload.get("thresholds")
        if isinstance(th, dict):
            for k in ("ll", "l", "h", "hh"):
                if k in th and th[k] is not None:
                    runtime.thresholds[k] = float(th[k])

        state_sig = (
            payload.get("fsm_state"),
            payload.get("control_mode"),
            bool(payload.get("pump_cmd")),
            bool(payload.get("valve_cmd")),
            int(payload.get("active_fault_mask", 0)),
            int(payload.get("latched_fault_mask", 0)),
        )
        state_changed = runtime.last_state_signature != state_sig
        runtime.last_state_signature = state_sig
        runtime.latest_telemetry = payload
        runtime.latest_recorded_at = recorded_at
        runtime.latest_ingest_ts_ms = time.time() * 1000.0

        # 1. Enqueue into zero-drop SQLite WAL + ring buffer
        await historian.enqueue(payload, recorded_at=recorded_at)

        # 2. Evaluate ISA-18.2 alarm state machine
        alarm_changed = await alarm_engine.process_telemetry(payload)

        # 3. Push immediately over /ws/telemetry for sub-ms glass latency
        await ws_manager.notify_telemetry_ingested(
            force_immediate=(state_changed or alarm_changed)
        )
        return payload

    async def _forward_plant_command(
        *,
        user: AuthenticatedUser,
        request: Request,
        action: str,
        target: str,
        cmd_type: int,
        param_u8: int,
        param_f32: float,
        details: dict[str, Any],
    ) -> dict[str, Any]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        plant_payload = {
            "cmd_type": cmd_type,
            "param_u8": param_u8,
            "param_f32": float(param_f32),
        }
        client_ip = _client_ip(request)
        try:
            resp = await http_client.post("/command", json=plant_payload)
            resp.raise_for_status()
            plant_ack = resp.json()
        except httpx.HTTPStatusError as exc:
            err_result = f"PLANT_HTTP_{exc.response.status_code}"
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={**details, "plant_payload": plant_payload, "error": exc.response.text},
                result=err_result,
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Plant SIL Bridge returned HTTP {exc.response.status_code}",
            ) from exc
        except httpx.RequestError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={**details, "plant_payload": plant_payload, "error": str(exc)},
                result="PLANT_UNREACHABLE",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Plant SIL Bridge unreachable at {cfg.plant_url}",
            ) from exc

        ack_name = str(plant_ack.get("ack_status_name", "OK" if plant_ack.get("ok") else "REJECTED"))
        audit_entry = await audit_logger.record(
            username=user.username,
            role=user.role,
            action=action,
            target=target,
            details={**details, "plant_ack": plant_ack},
            result=ack_name,
            client_ip=client_ip,
        )
        return {
            **plant_ack,
            "command": action,
            "audit_id": audit_entry["id"],
        }

    async def _forward_sil_post(
        *,
        user: AuthenticatedUser,
        request: Request,
        plant_path: str,
        action: str,
        target: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        client_ip = _client_ip(request)
        try:
            resp = await http_client.post(plant_path, json=payload)
            resp.raise_for_status()
            plant_data = resp.json() if resp.content else {"ok": True}
        except httpx.HTTPStatusError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={"payload": payload, "error": exc.response.text},
                result=f"PLANT_HTTP_{exc.response.status_code}",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Plant SIL Bridge returned HTTP {exc.response.status_code}",
            ) from exc
        except httpx.RequestError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={"payload": payload, "error": str(exc)},
                result="PLANT_UNREACHABLE",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Plant SIL Bridge unreachable at {cfg.plant_url}",
            ) from exc

        audit_entry = await audit_logger.record(
            username=user.username,
            role=user.role,
            action=action,
            target=target,
            details={"payload": payload, "response": plant_data},
            result="OK",
            client_ip=client_ip,
        )
        return {
            "ok": True,
            "plant_response": plant_data,
            "audit_id": audit_entry["id"],
        }

    # -----------------------------------------------------------------------
    # Health & Auth Endpoints
    # -----------------------------------------------------------------------

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, Any]:
        hist_status = historian.get_status()
        return {
            "status": "ok",
            "db_connected": hist_status["db_connected"],
            "historian": hist_status,
            "ws_clients": ws_manager.client_count,
            "ingest_connected": ws_manager.ingest_connections > 0,
            "has_telemetry": runtime.latest_telemetry is not None,
            "server_ts_ms": round(time.time() * 1000.0, 3),
        }

    @app.post("/api/auth/login", response_model=LoginResponse, tags=["auth"])
    async def login(request: Request) -> LoginResponse:
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type:
            form = await request.form()
            username = str(form.get("username", "")).strip()
            password = str(form.get("password", ""))
        else:
            try:
                body = await request.json()
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Invalid JSON login payload",
                ) from exc
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))

        if not username or not password:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password",
            )

        user = await auth_service.authenticate_user(
            username, password, db_manager.session_factory
        )
        client_ip = _client_ip(request)
        if user is None:
            await audit_logger.record(
                username=username,
                role="UNKNOWN",
                action="AUTH_LOGIN",
                target="auth",
                details={"username": username},
                result="DENIED",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = auth_service.create_access_token(user)
        await audit_logger.record(
            username=user.username,
            role=user.role,
            action="AUTH_LOGIN",
            target="auth",
            details={"username": user.username, "role": user.role},
            result="OK",
            client_ip=client_ip,
        )
        return LoginResponse(
            access_token=token,
            token_type="bearer",
            username=user.username,
            role=user.role,
        )

    @app.get("/api/auth/me", response_model=UserInfo, tags=["auth"])
    async def auth_me(user: AuthenticatedUser = Depends(get_current_user)) -> UserInfo:
        return UserInfo(id=user.id, username=user.username, role=user.role)

    # -----------------------------------------------------------------------
    # Tier 2 -> Tier 3 Telemetry Ingestion (REST + WebSocket)
    # -----------------------------------------------------------------------

    @app.post("/api/internal/ingest", tags=["ingest"])
    async def internal_ingest(telemetry: TelemetryIngest) -> dict[str, Any]:
        await _ingest_telemetry_payload(telemetry.model_dump())
        return {
            "ok": True,
            "server_ts_ms": round(time.time() * 1000.0, 3),
            "historian": historian.get_status(),
        }

    @app.websocket("/ws/ingest")
    async def ws_ingest(websocket: WebSocket) -> None:
        await websocket.accept()
        ws_manager.ingest_connections += 1
        try:
            while True:
                message = await websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                raw_text = message.get("text")
                raw_bytes = message.get("bytes")
                if raw_text is None and raw_bytes is not None:
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
                if not raw_text:
                    continue
                if raw_text == "ping":
                    await websocket.send_text("pong")
                    continue
                try:
                    data = json.loads(raw_text)
                    if isinstance(data, dict):
                        await _ingest_telemetry_payload(data)
                except Exception as exc:
                    logger.warning("Malformed frame received on /ws/ingest: %s", exc)
        except WebSocketDisconnect:
            pass
        finally:
            ws_manager.ingest_connections = max(0, ws_manager.ingest_connections - 1)

    # -----------------------------------------------------------------------
    # Real-Time Client Stream (10 Hz + On-Change) & Process Snapshot
    # -----------------------------------------------------------------------

    @app.websocket("/ws/telemetry")
    async def ws_telemetry(websocket: WebSocket) -> None:
        await ws_manager.connect(websocket)
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("text") == "ping":
                    await websocket.send_text("pong")
        except WebSocketDisconnect:
            pass
        finally:
            await ws_manager.disconnect(websocket)

    @app.get("/api/process/state", tags=["process"])
    async def get_process_state() -> dict[str, Any]:
        telem = runtime.latest_telemetry
        return {
            "server_ts_ms": round(time.time() * 1000.0, 3),
            "plant_ingest_monotonic_ms": (
                telem.get("plant_ingest_monotonic_ms") if telem else None
            ),
            "connected": telem is not None,
            "telemetry": telem,
            "alarms": alarm_engine.get_open_alarms_sync(),
            "historian": historian.get_status(),
            "ota": ota_service.get_compact_ws_status(telem),
        }

    # -----------------------------------------------------------------------
    # Operator Commands (RBAC: OPERATOR / ENGINEER, audited, forwarded to Plant)
    # -----------------------------------------------------------------------

    @app.post("/api/commands/mode", tags=["commands"])
    async def command_mode(
        body: ModeCommandRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        param_u8 = 0 if body.mode == "AUTO" else 1
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_SET_MODE",
            target="TK-101/MODE",
            cmd_type=CMD_SET_MODE,
            param_u8=param_u8,
            param_f32=0.0,
            details={"mode": body.mode},
        )

    @app.post("/api/commands/pump", tags=["commands"])
    async def command_pump(
        body: PumpCommandRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        if not body.confirmed:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="CMD_MANUAL_PUMP",
                target="P-101",
                details={"action": body.action, "confirmed": False},
                result="REJECTED_UNCONFIRMED",
                client_ip=_client_ip(request),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Manual pump operation requires explicit confirmation (confirmed=true).",
            )
        param_u8 = 1 if body.action == "START" else 0
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_MANUAL_PUMP",
            target="P-101",
            cmd_type=CMD_MANUAL_PUMP,
            param_u8=param_u8,
            param_f32=0.0,
            details={"action": body.action, "confirmed": True},
        )

    @app.post("/api/commands/valve", tags=["commands"])
    async def command_valve(
        body: ValveCommandRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        if not body.confirmed:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="CMD_MANUAL_VALVE",
                target="XV-101",
                details={"action": body.action, "confirmed": False},
                result="REJECTED_UNCONFIRMED",
                client_ip=_client_ip(request),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Manual valve operation requires explicit confirmation (confirmed=true).",
            )
        param_u8 = 1 if body.action == "OPEN" else 0
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_MANUAL_VALVE",
            target="XV-101",
            cmd_type=CMD_MANUAL_VALVE,
            param_u8=param_u8,
            param_f32=0.0,
            details={"action": body.action, "confirmed": True},
        )

    @app.post("/api/commands/setpoint", tags=["commands"])
    async def command_setpoint(
        body: SetpointCommandRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_SET_SETPOINT",
            target="TK-101/SP",
            cmd_type=CMD_SET_SETPOINT,
            param_u8=0,
            param_f32=body.setpoint_pct,
            details={"setpoint_pct": body.setpoint_pct},
        )

    @app.post("/api/commands/thresholds", tags=["commands"])
    async def command_thresholds(
        body: ThresholdsCommandRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        updates = body.model_dump(exclude_none=True)
        if not updates:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one threshold (ll, l, h, hh) must be provided.",
            )

        effective = {**runtime.thresholds, **updates}
        if not (0.0 <= effective["ll"] < effective["l"] < effective["h"] < effective["hh"] <= 100.0):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Thresholds must satisfy 0 <= ll < l < h < hh <= 100.",
            )

        index_map = {"ll": 0, "l": 1, "h": 2, "hh": 3}
        acks: dict[str, Any] = {}
        all_ok = True
        for key in ("ll", "l", "h", "hh"):
            if key not in updates:
                continue
            res = await _forward_plant_command(
                user=user,
                request=request,
                action="CMD_SET_THRESHOLDS",
                target=f"TK-101/THRESHOLD/{key.upper()}",
                cmd_type=CMD_SET_THRESHOLDS,
                param_u8=index_map[key],
                param_f32=float(updates[key]),
                details={"threshold": key, "value_pct": float(updates[key])},
            )
            acks[key] = res
            if res.get("ok"):
                runtime.thresholds[key] = float(updates[key])
            else:
                all_ok = False

        return {
            "ok": all_ok,
            "thresholds": dict(runtime.thresholds),
            "acks": acks,
        }

    @app.post("/api/commands/reset-fault", tags=["commands"])
    async def command_reset_fault(
        request: Request,
        body: ResetFaultCommandRequest | None = None,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        reason = body.reason if body else None
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_ACK_AND_RESET",
            target="TK-101/INTERLOCKS",
            cmd_type=CMD_ACK_AND_RESET,
            param_u8=0,
            param_f32=0.0,
            details={"reason": reason},
        )

    @app.post("/api/commands/estop", tags=["commands"])
    async def command_estop(
        request: Request,
        body: EstopCommandRequest | None = None,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        reason = body.reason if body else None
        return await _forward_plant_command(
            user=user,
            request=request,
            action="CMD_EMERGENCY_STOP",
            target="TK-101/ESTOP",
            cmd_type=CMD_EMERGENCY_STOP,
            param_u8=1,
            param_f32=0.0,
            details={"reason": reason},
        )

    # -----------------------------------------------------------------------
    # ISA-18.2 Alarm Endpoints
    # -----------------------------------------------------------------------

    @app.get("/api/alarms", response_model=list[AlarmResponse], tags=["alarms"])
    async def list_alarms(
        active_only: bool = Query(default=False),
        state: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        alarms = await alarm_engine.list_alarms(active_only=active_only, limit=limit)
        if state:
            target_state = state.upper()
            alarms = [a for a in alarms if a["state"] == target_state]
        return alarms

    @app.post("/api/alarms/{alarm_id}/ack", response_model=AlarmResponse, tags=["alarms"])
    async def ack_alarm(
        alarm_id: int,
        request: Request,
        body: AlarmAckRequest | None = None,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        note = body.note if body else None
        try:
            updated = await alarm_engine.acknowledge(
                alarm_id=alarm_id, username=user.username, note=note
            )
        except AlarmNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AlarmTransitionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        await audit_logger.record(
            username=user.username,
            role=user.role,
            action="ALARM_ACK",
            target=f"ALARM/{alarm_id}/{updated['code']}",
            details={"alarm_id": alarm_id, "code": updated["code"], "note": note, "new_state": updated["state"]},
            result="OK",
            client_ip=_client_ip(request),
        )
        await ws_manager.broadcast_snapshot()
        return updated

    @app.post("/api/alarms/{alarm_id}/shelve", response_model=AlarmResponse, tags=["alarms"])
    async def shelve_alarm(
        alarm_id: int,
        body: AlarmShelveRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        try:
            updated = await alarm_engine.shelve(
                alarm_id=alarm_id,
                username=user.username,
                duration_minutes=body.duration_minutes,
                reason=body.reason,
            )
        except AlarmNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AlarmTransitionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        await audit_logger.record(
            username=user.username,
            role=user.role,
            action="ALARM_SHELVE",
            target=f"ALARM/{alarm_id}/{updated['code']}",
            details={
                "alarm_id": alarm_id,
                "code": updated["code"],
                "duration_minutes": body.duration_minutes,
                "reason": body.reason,
                "shelved_until": updated["shelved_until"],
            },
            result="OK",
            client_ip=_client_ip(request),
        )
        await ws_manager.broadcast_snapshot()
        return updated

    @app.post("/api/alarms/{alarm_id}/unshelve", response_model=AlarmResponse, tags=["alarms"])
    async def unshelve_alarm(
        alarm_id: int,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        try:
            updated = await alarm_engine.unshelve(
                alarm_id=alarm_id, username=user.username
            )
        except AlarmNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AlarmTransitionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        await audit_logger.record(
            username=user.username,
            role=user.role,
            action="ALARM_UNSHELVE",
            target=f"ALARM/{alarm_id}/{updated['code']}",
            details={"alarm_id": alarm_id, "code": updated["code"], "new_state": updated["state"]},
            result="OK",
            client_ip=_client_ip(request),
        )
        await ws_manager.broadcast_snapshot()
        return updated

    # -----------------------------------------------------------------------
    # Historian & Audit Endpoints
    # -----------------------------------------------------------------------

    @app.get("/api/historian/trends", tags=["historian"])
    async def historian_trends(
        window_s: int = Query(default=300, ge=1, le=86400),
        max_points: int = Query(default=600, ge=1, le=5000),
    ) -> dict[str, Any]:
        return await historian.query_trends(window_s=window_s, max_points=max_points)

    @app.get("/api/historian/export.csv", tags=["historian"])
    async def historian_export_csv(
        window_s: int = Query(default=3600, ge=1, le=86400 * 7),
    ) -> StreamingResponse:
        return StreamingResponse(
            historian.export_csv_chunks(window_s=window_s),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="tk101_historian.csv"'
            },
        )

    @app.get(
        "/api/historian/status",
        response_model=HistorianStatusResponse,
        tags=["historian"],
    )
    async def historian_status() -> dict[str, Any]:
        return historian.get_status()

    @app.get("/api/audit", response_model=list[AuditLogResponse], tags=["audit"])
    async def get_audit_logs(
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return await audit_logger.list_logs(limit=limit)

    # -----------------------------------------------------------------------
    # Diagnostics Endpoint
    # -----------------------------------------------------------------------

    @app.get("/api/diagnostics", tags=["diagnostics"])
    async def get_diagnostics() -> dict[str, Any]:
        telem = runtime.latest_telemetry
        mcu_diag = telem.get("diagnostics", {}) if isinstance(telem, dict) else {}
        footprint = _read_firmware_footprint(cfg.footprint_json_path)
        return {
            "server_ts_ms": round(time.time() * 1000.0, 3),
            "backend_uptime_s": round(time.monotonic() - runtime.started_mono, 2),
            "ws_clients": ws_manager.client_count,
            "ingest_connected": ws_manager.ingest_connections > 0,
            "has_telemetry": telem is not None,
            "mcu": {
                "fsm_state": telem.get("fsm_state") if telem else "UNKNOWN",
                "mcu_uptime_ms": telem.get("mcu_uptime_ms", 0) if telem else 0,
                "plant_time_ms": telem.get("plant_time_ms", 0) if telem else 0,
                "pump_cycles": telem.get("pump_cycles", 0) if telem else 0,
                "pump_runtime_s": telem.get("pump_runtime_s", 0) if telem else 0,
                "valve_cycles": telem.get("valve_cycles", 0) if telem else 0,
                "valve_runtime_s": telem.get("valve_runtime_s", 0) if telem else 0,
                "anti_chatter_rem_s": telem.get("anti_chatter_rem_s", 0) if telem else 0,
                **mcu_diag,
            },
            "firmware_footprint": footprint,
            "historian": historian.get_status(),
            "alarms": alarm_engine.get_summary_counts(),
        }

    # -----------------------------------------------------------------------
    # SIL Fault Injection Proxy Endpoints (Tier 3 -> Tier 2 Plant Bridge)
    # -----------------------------------------------------------------------

    @app.get("/api/sil/faults", tags=["sil"])
    async def get_sil_faults(request: Request) -> dict[str, Any]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        try:
            resp = await http_client.get("/state")
            resp.raise_for_status()
            state_data = resp.json()
            return {
                "source": "plant",
                "active_faults": state_data.get("active_faults", {}),
                "protocol_stats": state_data.get("protocol_stats", {}),
            }
        except Exception:
            telem = runtime.latest_telemetry or {}
            return {
                "source": "telemetry_cache",
                "active_faults": telem.get("injected_faults", {}),
                "protocol_stats": {},
            }

    @app.post("/api/sil/faults/dry-supply", tags=["sil"])
    async def sil_fault_dry_supply(
        body: DrySupplyFaultRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/dry-supply",
            action="SIL_FAULT_DRY_SUPPLY",
            target="SIL/dry-supply",
            payload=body.model_dump(),
        )

    @app.post("/api/sil/faults/pipe-burst", tags=["sil"])
    async def sil_fault_pipe_burst(
        body: PipeBurstFaultRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/pipe-burst",
            action="SIL_FAULT_PIPE_BURST",
            target="SIL/pipe-burst",
            payload=body.model_dump(),
        )

    @app.post("/api/sil/faults/sensor-freeze", tags=["sil"])
    async def sil_fault_sensor_freeze(
        body: SensorFreezeFaultRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/sensor-freeze",
            action="SIL_FAULT_SENSOR_FREEZE",
            target="SIL/sensor-freeze",
            payload=body.model_dump(),
        )

    @app.post("/api/sil/faults/sensor-spike", tags=["sil"])
    async def sil_fault_sensor_spike(
        body: SensorSpikeFaultRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/sensor-spike",
            action="SIL_FAULT_SENSOR_SPIKE",
            target="SIL/sensor-spike",
            payload=body.model_dump(exclude_none=True),
        )

    @app.post("/api/sil/faults/uart-corruption", tags=["sil"])
    async def sil_fault_uart_corruption(
        body: UartCorruptionFaultRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/uart-corruption",
            action="SIL_FAULT_UART_CORRUPTION",
            target="SIL/uart-corruption",
            payload=body.model_dump(),
        )

    @app.post("/api/sil/faults/clear", tags=["sil"])
    async def sil_fault_clear(
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/faults/clear",
            action="SIL_FAULTS_CLEAR",
            target="SIL/clear",
            payload={},
        )

    @app.post("/api/sil/reset-plant", tags=["sil"])
    async def sil_reset_plant(
        request: Request,
        body: ResetPlantRequest | None = None,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        payload = body.model_dump(exclude_none=True) if body else {}
        return await _forward_sil_post(
            user=user,
            request=request,
            plant_path="/reset-plant",
            action="SIL_RESET_PLANT",
            target="SIL/reset-plant",
            payload=payload,
        )

    # Optional single-port static HMI serving (used in Docker / Hugging Face Spaces)
    if cfg.hmi_dist_dir:
        dist_path = Path(cfg.hmi_dist_dir).resolve()
        index_html = dist_path / "index.html"
        if index_html.is_file():
            assets_dir = dist_path / "assets"
            if assets_dir.is_dir():
                app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="hmi-assets")

            @app.get("/{full_path:path}", include_in_schema=False)
            async def serve_hmi_spa(full_path: str):
                if full_path.startswith("api/") or full_path.startswith("ws/"):
                    raise HTTPException(status_code=404, detail="Not found")
                if full_path:
                    candidate = (dist_path / full_path).resolve()
                    if candidate.is_file() and dist_path in candidate.parents:
                        return FileResponse(str(candidate))
                return FileResponse(str(index_html))

    return app


app = create_app()
