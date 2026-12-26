"""Tier 3 SCADA Over-The-Air (OTA) Firmware Update service and FastAPI routes.

Implements docs/INTERFACE_CONTRACT.md Section 5.5:
- GET  /api/ota/status        (MCU firmware/bootloader telemetry, safety gate, releases)
- POST /api/ota/upload        (RBAC OPERATOR/ENGINEER, confirmed=true, multipart .bin)
- POST /api/ota/flash-release (RBAC OPERATOR/ENGINEER, confirmed=true, pre-built release)
- POST /api/ota/abort         (RBAC OPERATOR/ENGINEER, abort active transfer)
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import struct
import zlib
from pathlib import Path
from typing import Any, Callable, Final

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status

from .audit import AuditLogger
from .auth import AuthenticatedUser, require_roles
from .schemas import OtaFlashLayout, OtaFlashReleaseRequest, OtaStatusResponse

logger = logging.getLogger(__name__)

# STM32F407VG Active Slot & SRAM bounds (docs/INTERFACE_CONTRACT.md Section 5.1)
OTA_MIN_IMAGE_SIZE: Final[int] = 256
OTA_MAX_IMAGE_SIZE: Final[int] = 131_072  # 128 KB
OTA_SRAM_START_ADDR: Final[int] = 0x2000_0000
OTA_SRAM_END_ADDR: Final[int] = 0x2002_0000
OTA_APP_BASE_ADDR: Final[int] = 0x0802_0000
OTA_APP_END_ADDR: Final[int] = 0x0804_0000

SAFE_OTA_FSM_STATES: Final[frozenset[str]] = frozenset({"AUTO_IDLE", "FAULT_LATCHED"})

FLASH_LAYOUT_DICT: Final[dict[str, str]] = OtaFlashLayout().model_dump()

_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)", re.IGNORECASE)

OPERATOR_OR_ENGINEER = require_roles({"OPERATOR", "ENGINEER"})


def default_plant_ota_status() -> dict[str, Any]:
    """Return baseline idle OtaProgress dictionary when Plant has not yet reported."""
    return {
        "in_progress": False,
        "phase": "IDLE",
        "bytes_sent": 0,
        "total_bytes": 0,
        "percent": 0.0,
        "chunks_sent": 0,
        "total_chunks": 0,
        "retries": 0,
        "target_version": None,
        "active_version": "unknown",
        "active_crc32": 0,
        "active_crc32_hex": "0x00000000",
        "active_sha256_prefix": "0000000000000000",
        "ota_state": "IDLE",
        "ota_state_code": 0,
        "boot_attempts": 0,
        "rollback_count": 0,
        "error": None,
        "elapsed_s": 0.0,
        "reboot_transition_s": None,
        "mcu_online": False,
    }


def validate_arm_vector_table(firmware_bytes: bytes) -> tuple[bool, str]:
    """Validate firmware binary size <= 128 KB and STM32F407VG ARM Cortex-M4 vector table."""
    size = len(firmware_bytes)
    if size < OTA_MIN_IMAGE_SIZE:
        return False, f"Firmware image too small ({size} bytes < {OTA_MIN_IMAGE_SIZE} bytes minimum)"
    if size > OTA_MAX_IMAGE_SIZE:
        return False, f"Firmware image too large ({size} bytes > {OTA_MAX_IMAGE_SIZE} bytes 128 KB limit)"

    initial_sp, reset_handler = struct.unpack_from("<II", firmware_bytes, 0)
    if not (OTA_SRAM_START_ADDR <= initial_sp <= OTA_SRAM_END_ADDR) or (initial_sp & 0x3) != 0:
        return (
            False,
            f"Invalid ARM Cortex-M4 initial SP 0x{initial_sp:08X} "
            f"(expected 4B-aligned in 0x{OTA_SRAM_START_ADDR:08X}..0x{OTA_SRAM_END_ADDR:08X})",
        )
    if (reset_handler & 1) == 0:
        return False, f"Invalid ARM Reset_Handler 0x{reset_handler:08X} (Thumb bit missing)"
    reset_addr = reset_handler & ~1
    if not (OTA_APP_BASE_ADDR <= reset_addr < OTA_APP_END_ADDR):
        return (
            False,
            f"Invalid ARM Reset_Handler 0x{reset_handler:08X} "
            f"(expected inside Active Slot 0x{OTA_APP_BASE_ADDR:08X}..0x{OTA_APP_END_ADDR:08X})",
        )
    return True, "OK"


def normalize_semver(version: str) -> str:
    """Validate and normalize semantic version ('v1.2.3' or '1.2.3' -> '1.2.3')."""
    text = version.strip()
    if text.lower().startswith("v"):
        text = text[1:]
    parts = text.split(".")
    if len(parts) != 3:
        raise ValueError(f"Invalid firmware version '{version}' (expected MAJOR.MINOR.PATCH)")
    nums: list[int] = []
    for part in parts:
        if not part.isdigit():
            raise ValueError(f"Invalid numeric version component '{part}' in '{version}'")
        val = int(part)
        if not (0 <= val <= 255):
            raise ValueError(f"Version component {val} exceeds 255 in '{version}'")
        nums.append(val)
    return f"{nums[0]}.{nums[1]}.{nums[2]}"


def extract_version_from_filename(filename: str) -> str:
    """Extract normalized MAJOR.MINOR.PATCH from filename, falling back to '0.0.0'."""
    match = _SEMVER_RE.search(filename)
    if not match:
        return "0.0.0"
    try:
        return normalize_semver(f"{match.group(1)}.{match.group(2)}.{match.group(3)}")
    except ValueError:
        return "0.0.0"


def compute_firmware_digest(firmware_bytes: bytes) -> dict[str, Any]:
    """Compute size, IEEE CRC-32, and SHA-256 digests for a firmware image."""
    size_bytes = len(firmware_bytes)
    crc32_val = zlib.crc32(firmware_bytes) & 0xFFFFFFFF
    sha256_hex = hashlib.sha256(firmware_bytes).hexdigest()
    return {
        "size_bytes": size_bytes,
        "size_kb": round(size_bytes / 1024.0, 2),
        "crc32": crc32_val,
        "crc32_hex": f"0x{crc32_val:08X}",
        "sha256": sha256_hex,
        "sha256_prefix": sha256_hex[:16],
    }


def evaluate_safety_gate(telemetry: dict[str, Any] | None) -> tuple[bool, str]:
    """Evaluate industrial OTA safety gate: !pump_cmd && !valve_cmd && fsm in (AUTO_IDLE, FAULT_LATCHED)."""
    if not isinstance(telemetry, dict):
        return False, "INTERLOCK BLOCKED (NO LIVE MCU TELEMETRY)"

    pump_cmd = bool(telemetry.get("pump_cmd", False))
    valve_cmd = bool(telemetry.get("valve_cmd", False))
    fsm_state = str(telemetry.get("fsm_state", "UNKNOWN"))

    safe = (not pump_cmd) and (not valve_cmd) and (fsm_state in SAFE_OTA_FSM_STATES)
    if safe:
        return True, f"SAFE TO APPLY (P-101 OFF, XV-101 CLOSED, FSM={fsm_state})"

    blockers: list[str] = []
    if pump_cmd:
        blockers.append("P-101 ON")
    if valve_cmd:
        blockers.append("XV-101 OPEN")
    if fsm_state not in SAFE_OTA_FSM_STATES:
        blockers.append(f"FSM={fsm_state}")
    detail = ", ".join(blockers) if blockers else f"FSM={fsm_state}"
    return False, f"INTERLOCK BLOCKED ({detail} — STOP ACTUATORS BEFORE APPLY)"


def discover_releases(releases_dir: Path) -> list[dict[str, Any]]:
    """Discover compiled STM32F4 release .bin binaries with CRC-32, SHA-256 & vector check."""
    if not releases_dir.is_dir():
        return []

    releases: list[dict[str, Any]] = []
    for path in sorted(releases_dir.glob("*.bin")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            logger.warning("Failed reading firmware release %s: %s", path, exc)
            continue

        digest = compute_firmware_digest(data)
        valid_vec, _ = validate_arm_vector_table(data)
        version = extract_version_from_filename(path.name)
        lower_name = path.name.lower()
        is_test_rollback = ("rollback" in lower_name) or ("bad" in lower_name)

        releases.append(
            {
                "name": path.name,
                "filename": path.name,
                "version": version,
                "size_bytes": digest["size_bytes"],
                "size_kb": digest["size_kb"],
                "crc32": digest["crc32"],
                "crc32_hex": digest["crc32_hex"],
                "sha256": digest["sha256"],
                "sha256_prefix": digest["sha256_prefix"],
                "valid_vector_table": valid_vec,
                "is_test_rollback": is_test_rollback,
            }
        )
    return releases


def resolve_default_releases_dir(footprint_json_path: str) -> Path:
    """Resolve firmware/build/releases directory cleanly from env or footprint path."""
    env_dir = os.getenv("OTA_RELEASES_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(footprint_json_path).resolve().parent / "releases"


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return None


class OtaService:
    """Stateful SCADA Tier 3 OTA coordinator bridging Plant SIL Bridge and HMI."""

    def __init__(self, releases_dir: Path, plant_url: str) -> None:
        self.releases_dir = Path(releases_dir)
        self.plant_url = plant_url
        self._cached_plant_status: dict[str, Any] = default_plant_ota_status()
        self._plant_reachable: bool = False

    @property
    def in_progress(self) -> bool:
        return bool(self._cached_plant_status.get("in_progress", False))

    @property
    def active_version(self) -> str:
        return str(self._cached_plant_status.get("active_version", "unknown"))

    def update_cached_status(self, plant_status: dict[str, Any]) -> None:
        """Merge latest Tier 2 Plant OtaProgress snapshot into backend cache."""
        merged = default_plant_ota_status()
        merged.update(plant_status)
        if not merged.get("active_crc32_hex"):
            merged["active_crc32_hex"] = f"0x{int(merged.get('active_crc32', 0)) & 0xFFFFFFFF:08X}"
        self._cached_plant_status = merged
        self._plant_reachable = True

    def get_compact_ws_status(self, telemetry: dict[str, Any] | None) -> dict[str, Any]:
        """Build non-breaking compact 'ota' object for /ws/telemetry frames."""
        safe_to_apply, _ = evaluate_safety_gate(telemetry)
        s = self._cached_plant_status
        return {
            "in_progress": bool(s.get("in_progress", False)),
            "phase": str(s.get("phase", "IDLE")),
            "percent": float(s.get("percent", 0.0)),
            "bytes_sent": int(s.get("bytes_sent", 0)),
            "total_bytes": int(s.get("total_bytes", 0)),
            "chunks_sent": int(s.get("chunks_sent", 0)),
            "total_chunks": int(s.get("total_chunks", 0)),
            "retries": int(s.get("retries", 0)),
            "active_version": str(s.get("active_version", "unknown")),
            "target_version": s.get("target_version"),
            "ota_state": str(s.get("ota_state", "IDLE")),
            "boot_attempts": int(s.get("boot_attempts", 0)),
            "rollback_count": int(s.get("rollback_count", 0)),
            "safe_to_apply": safe_to_apply,
            "error": s.get("error"),
        }

    async def refresh_from_plant(
        self,
        http_client: httpx.AsyncClient,
        *,
        query_mcu: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        """Fetch GET /ota/status from Tier 2 Plant Bridge, preserving cache on failure."""
        try:
            resp = await http_client.get(
                "/ota/status",
                params={"query_mcu": "true" if query_mcu else "false"},
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                self.update_cached_status(data)
                return dict(self._cached_plant_status), True
        except Exception as exc:
            logger.debug("Plant /ota/status unavailable (%s); serving cached OTA state", exc)
        self._plant_reachable = False
        return dict(self._cached_plant_status), False

    async def get_full_status(
        self,
        http_client: httpx.AsyncClient,
        telemetry: dict[str, Any] | None,
        *,
        query_mcu: bool = True,
    ) -> dict[str, Any]:
        """Build complete GET /api/ota/status payload matching Section 5.5."""
        plant_status, reachable = await self.refresh_from_plant(
            http_client, query_mcu=query_mcu
        )
        safe_to_apply, safety_reason = evaluate_safety_gate(telemetry)
        releases = discover_releases(self.releases_dir)

        return {
            **plant_status,
            "plant_reachable": reachable,
            "safe_to_apply": safe_to_apply,
            "safety_reason": safety_reason,
            "flash_layout": dict(FLASH_LAYOUT_DICT),
            "releases": releases,
        }

    def resolve_release(self, release_name: str) -> tuple[Path, str]:
        """Resolve release filename or version alias strictly within releases_dir."""
        raw = release_name.strip()
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            raise ValueError(f"Invalid release name '{release_name}'")

        if not self.releases_dir.is_dir():
            raise FileNotFoundError(f"Firmware releases directory not found: {self.releases_dir}")

        releases_root = self.releases_dir.resolve()

        # 1. Exact filename match (or with implicit .bin extension)
        candidates = [raw]
        if not raw.endswith(".bin"):
            candidates.append(f"{raw}.bin")
        for cand in candidates:
            target = (releases_root / cand).resolve()
            if target.parent == releases_root and target.is_file():
                return target, extract_version_from_filename(target.name)

        # 2. Match by normalized semantic version (e.g. 'v1.1.0' or '1.1.0')
        try:
            want_ver = normalize_semver(raw)
        except ValueError:
            want_ver = None

        if want_ver is not None:
            matches = [
                p
                for p in sorted(releases_root.glob("*.bin"))
                if p.is_file() and extract_version_from_filename(p.name) == want_ver
            ]
            if len(matches) == 1:
                return matches[0], want_ver

        raise FileNotFoundError(f"Firmware release '{release_name}' not found")


def create_ota_router(
    *,
    ota_service: OtaService,
    audit_logger: AuditLogger,
    get_latest_telemetry: Callable[[], dict[str, Any] | None],
    broadcast_ws: Callable[[], Any],
) -> APIRouter:
    """Create FastAPI router exposing all Tier 3 SCADA OTA endpoints."""
    router = APIRouter(prefix="/api/ota", tags=["ota"])

    async def _forward_flash_to_plant(
        *,
        request: Request,
        user: AuthenticatedUser,
        action: str,
        target: str,
        firmware_bytes: bytes,
        version: str,
        apply_now: bool,
        audit_details: dict[str, Any],
    ) -> tuple[dict[str, Any], int]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        client_ip = _client_ip(request)
        payload = {
            "firmware_b64": base64.b64encode(firmware_bytes).decode("ascii"),
            "version": version,
            "apply_now": bool(apply_now),
            "wait": False,
        }
        try:
            resp = await http_client.post("/ota/flash", json=payload)
            if resp.status_code == status.HTTP_409_CONFLICT:
                detail = resp.json().get("detail", "OTA transfer already in progress")
                await audit_logger.record(
                    username=user.username,
                    role=user.role,
                    action=action,
                    target=target,
                    details={**audit_details, "error": detail},
                    result="REJECTED_BUSY",
                    client_ip=client_ip,
                )
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
            if resp.status_code == status.HTTP_400_BAD_REQUEST:
                detail = resp.json().get("detail", "Invalid firmware image")
                await audit_logger.record(
                    username=user.username,
                    role=user.role,
                    action=action,
                    target=target,
                    details={**audit_details, "error": detail},
                    result="REJECTED_PLANT_400",
                    client_ip=client_ip,
                )
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
            resp.raise_for_status()
            plant_resp = resp.json()
        except HTTPException:
            raise
        except httpx.HTTPStatusError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={**audit_details, "error": exc.response.text},
                result=f"PLANT_HTTP_{exc.response.status_code}",
                client_ip=client_ip,
            )
            http_code = (
                status.HTTP_503_SERVICE_UNAVAILABLE
                if exc.response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
                else status.HTTP_502_BAD_GATEWAY
            )
            raise HTTPException(
                status_code=http_code,
                detail=f"Plant SIL Bridge returned HTTP {exc.response.status_code}",
            ) from exc
        except httpx.RequestError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action=action,
                target=target,
                details={**audit_details, "error": str(exc)},
                result="PLANT_UNREACHABLE",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Plant SIL Bridge unreachable at {ota_service.plant_url}",
            ) from exc

        plant_status = plant_resp.get("status")
        if isinstance(plant_status, dict):
            ota_service.update_cached_status(plant_status)

        audit_entry = await audit_logger.record(
            username=user.username,
            role=user.role,
            action=action,
            target=target,
            details={**audit_details, "plant_status": plant_status},
            result="OK",
            client_ip=client_ip,
        )
        await broadcast_ws()
        return plant_resp, int(audit_entry["id"])

    @router.get("/status", response_model=OtaStatusResponse)
    async def get_ota_status(
        request: Request,
        query_mcu: bool = True,
    ) -> dict[str, Any]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        return await ota_service.get_full_status(
            http_client=http_client,
            telemetry=get_latest_telemetry(),
            query_mcu=query_mcu,
        )

    @router.post("/upload")
    async def upload_ota_firmware(
        request: Request,
        file: UploadFile = File(...),
        version: str = Form("1.0.0"),
        apply_now: bool = Form(True),
        confirmed: bool = Form(False),
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        client_ip = _client_ip(request)
        filename = file.filename or "uploaded_firmware.bin"

        if not confirmed:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_UPLOAD_START",
                target=f"OTA/{filename}",
                details={"filename": filename, "version": version, "confirmed": False},
                result="REJECTED_UNCONFIRMED",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OTA firmware upload requires explicit operator confirmation (confirmed=true).",
            )

        try:
            clean_version = normalize_semver(version)
        except ValueError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_UPLOAD_START",
                target=f"OTA/{filename}",
                details={"filename": filename, "version": version, "error": str(exc)},
                result="REJECTED_INVALID_VERSION",
                client_ip=client_ip,
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        # Read up to 128 KB + 1 byte to reject oversized uploads safely
        firmware_bytes = await file.read(OTA_MAX_IMAGE_SIZE + 1)
        valid, reason = validate_arm_vector_table(firmware_bytes)
        if not valid:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_UPLOAD_START",
                target=f"OTA/{filename}",
                details={
                    "filename": filename,
                    "version": clean_version,
                    "size_bytes": len(firmware_bytes),
                    "error": reason,
                },
                result="REJECTED_INVALID_IMAGE",
                client_ip=client_ip,
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)

        digest = compute_firmware_digest(firmware_bytes)
        plant_resp, audit_id = await _forward_flash_to_plant(
            request=request,
            user=user,
            action="OTA_UPLOAD_START",
            target=f"OTA/{filename}",
            firmware_bytes=firmware_bytes,
            version=clean_version,
            apply_now=apply_now,
            audit_details={
                "filename": filename,
                "version": clean_version,
                "apply_now": bool(apply_now),
                "confirmed": True,
                "size_bytes": digest["size_bytes"],
                "crc32_hex": digest["crc32_hex"],
                "sha256_prefix": digest["sha256_prefix"],
            },
        )
        return {
            "ok": bool(plant_resp.get("ok", True)),
            "filename": filename,
            "version": clean_version,
            "size_bytes": digest["size_bytes"],
            "crc32_hex": digest["crc32_hex"],
            "sha256_prefix": digest["sha256_prefix"],
            "apply_now": bool(apply_now),
            "status": plant_resp.get("status", {}),
            "audit_id": audit_id,
        }

    @router.post("/flash-release")
    async def flash_ota_release(
        body: OtaFlashReleaseRequest,
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        client_ip = _client_ip(request)
        if not body.confirmed:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_FLASH_RELEASE",
                target=f"OTA/{body.release_name}",
                details={"release_name": body.release_name, "confirmed": False},
                result="REJECTED_UNCONFIRMED",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OTA release deployment requires explicit operator confirmation (confirmed=true).",
            )

        try:
            release_path, version = ota_service.resolve_release(body.release_name)
        except ValueError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_FLASH_RELEASE",
                target=f"OTA/{body.release_name}",
                details={"release_name": body.release_name, "error": str(exc)},
                result="REJECTED_INVALID_NAME",
                client_ip=client_ip,
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_FLASH_RELEASE",
                target=f"OTA/{body.release_name}",
                details={"release_name": body.release_name, "error": str(exc)},
                result="REJECTED_NOT_FOUND",
                client_ip=client_ip,
            )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

        firmware_bytes = release_path.read_bytes()
        valid, reason = validate_arm_vector_table(firmware_bytes)
        if not valid:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_FLASH_RELEASE",
                target=f"OTA/{release_path.name}",
                details={
                    "release_name": release_path.name,
                    "version": version,
                    "size_bytes": len(firmware_bytes),
                    "error": reason,
                },
                result="REJECTED_INVALID_IMAGE",
                client_ip=client_ip,
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)

        digest = compute_firmware_digest(firmware_bytes)
        plant_resp, audit_id = await _forward_flash_to_plant(
            request=request,
            user=user,
            action="OTA_FLASH_RELEASE",
            target=f"OTA/{release_path.name}",
            firmware_bytes=firmware_bytes,
            version=version,
            apply_now=body.apply_now,
            audit_details={
                "release_name": release_path.name,
                "version": version,
                "apply_now": bool(body.apply_now),
                "confirmed": True,
                "size_bytes": digest["size_bytes"],
                "crc32_hex": digest["crc32_hex"],
                "sha256_prefix": digest["sha256_prefix"],
            },
        )
        return {
            "ok": bool(plant_resp.get("ok", True)),
            "release_name": release_path.name,
            "version": version,
            "size_bytes": digest["size_bytes"],
            "crc32_hex": digest["crc32_hex"],
            "sha256_prefix": digest["sha256_prefix"],
            "apply_now": bool(body.apply_now),
            "status": plant_resp.get("status", {}),
            "audit_id": audit_id,
        }

    @router.post("/abort")
    async def abort_ota(
        request: Request,
        user: AuthenticatedUser = Depends(OPERATOR_OR_ENGINEER),
    ) -> dict[str, Any]:
        http_client: httpx.AsyncClient = request.app.state.http_client
        client_ip = _client_ip(request)
        try:
            resp = await http_client.post("/ota/abort")
            resp.raise_for_status()
            plant_resp = resp.json() if resp.content else {"ok": True, "status": {}}
        except httpx.HTTPStatusError as exc:
            await audit_logger.record(
                username=user.username,
                role=user.role,
                action="OTA_ABORT",
                target="OTA/SESSION",
                details={"error": exc.response.text},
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
                action="OTA_ABORT",
                target="OTA/SESSION",
                details={"error": str(exc)},
                result="PLANT_UNREACHABLE",
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Plant SIL Bridge unreachable at {ota_service.plant_url}",
            ) from exc

        plant_status = plant_resp.get("status")
        if isinstance(plant_status, dict):
            ota_service.update_cached_status(plant_status)

        audit_entry = await audit_logger.record(
            username=user.username,
            role=user.role,
            action="OTA_ABORT",
            target="OTA/SESSION",
            details={"status": plant_status},
            result="OK",
            client_ip=client_ip,
        )
        await broadcast_ws()
        return {
            "ok": bool(plant_resp.get("ok", True)),
            "status": plant_status or {},
            "audit_id": int(audit_entry["id"]),
        }

    return router
