"""Tier 2 FastAPI Service for Physics Plant, Fault Injector, and Renode SIL Bridge.

Implements every Tier 2 endpoint from docs/INTERFACE_CONTRACT.md on port 8001:
- GET  /health
- GET  /state
- POST /command
- POST /faults/dry-supply
- POST /faults/pipe-burst
- POST /faults/sensor-freeze
- POST /faults/sensor-spike
- POST /faults/uart-corruption
- POST /faults/clear
- POST /reset-plant
"""

from __future__ import annotations

import argparse
import base64
import binascii
import os
from contextlib import asynccontextmanager
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .ota_client import OtaBusyError
from .protocol import CmdAckStatus
from .sil_bridge import BridgeConfig, SILBridge


class CommandRequest(BaseModel):
    cmd_type: int = Field(..., ge=1, le=255)
    param_u8: int = Field(0, ge=0, le=255)
    param_f32: float = 0.0


class CommandResponse(BaseModel):
    ok: bool
    ack_status: int
    ack_status_name: str
    fsm_state: str
    cmd_id: int


class DrySupplyRequest(BaseModel):
    enabled: bool = True


class PipeBurstRequest(BaseModel):
    rate_lps: float = Field(..., ge=0.0)


class SensorFreezeRequest(BaseModel):
    enabled: bool = True


class SensorSpikeRequest(BaseModel):
    enabled: bool = True
    magnitude_pct: float = 55.0
    duration_ms: int = Field(200, ge=0)
    persistent: bool = False


class UartCorruptionRequest(BaseModel):
    drop_rate: float = Field(0.0, ge=0.0, le=1.0)
    bit_flip_rate: float = Field(0.0, ge=0.0, le=1.0)


class ClearFaultsRequest(BaseModel):
    reset_counters: bool = False


class ResetPlantRequest(BaseModel):
    initial_level_pct: float = Field(50.0, ge=0.0, le=100.0)


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def config_from_env() -> BridgeConfig:
    """Build BridgeConfig from environment variables."""
    no_renode = _env_bool("PLANT_NO_RENODE_CONNECT", False)
    no_backend = _env_bool("PLANT_NO_BACKEND_STREAM", False)
    seed_env = os.getenv("PLANT_SEED")
    return BridgeConfig(
        renode_host=os.getenv("RENODE_HOST", "127.0.0.1"),
        renode_uart_port=int(os.getenv("RENODE_UART_PORT", "3456")),
        connect_renode=not no_renode,
        backend_ws_url=os.getenv("BACKEND_WS_URL", "ws://127.0.0.1:8010/ws/ingest"),
        backend_http_url=os.getenv("BACKEND_HTTP_URL", "http://127.0.0.1:8010/api/internal/ingest"),
        enable_backend_stream=not no_backend,
        initial_level_pct=float(os.getenv("PLANT_INITIAL_LEVEL", "50.0")),
        seed=int(seed_env) if seed_env is not None else None,
    )


