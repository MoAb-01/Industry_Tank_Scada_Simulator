"""Real-time 10 Hz + on-change WebSocket broadcaster for /ws/telemetry."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class TelemetryWSManager:
    """Manages /ws/telemetry subscribers with sub-millisecond on-change push and 10 Hz steady tick."""

    def __init__(
        self,
        snapshot_builder: Callable[[], dict[str, Any] | None],
        broadcast_hz: float = 10.0,
    ) -> None:
        self._snapshot_builder = snapshot_builder
        self._broadcast_interval_s = 1.0 / max(1.0, broadcast_hz)
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._running: bool = False
        self._ticker_task: asyncio.Task[None] | None = None
        self._last_broadcast_mono: float = 0.0
        self.ingest_connections: int = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def start(self) -> None:
        self._running = True
        self._ticker_task = asyncio.create_task(
            self._periodic_broadcast_loop(), name="ws-telemetry-10hz"
        )

    async def stop(self) -> None:
        self._running = False
        if self._ticker_task is not None:
            self._ticker_task.cancel()
            try:
                await self._ticker_task
            except asyncio.CancelledError:
                pass
            self._ticker_task = None

        async with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for ws in clients:
            try:
                await ws.close()
            except Exception:
                pass

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._clients.add(websocket)
        # Immediately send latest snapshot upon connection so HMI renders without delay
        snapshot = self._snapshot_builder()
        if snapshot is not None:
            try:
                await asyncio.wait_for(
                    websocket.send_text(json.dumps(snapshot, separators=(",", ":"))),
                    timeout=1.0,
                )
            except Exception:
                await self.disconnect(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(websocket)

    async def broadcast_snapshot(self, snapshot: dict[str, Any] | None = None) -> int:
        """Broadcast a JSON telemetry frame concurrently to all subscribed clients."""
        async with self._lock:
            if not self._clients:
                return 0
            clients = list(self._clients)

        payload = snapshot if snapshot is not None else self._snapshot_builder()
        if payload is None:
            return 0

        text_frame = json.dumps(payload, separators=(",", ":"))
        self._last_broadcast_mono = time.monotonic()

        dead: list[WebSocket] = []

        async def _send(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_text(text_frame), timeout=1.0)
            except Exception:
                dead.append(ws)

        await asyncio.gather(*(_send(ws) for ws in clients), return_exceptions=True)

        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)

        return len(clients) - len(dead)

    async def notify_telemetry_ingested(self, force_immediate: bool = False) -> None:
        """Push freshly ingested telemetry immediately for sub-ms glass latency.

        If telemetry is ingested at >20 Hz without state/alarm changes, coalesces slightly
        while ALWAYS pushing immediately on state/alarm transitions or at <=20 Hz ingest rate.
        """
        if not self._clients:
            return
        now = time.monotonic()
        if force_immediate or (now - self._last_broadcast_mono) >= 0.045:
            await self.broadcast_snapshot()

    async def _periodic_broadcast_loop(self) -> None:
        """Ensures subscribers receive steady 10 Hz updates even between ingest packets."""
        while self._running:
            try:
                await asyncio.sleep(self._broadcast_interval_s)
                if not self._clients:
                    continue
                now = time.monotonic()
                if (now - self._last_broadcast_mono) >= (self._broadcast_interval_s * 0.9):
                    await self.broadcast_snapshot()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error in WS periodic broadcast loop: %s", exc)
