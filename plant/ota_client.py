"""Reliable chunked wireless/remote OTA streamer over COBS + CRC-32 USART2 link.

Runs concurrently with the 50 Hz TankPlant physics & safety loop in SILBridge
without blocking sensor updates or safety interlock monitoring. Implements:
- Stop-and-wait ARQ with per-packet ACK matching and up to 8 retries on timeout
  or UART bit-flip / packet-drop corruption.
- Idempotent duplicate-offset and BAD_OFFSET resynchronization.
- Post-reboot OP_OTA_QUERY polling to verify successful firmware transition or
  automatic bootloader rollback and record exact reboot transition time.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from .protocol import (
    OP_OTA_ABORT,
    OP_OTA_BEGIN,
    OP_OTA_CHUNK,
    OP_OTA_FINALIZE,
    OP_OTA_QUERY,
    OTA_CHUNK_MAX_DATA,
    OTA_SLOT_MAX_SIZE,
    OtaAck,
    OtaBegin,
    OtaChunk,
    OtaFinalize,
    OtaState,
    OtaStatus,
    crc32_ieee,
    encode_ota_abort,
    encode_ota_begin,
    encode_ota_chunk,
    encode_ota_finalize,
    encode_ota_query,
    ota_state_name,
    ota_status_name,
    parse_semver,
    validate_arm_image,
)

if TYPE_CHECKING:
    from .sil_bridge import SILBridge

logger = logging.getLogger(__name__)


class OtaError(RuntimeError):
    """Base exception for OTA transfer failures."""


class OtaBusyError(OtaError):
    """Raised when starting an OTA transfer while another transfer is active."""


class OtaAbortedError(OtaError):
    """Raised internally when an active OTA transfer is aborted by the operator."""


class OtaProtocolError(OtaError):
    """Raised when STM32F4 rejects an OTA command with a non-OK OtaStatus."""

    def __init__(self, ack: OtaAck, message: Optional[str] = None) -> None:
        self.ack = ack
        self.status = ack.status
        self.status_name = ack.status_name
        detail = message or f"{ack.status_name} (status={ack.status}, state={ack.ota_state_name})"
        super().__init__(detail)


@dataclass(slots=True)
class OtaConfig:
    """Timing and retry tuning parameters for OtaManager."""

    chunk_size: int = OTA_CHUNK_MAX_DATA
    max_retries: int = 8
    begin_timeout_s: float = 3.0
    chunk_timeout_s: float = 0.40
    finalize_timeout_s: float = 4.0
    query_timeout_s: float = 0.80
    abort_timeout_s: float = 0.80
    reboot_initial_delay_s: float = 0.25
    reboot_poll_interval_s: float = 0.25
    reboot_timeout_s: float = 30.0
    same_version_confirm_min_s: float = 0.35


@dataclass(slots=True)
class OtaProgress:
    """Live OTA progress and STM32F4 bootloader telemetry snapshot."""

    in_progress: bool = False
    phase: str = "IDLE"
    bytes_sent: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    chunks_sent: int = 0
    total_chunks: int = 0
    retries: int = 0
    target_version: Optional[str] = None
    active_version: str = "unknown"
    active_crc32: int = 0
    active_sha256_prefix: str = "0000000000000000"
    ota_state: str = "IDLE"
    ota_state_code: int = int(OtaState.IDLE)
    boot_attempts: int = 0
    rollback_count: int = 0
    error: Optional[str] = None
    elapsed_s: float = 0.0
    reboot_transition_s: Optional[float] = None
    mcu_online: bool = False
    last_ack_status: int = int(OtaStatus.OTA_OK)
    last_ack_status_name: str = "OTA_OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_progress": self.in_progress,
            "phase": self.phase,
            "bytes_sent": self.bytes_sent,
            "total_bytes": self.total_bytes,
            "percent": round(self.percent, 2),
            "chunks_sent": self.chunks_sent,
            "total_chunks": self.total_chunks,
            "retries": self.retries,
            "target_version": self.target_version,
            "active_version": self.active_version,
            "active_crc32": self.active_crc32,
            "active_crc32_hex": f"0x{self.active_crc32 & 0xFFFFFFFF:08X}",
            "active_sha256_prefix": self.active_sha256_prefix,
            "ota_state": self.ota_state,
            "ota_state_code": self.ota_state_code,
            "boot_attempts": self.boot_attempts,
            "rollback_count": self.rollback_count,
            "error": self.error,
            "elapsed_s": round(self.elapsed_s, 3),
            "reboot_transition_s": (
                round(self.reboot_transition_s, 3)
                if self.reboot_transition_s is not None
                else None
            ),
            "mcu_online": self.mcu_online,
            "last_ack_status": self.last_ack_status,
            "last_ack_status_name": self.last_ack_status_name,
        }


class OtaManager:
    """Async chunked OTA client integrated with SILBridge over live USART2 COBS."""

    def __init__(
        self,
        bridge: "SILBridge",
        config: Optional[OtaConfig] = None,
    ) -> None:
        self._bridge = bridge
        self.config = config or OtaConfig()
        if not (1 <= self.config.chunk_size <= OTA_CHUNK_MAX_DATA):
            raise ValueError(
                f"chunk_size must be in 1..{OTA_CHUNK_MAX_DATA}, got {self.config.chunk_size}"
            )

        self._progress = OtaProgress()
        self._ack_queue: asyncio.Queue[OtaAck] = asyncio.Queue()
        self._abort_event = asyncio.Event()
        self._transfer_task: Optional[asyncio.Task[dict[str, Any]]] = None
        self._start_mono: Optional[float] = None
        self._last_ack: Optional[OtaAck] = None

    @property
    def in_progress(self) -> bool:
        return self._progress.in_progress

    @property
    def last_ack(self) -> Optional[OtaAck]:
        return self._last_ack

    def on_ota_ack(self, ack: OtaAck) -> None:
        """Invoked synchronously by SILBridge RX loop when OP_OTA_ACK arrives."""
        self._last_ack = ack
        self._update_mcu_info_from_ack(ack)
        self._ack_queue.put_nowait(ack)

    def _update_mcu_info_from_ack(self, ack: OtaAck) -> None:
        p = self._progress
        p.mcu_online = True
        p.active_version = ack.version_str
        p.active_crc32 = ack.active_crc32
        p.active_sha256_prefix = ack.active_sha256_hex
        p.ota_state = ota_state_name(ack.ota_state)
        p.ota_state_code = int(ack.ota_state)
        p.boot_attempts = int(ack.boot_attempts)
        p.rollback_count = int(ack.rollback_count)
        p.last_ack_status = int(ack.status)
        p.last_ack_status_name = ota_status_name(ack.status)

    def _drain_ack_queue(self) -> None:
        while not self._ack_queue.empty():
            try:
                self._ack_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def get_status(self) -> dict[str, Any]:
        """Return current OtaProgress snapshot as JSON-ready dict."""
        if self._progress.in_progress and self._start_mono is not None:
            self._progress.elapsed_s = time.monotonic() - self._start_mono
        if not self._bridge.renode_connected and not self._progress.in_progress:
            self._progress.mcu_online = False
        return self._progress.to_dict()

    def get_compact_status(self) -> dict[str, Any]:
        """Compact OTA summary suitable for high-rate WebSocket telemetry frames."""
        full = self.get_status()
        return {
            "in_progress": full["in_progress"],
            "phase": full["phase"],
            "percent": full["percent"],
            "bytes_sent": full["bytes_sent"],
            "total_bytes": full["total_bytes"],
            "chunks_sent": full["chunks_sent"],
            "total_chunks": full["total_chunks"],
            "retries": full["retries"],
            "active_version": full["active_version"],
            "target_version": full["target_version"],
            "ota_state": full["ota_state"],
            "boot_attempts": full["boot_attempts"],
            "rollback_count": full["rollback_count"],
            "error": full["error"],
        }

    async def _wait_for_ack_or_abort(
        self,
        req_opcode: int,
        timeout_s: float,
        predicate: Optional[Callable[[OtaAck], bool]] = None,
        *,
        respect_abort: bool = True,
    ) -> Optional[OtaAck]:
        """Wait up to timeout_s for an OP_OTA_ACK matching req_opcode & predicate."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        while True:
            if respect_abort and self._abort_event.is_set():
                raise OtaAbortedError("OTA transfer aborted")

            remaining = deadline - loop.time()
            if remaining <= 0:
                return None

            get_task = asyncio.create_task(self._ack_queue.get())
            if respect_abort:
                abort_task = asyncio.create_task(self._abort_event.wait())
                done, pending = await asyncio.wait(
                    {get_task, abort_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

                if not done:
                    return None
                if abort_task in done and self._abort_event.is_set():
                    raise OtaAbortedError("OTA transfer aborted")
                ack = get_task.result()
            else:
                try:
                    ack = await asyncio.wait_for(get_task, timeout=remaining)
                except asyncio.TimeoutError:
                    return None

            if ack.req_opcode != req_opcode:
                continue
            if predicate is not None and not predicate(ack):
                continue
            return ack

    async def _send_and_wait_ack(
        self,
        req_opcode: int,
        build_frame: Callable[[int], bytes],
        *,
        timeout_s: float,
        max_retries: int,
        predicate: Optional[Callable[[OtaAck], bool]] = None,
        count_retries: bool = True,
        apply_wire_faults: bool = True,
        respect_abort: bool = True,
    ) -> OtaAck:
        """Transmit an OTA request frame and wait for matching OP_OTA_ACK with retry."""
        self._drain_ack_queue()

        for attempt in range(max_retries + 1):
            if respect_abort and self._abort_event.is_set():
                raise OtaAbortedError("OTA transfer aborted")
            if attempt > 0 and count_retries:
                self._progress.retries += 1

            if not self._bridge.renode_connected:
                connected = await self._bridge.wait_for_connection(timeout_s=min(timeout_s, 1.0))
                if not connected:
                    continue

            seq = self._bridge._next_seq()
            wire_frame = build_frame(seq)
            tx_status = await self._bridge.send_ota_frame(
                wire_frame,
                apply_wire_faults=apply_wire_faults,
            )

            # Even if tx_status == "dropped" (simulated wire loss), wait briefly
            # before retrying so fault injection behaves realistically without stalling.
            wait_s = min(timeout_s, 0.08) if tx_status == "dropped" else timeout_s
            ack = await self._wait_for_ack_or_abort(
                req_opcode=req_opcode,
                timeout_s=wait_s,
                predicate=predicate,
                respect_abort=respect_abort,
            )
            if ack is not None:
                return ack

        raise TimeoutError(
            f"Timed out waiting for OP_OTA_ACK (req_opcode=0x{req_opcode:02X}) "
            f"after {max_retries + 1} attempts"
        )

    async def query_mcu(
        self,
        *,
        timeout_s: Optional[float] = None,
        retries: int = 2,
        apply_wire_faults: bool = False,
    ) -> Optional[OtaAck]:
        """Send OP_OTA_QUERY (0x14) to STM32F4 and refresh active version/state."""
        if not self._bridge.renode_connected:
            self._progress.mcu_online = False
            return None
        if self._progress.in_progress:
            return self._last_ack

        try:
            ack = await self._send_and_wait_ack(
                req_opcode=OP_OTA_QUERY,
                build_frame=lambda seq: encode_ota_query(seq=seq),
                timeout_s=timeout_s if timeout_s is not None else self.config.query_timeout_s,
                max_retries=retries,
                count_retries=False,
                apply_wire_faults=apply_wire_faults,
                respect_abort=False,
            )
            return ack
        except Exception as exc:
            logger.debug("OP_OTA_QUERY did not receive response: %s", exc)
            return None

    async def start_flash(
        self,
        firmware_bytes: bytes,
        version: str = "1.0.0",
        *,
        apply_now: bool = True,
        validate_vector_table: bool = True,
        override_crc32: Optional[int] = None,
        override_sha256: Optional[bytes] = None,
    ) -> asyncio.Task[dict[str, Any]]:
        """Validate image and launch non-blocking background OTA transfer task."""
        if self._progress.in_progress or (
            self._transfer_task is not None and not self._transfer_task.done()
        ):
            raise OtaBusyError("An OTA firmware transfer is already in progress")

        if not self._bridge.renode_connected:
            raise ConnectionError("Not connected to Renode USART2")

        if not firmware_bytes:
            raise ValueError("Firmware binary is empty")
        if len(firmware_bytes) > OTA_SLOT_MAX_SIZE:
            raise ValueError(
                f"Firmware binary ({len(firmware_bytes)}B) exceeds 128 KB ({OTA_SLOT_MAX_SIZE}B) slot"
            )
        if validate_vector_table:
            ok, reason = validate_arm_image(firmware_bytes)
            if not ok:
                raise ValueError(reason)

        ver_major, ver_minor, ver_patch = parse_semver(version)
        clean_version = f"{ver_major}.{ver_minor}.{ver_patch}"

        if override_sha256 is not None and len(override_sha256) != 32:
            raise ValueError("override_sha256 must be exactly 32 bytes")

        total_bytes = len(firmware_bytes)
        total_chunks = math.ceil(total_bytes / self.config.chunk_size)

        self._abort_event.clear()
        self._start_mono = time.monotonic()

        # Preserve last known MCU telemetry while resetting transfer counters
        self._progress.in_progress = True
        self._progress.phase = "ERASING"
        self._progress.bytes_sent = 0
        self._progress.total_bytes = total_bytes
        self._progress.percent = 0.0
        self._progress.chunks_sent = 0
        self._progress.total_chunks = total_chunks
        self._progress.retries = 0
        self._progress.target_version = clean_version
        self._progress.error = None
        self._progress.elapsed_s = 0.0
        self._progress.reboot_transition_s = None

        self._transfer_task = asyncio.create_task(
            self._run_transfer(
                firmware_bytes=bytes(firmware_bytes),
                ver_tuple=(ver_major, ver_minor, ver_patch),
                clean_version=clean_version,
                apply_now=bool(apply_now),
                override_crc32=override_crc32,
                override_sha256=override_sha256,
            ),
            name=f"sil_ota_transfer_v{clean_version}",
        )
        return self._transfer_task

    async def flash_firmware(
        self,
        firmware_bytes: bytes,
        version: str = "1.0.0",
        *,
        apply_now: bool = True,
        validate_vector_table: bool = True,
        override_crc32: Optional[int] = None,
        override_sha256: Optional[bytes] = None,
    ) -> dict[str, Any]:
        """Run full OTA transfer to completion and return final OtaProgress dict."""
        task = await self.start_flash(
            firmware_bytes,
            version=version,
            apply_now=apply_now,
            validate_vector_table=validate_vector_table,
            override_crc32=override_crc32,
            override_sha256=override_sha256,
        )
        return await task

    async def abort(self) -> dict[str, Any]:
        """Abort any active OTA transfer and send OP_OTA_ABORT to STM32F4."""
        self._abort_event.set()
        task = self._transfer_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except Exception:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        # Best-effort OP_OTA_ABORT frame so STM32 clears staging session cleanly
        if self._bridge.renode_connected:
            try:
                await self._send_and_wait_ack(
                    req_opcode=OP_OTA_ABORT,
                    build_frame=lambda seq: encode_ota_abort(seq=seq),
                    timeout_s=self.config.abort_timeout_s,
                    max_retries=2,
                    count_retries=False,
                    apply_wire_faults=False,
                    respect_abort=False,
                )
            except Exception as exc:
                logger.debug("Best-effort OP_OTA_ABORT did not get ACK: %s", exc)

        self._progress.in_progress = False
        if self._progress.phase not in ("IDLE", "COMPLETE"):
            self._progress.phase = "ABORTED"
            self._progress.error = "OTA transfer aborted by operator"
        if self._start_mono is not None:
            self._progress.elapsed_s = time.monotonic() - self._start_mono
        return self.get_status()

    async def stop(self) -> None:
        """Stop any running transfer task during bridge shutdown."""
        self._abort_event.set()
        task = self._transfer_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._transfer_task = None
        self._progress.in_progress = False

    async def _run_transfer(
        self,
        *,
        firmware_bytes: bytes,
        ver_tuple: tuple[int, int, int],
        clean_version: str,
        apply_now: bool,
        override_crc32: Optional[int],
        override_sha256: Optional[bytes],
    ) -> dict[str, Any]:
        """Execute BEGIN -> CHUNK loop -> FINALIZE -> optional REBOOT verification."""
        ver_major, ver_minor, ver_patch = ver_tuple
        total_bytes = len(firmware_bytes)
        expected_crc = (
            int(override_crc32) & 0xFFFFFFFF
            if override_crc32 is not None
            else crc32_ieee(firmware_bytes)
        )
        expected_sha = (
            bytes(override_sha256)
            if override_sha256 is not None
            else hashlib.sha256(firmware_bytes).digest()
        )

        pre_version = self._progress.active_version
        pre_rollback_count = self._progress.rollback_count

        try:
            # 1. OP_OTA_BEGIN (erases Sector 6 Staging Slot on STM32F4)
            self._progress.phase = "ERASING"
            begin_msg = OtaBegin(
                total_size=total_bytes,
                expected_crc32=expected_crc,
                expected_sha256=expected_sha,
                ver_major=ver_major,
                ver_minor=ver_minor,
                ver_patch=ver_patch,
                flags=0,
            )
            begin_ack = await self._send_and_wait_ack(
                req_opcode=OP_OTA_BEGIN,
                build_frame=lambda seq: encode_ota_begin(begin_msg, seq=seq),
                timeout_s=self.config.begin_timeout_s,
                max_retries=self.config.max_retries,
                apply_wire_faults=True,
            )
            if not begin_ack.ok:
                raise OtaProtocolError(begin_ack)

            # Capture exact pre-transfer rollback count & version from BEGIN ACK
            pre_version = begin_ack.version_str
            pre_rollback_count = int(begin_ack.rollback_count)

            # 2. OP_OTA_CHUNK streaming loop (non-blocking, with automatic retries)
            self._progress.phase = "TRANSFERRING"
            await self._stream_chunks(firmware_bytes)

            # 3. OP_OTA_FINALIZE (CRC-32 + SHA-256 + Vector Table + Safety Gate)
            self._progress.phase = "VERIFYING"
            pre_reboot_uptime = (
                self._bridge.last_telemetry.mcu_uptime_ms
                if self._bridge.last_telemetry is not None
                else None
            )
            finalize_msg = OtaFinalize(
                expected_crc32=expected_crc,
                apply_now=1 if apply_now else 0,
            )
            reboot_already_started = False
            try:
                fin_ack = await self._send_and_wait_ack(
                    req_opcode=OP_OTA_FINALIZE,
                    build_frame=lambda seq: encode_ota_finalize(finalize_msg, seq=seq),
                    timeout_s=self.config.finalize_timeout_s,
                    max_retries=self.config.max_retries,
                    apply_wire_faults=True,
                )
            except TimeoutError:
                if not apply_now:
                    raise
                # If FINALIZE ACK was lost right as STM32 reset, verify via reboot poller
                reboot_already_started = True
                fin_ack = None

            if fin_ack is not None:
                if not fin_ack.ok:
                    # Check if a FINALIZE retry landed after STM32 already rebooted
                    if (
                        apply_now
                        and fin_ack.status == int(OtaStatus.OTA_ERR_NO_SESSION)
                        and (
                            fin_ack.version_str == clean_version
                            or int(fin_ack.rollback_count) > pre_rollback_count
                            or fin_ack.ota_state
                            in (
                                int(OtaState.PENDING_CONFIRM),
                                int(OtaState.ROLLED_BACK),
                            )
                        )
                    ):
                        reboot_already_started = True
                    else:
                        raise OtaProtocolError(fin_ack)

            if not apply_now:
                self._progress.phase = "COMPLETE"
                self._progress.percent = 100.0
                self._progress.error = None
                self._progress.in_progress = False
                if self._start_mono is not None:
                    self._progress.elapsed_s = time.monotonic() - self._start_mono
                return self.get_status()

            # 4. Post-reboot bootloader install & OP_OTA_QUERY confirmation polling
            self._progress.phase = "REBOOTING"
            await self._wait_for_reboot_confirmation(
                target_version=clean_version,
                expected_crc32=expected_crc,
                pre_version=pre_version,
                pre_rollback_count=pre_rollback_count,
                pre_reboot_uptime=pre_reboot_uptime,
                already_reset=reboot_already_started,
            )

            self._progress.in_progress = False
            if self._start_mono is not None:
                self._progress.elapsed_s = time.monotonic() - self._start_mono
            return self.get_status()

        except OtaAbortedError:
            self._progress.phase = "ABORTED"
            self._progress.error = "OTA transfer aborted by operator"
            self._progress.in_progress = False
            if self._start_mono is not None:
                self._progress.elapsed_s = time.monotonic() - self._start_mono
            return self.get_status()
        except asyncio.CancelledError:
            self._progress.phase = "ABORTED"
            self._progress.error = "OTA transfer cancelled"
            self._progress.in_progress = False
            if self._start_mono is not None:
                self._progress.elapsed_s = time.monotonic() - self._start_mono
            raise
        except Exception as exc:
            logger.warning("OTA transfer failed: %s", exc)
            self._progress.phase = "FAILED"
            self._progress.error = str(exc)
            self._progress.in_progress = False
            if self._start_mono is not None:
                self._progress.elapsed_s = time.monotonic() - self._start_mono
            return self.get_status()

    async def _stream_chunks(self, firmware_bytes: bytes) -> None:
        """Stream firmware binary in <=96B aligned chunks with retry & resync."""
        total_bytes = len(firmware_bytes)
        chunk_size = self.config.chunk_size
        total_chunks = math.ceil(total_bytes / chunk_size)
        offset = 0
        chunk_seq = 0
        resync_budget = max(self.config.max_retries * 4, 16)

        while offset < total_bytes:
            if self._abort_event.is_set():
                raise OtaAbortedError("OTA transfer aborted")

            chunk_data = firmware_bytes[offset : offset + chunk_size]
            expected_end = offset + len(chunk_data)
            msg = OtaChunk(offset=offset, data=chunk_data, chunk_seq=chunk_seq & 0xFFFF)

            def _chunk_ack_matches(ack: OtaAck, end_off: int = expected_end) -> bool:
                # Immediately deliver errors (e.g., BAD_OFFSET, FLASH_WRITE),
                # and ignore stale OK ACKs whose next_offset hasn't reached end_off.
                if not ack.ok:
                    return True
                return ack.next_offset >= end_off

            ack = await self._send_and_wait_ack(
                req_opcode=OP_OTA_CHUNK,
                build_frame=lambda seq, m=msg: encode_ota_chunk(m, seq=seq),
                timeout_s=self.config.chunk_timeout_s,
                max_retries=self.config.max_retries,
                predicate=_chunk_ack_matches,
                apply_wire_faults=True,
            )

            if ack.ok:
                offset = min(ack.next_offset, total_bytes)
                chunk_seq += 1
                self._progress.bytes_sent = offset
                self._progress.chunks_sent = min(total_chunks, math.ceil(offset / chunk_size))
                self._progress.percent = round((offset / total_bytes) * 100.0, 2)
                if self._start_mono is not None:
                    self._progress.elapsed_s = time.monotonic() - self._start_mono
            elif ack.status == int(OtaStatus.OTA_ERR_BAD_OFFSET):
                if (
                    resync_budget > 0
                    and 0 <= ack.next_offset <= total_bytes
                    and ack.next_offset != offset
                ):
                    resync_budget -= 1
                    self._progress.retries += 1
                    offset = ack.next_offset
                    self._progress.bytes_sent = offset
                    self._progress.chunks_sent = min(total_chunks, math.ceil(offset / chunk_size))
                    self._progress.percent = round((offset / total_bytes) * 100.0, 2)
                else:
                    raise OtaProtocolError(ack)
            else:
                raise OtaProtocolError(ack)

            # Cooperatively yield so the 50 Hz physics loop never misses a tick
            await asyncio.sleep(0)

    async def _wait_for_reboot_confirmation(
        self,
        *,
        target_version: str,
        expected_crc32: int,
        pre_version: str,
        pre_rollback_count: int,
        pre_reboot_uptime: Optional[int],
        already_reset: bool = False,
    ) -> None:
        """Poll OP_OTA_QUERY after NVIC_SystemReset() until new FW confirms or rolls back."""
        reboot_start = time.monotonic()
        deadline = reboot_start + self.config.reboot_timeout_s

        if not already_reset and self.config.reboot_initial_delay_s > 0:
            try:
                await asyncio.wait_for(
                    self._abort_event.wait(),
                    timeout=self.config.reboot_initial_delay_s,
                )
                raise OtaAbortedError("OTA transfer aborted during reboot")
            except asyncio.TimeoutError:
                pass

        while time.monotonic() < deadline:
            if self._abort_event.is_set():
                raise OtaAbortedError("OTA transfer aborted during reboot")

            if self._bridge.renode_connected:
                self._drain_ack_queue()
                seq = self._bridge._next_seq()
                await self._bridge.send_ota_frame(
                    encode_ota_query(seq=seq),
                    apply_wire_faults=True,
                )
                ack = await self._wait_for_ack_or_abort(
                    req_opcode=OP_OTA_QUERY,
                    timeout_s=self.config.reboot_poll_interval_s,
                )
                if ack is not None:
                    now_elapsed = time.monotonic() - reboot_start

                    # Automatic bootloader rollback detected!
                    if (
                        ack.ota_state == int(OtaState.ROLLED_BACK)
                        or int(ack.rollback_count) > pre_rollback_count
                    ):
                        self._progress.reboot_transition_s = round(now_elapsed, 3)
                        self._progress.phase = "FAILED"
                        self._progress.error = (
                            f"Automatic bootloader rollback to v{ack.version_str} "
                            f"(rollback_count={ack.rollback_count})"
                        )
                        return

                    # Still waiting for NVIC_SystemReset() to execute
                    if ack.ota_state == int(OtaState.PENDING_INSTALL):
                        await asyncio.sleep(self.config.reboot_poll_interval_s)
                        continue

                    # New firmware booted and is awaiting health confirmation
                    if ack.ota_state == int(OtaState.PENDING_CONFIRM):
                        await asyncio.sleep(self.config.reboot_poll_interval_s)
                        continue

                    # Confirmed running firmware! Verify it is the post-reboot boot
                    if ack.ota_state == int(OtaState.CONFIRMED):
                        uptime_reset = (
                            pre_reboot_uptime is not None
                            and self._bridge.last_telemetry is not None
                            and self._bridge.last_telemetry.mcu_uptime_ms < pre_reboot_uptime
                        )
                        version_changed = (
                            ack.version_str == target_version and target_version != pre_version
                        )
                        crc_matches = (ack.active_crc32 & 0xFFFFFFFF) == (
                            expected_crc32 & 0xFFFFFFFF
                        )
                        same_version_ready = (
                            ack.version_str == target_version
                            and now_elapsed >= self.config.same_version_confirm_min_s
                        )
                        if version_changed or crc_matches or uptime_reset or same_version_ready:
                            self._progress.reboot_transition_s = round(now_elapsed, 3)
                            self._progress.phase = "COMPLETE"
                            self._progress.percent = 100.0
                            self._progress.error = None
                            return

            else:
                await asyncio.sleep(self.config.reboot_poll_interval_s)

        raise TimeoutError(
            f"STM32F4 did not confirm v{target_version} within {self.config.reboot_timeout_s:.1f}s "
            "after reboot"
        )