def create_app(
    bridge: Optional[SILBridge] = None,
    config: Optional[BridgeConfig] = None,
) -> FastAPI:
    """Create the Tier 2 Plant & SIL Bridge FastAPI application."""
    sil_bridge = bridge or SILBridge(config=config or config_from_env())

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await sil_bridge.start()
        try:
            yield
        finally:
            await sil_bridge.stop()

    application = FastAPI(
        title="Industrial Tank SIL Plant & Renode Bridge",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.bridge = sil_bridge

    @application.get("/health")
    async def get_health() -> dict[str, Any]:
        return sil_bridge.get_health()

    @application.get("/state")
    async def get_state() -> dict[str, Any]:
        return sil_bridge.get_state()

    @application.post("/command", response_model=CommandResponse)
    async def post_command(req: CommandRequest) -> CommandResponse:
        try:
            ack = await sil_bridge.send_command(
                cmd_type=req.cmd_type,
                param_u8=req.param_u8,
                param_f32=req.param_f32,
            )
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc

        return CommandResponse(
            ok=(ack.status == int(CmdAckStatus.OK)),
            ack_status=int(ack.status),
            ack_status_name=ack.status_name,
            fsm_state=ack.fsm_state_name,
            cmd_id=ack.cmd_id,
        )

    @application.post("/faults/dry-supply")
    async def post_fault_dry_supply(req: DrySupplyRequest) -> dict[str, Any]:
        status = sil_bridge.fault_injector.inject_dry_supply(enabled=req.enabled)
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/faults/pipe-burst")
    async def post_fault_pipe_burst(req: PipeBurstRequest) -> dict[str, Any]:
        status = sil_bridge.fault_injector.inject_pipe_burst(rate_lps=req.rate_lps)
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/faults/sensor-freeze")
    async def post_fault_sensor_freeze(req: SensorFreezeRequest) -> dict[str, Any]:
        status = sil_bridge.fault_injector.inject_sensor_freeze(enabled=req.enabled)
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/faults/sensor-spike")
    async def post_fault_sensor_spike(req: SensorSpikeRequest) -> dict[str, Any]:
        status = sil_bridge.fault_injector.inject_sensor_spike(
            enabled=req.enabled,
            magnitude_pct=req.magnitude_pct,
            duration_ms=req.duration_ms,
            persistent=req.persistent,
        )
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/faults/uart-corruption")
    async def post_fault_uart_corruption(req: UartCorruptionRequest) -> dict[str, Any]:
        status = sil_bridge.fault_injector.inject_uart_corruption(
            drop_rate=req.drop_rate,
            bit_flip_rate=req.bit_flip_rate,
        )
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/faults/clear")
    async def post_faults_clear(
        req: Optional[ClearFaultsRequest] = None,
    ) -> dict[str, Any]:
        reset_counters = req.reset_counters if req is not None else False
        status = sil_bridge.fault_injector.clear_all_faults(reset_counters=reset_counters)
        sil_bridge.notify_state_change()
        return {"ok": True, "active_faults": status}

    @application.post("/reset-plant")
    async def post_reset_plant(
        req: Optional[ResetPlantRequest] = None,
    ) -> dict[str, Any]:
        level_pct = req.initial_level_pct if req is not None else 50.0
        snap = sil_bridge.reset_plant(initial_level_pct=level_pct)
        return {
            "ok": True,
            "initial_level_pct": level_pct,
            "plant": snap.to_dict(),
        }

    @application.get("/ota/status")
    async def get_ota_status(
        query_mcu: bool = Query(default=True),
    ) -> dict[str, Any]:
        if query_mcu and not sil_bridge.ota_manager.in_progress and sil_bridge.renode_connected:
            await sil_bridge.ota_manager.query_mcu()
        return sil_bridge.ota_manager.get_status()

    @application.post("/ota/flash")
    async def post_ota_flash(
        request: Request,
        version: str = Query(default="1.0.0"),
        apply_now: bool = Query(default=True),
        wait: bool = Query(default=False),
        validate_vector_table: bool = Query(default=True),
    ) -> dict[str, Any]:
        content_type = request.headers.get("content-type", "").lower()
        target_version = version
        do_apply = apply_now
        do_wait = wait
        do_validate = validate_vector_table

        if "application/json" in content_type:
            try:
                body = await request.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
            if not isinstance(body, dict) or not body.get("firmware_b64"):
                raise HTTPException(
                    status_code=400,
                    detail="JSON payload must include non-empty 'firmware_b64' string",
                )
            try:
                firmware_bytes = base64.b64decode(str(body["firmware_b64"]), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail=f"Invalid base64 firmware payload: {exc}"
                ) from exc
            if "version" in body and body["version"] is not None:
                target_version = str(body["version"])
            if "apply_now" in body and body["apply_now"] is not None:
                do_apply = bool(body["apply_now"])
            if "wait" in body and body["wait"] is not None:
                do_wait = bool(body["wait"])
            if "validate_vector_table" in body and body["validate_vector_table"] is not None:
                do_validate = bool(body["validate_vector_table"])
        else:
            firmware_bytes = await request.body()
            if not firmware_bytes:
                raise HTTPException(
                    status_code=400, detail="Request body must contain firmware binary bytes"
                )

        try:
            task = await sil_bridge.ota_manager.start_flash(
                firmware_bytes,
                version=target_version,
                apply_now=do_apply,
                validate_vector_table=do_validate,
            )
        except OtaBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if do_wait:
            final_status = await task
            return {
                "ok": final_status.get("phase") == "COMPLETE",
                "started": True,
                "status": final_status,
            }

        return {
            "ok": True,
            "started": True,
            "status": sil_bridge.ota_manager.get_status(),
        }

    @application.post("/ota/abort")
    async def post_ota_abort() -> dict[str, Any]:
        status = await sil_bridge.ota_manager.abort()
        return {
            "ok": True,
            "status": status,
        }

    return application


# Default ASGI app for `uvicorn plant.server:app --port 8001`
app = create_app()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tier 2 Physics Plant & Renode SIL Bridge Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--renode-host", default=os.getenv("RENODE_HOST", "127.0.0.1"))
    parser.add_argument(
        "--renode-port",
        type=int,
        default=int(os.getenv("RENODE_UART_PORT", "3456")),
    )
    parser.add_argument(
        "--no-renode-connect",
        action="store_true",
        default=_env_bool("PLANT_NO_RENODE_CONNECT", False),
        help="Run physics plant server without connecting to Renode USART2 TCP port",
    )
    parser.add_argument(
        "--backend-ws-url",
        default=os.getenv("BACKEND_WS_URL", "ws://127.0.0.1:8010/ws/ingest"),
    )
    parser.add_argument(
        "--backend-http-url",
        default=os.getenv("BACKEND_HTTP_URL", "http://127.0.0.1:8010/api/internal/ingest"),
    )
    parser.add_argument(
        "--no-backend-stream",
        action="store_true",
        default=_env_bool("PLANT_NO_BACKEND_STREAM", False),
        help="Disable telemetry push to SCADA Backend",
    )
    parser.add_argument(
        "--initial-level",
        type=float,
        default=float(os.getenv("PLANT_INITIAL_LEVEL", "50.0")),
    )
    parser.add_argument("--seed", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    cfg = BridgeConfig(
        renode_host=args.renode_host,
        renode_uart_port=args.renode_port,
        connect_renode=not args.no_renode_connect,
        backend_ws_url=args.backend_ws_url,
        backend_http_url=args.backend_http_url,
        enable_backend_stream=not args.no_backend_stream,
        initial_level_pct=args.initial_level,
        seed=args.seed,
    )
    application = create_app(config=cfg)
    uvicorn.run(application, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
