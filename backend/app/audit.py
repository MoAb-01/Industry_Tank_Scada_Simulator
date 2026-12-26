"""Audit trail logger with PostgreSQL persistence and DB-outage resilience."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import desc, select

from .db import DatabaseManager
from .historian_buffer import format_utc_iso
from .models import AuditLog

logger = logging.getLogger(__name__)


@dataclass
class AuditEntry:
    id: int
    created_at: datetime
    username: str
    role: str
    action: str
    target: str
    details_json: str
    result: str
    client_ip: str | None

    def to_dict(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.details_json) if self.details_json else {}
        except Exception:
            parsed = {}
        return {
            "id": self.id,
            "created_at": format_utc_iso(self.created_at),
            "username": self.username,
            "role": self.role,
            "action": self.action,
            "target": self.target,
            "details_json": self.details_json,
            "details": parsed,
            "result": self.result,
            "client_ip": self.client_ip,
        }


class AuditLogger:
    """Records all operator commands, alarm actions, auth events, and SIL fault injections."""

    def __init__(self, db: DatabaseManager, max_memory: int = 500) -> None:
        self._db = db
        self._lock = asyncio.Lock()
        self._recent: deque[AuditEntry] = deque(maxlen=max_memory)
        self._pending: list[AuditEntry] = []
        self._temp_id: int = -1

    async def record(
        self,
        *,
        username: str,
        role: str,
        action: str,
        target: str,
        details: dict[str, Any] | None = None,
        result: str = "OK",
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        """Write an audit entry to PostgreSQL, buffering in memory if DB is offline."""
        now = datetime.now(timezone.utc)
        details_str = json.dumps(details or {}, separators=(",", ":"), default=str)

        try:
            if not self._db.schema_initialized:
                await self._db.ensure_initialized()
            async with self._db.session_factory() as session:
                async with session.begin():
                    row = AuditLog(
                        created_at=now,
                        username=username,
                        role=role,
                        action=action,
                        target=target,
                        details_json=details_str,
                        result=result,
                        client_ip=client_ip,
                    )
                    session.add(row)
                    await session.flush()
                    row_id = int(row.id)
            entry = AuditEntry(
                id=row_id,
                created_at=now,
                username=username,
                role=role,
                action=action,
                target=target,
                details_json=details_str,
                result=result,
                client_ip=client_ip,
            )
            async with self._lock:
                self._recent.appendleft(entry)
            return entry.to_dict()
        except Exception as exc:
            logger.warning(
                "Audit PostgreSQL write deferred (%s); buffering action '%s' in memory",
                exc,
                action,
            )
            async with self._lock:
                entry = AuditEntry(
                    id=self._temp_id,
                    created_at=now,
                    username=username,
                    role=role,
                    action=action,
                    target=target,
                    details_json=details_str,
                    result=result,
                    client_ip=client_ip,
                )
                self._temp_id -= 1
                self._recent.appendleft(entry)
                self._pending.append(entry)
            return entry.to_dict()

    async def sync_pending(self) -> int:
        """Flush buffered audit entries created during a PostgreSQL outage."""
        async with self._lock:
            if not self._pending:
                return 0
            to_flush = list(self._pending)

        try:
            if not self._db.schema_initialized:
                if not await self._db.ensure_initialized():
                    return 0
            async with self._db.session_factory() as session:
                async with session.begin():
                    for item in to_flush:
                        row = AuditLog(
                            created_at=item.created_at,
                            username=item.username,
                            role=item.role,
                            action=item.action,
                            target=item.target,
                            details_json=item.details_json,
                            result=item.result,
                            client_ip=item.client_ip,
                        )
                        session.add(row)
                        await session.flush()
                        item.id = int(row.id)
            async with self._lock:
                flushed_set = set(id(x) for x in to_flush)
                self._pending = [p for p in self._pending if id(p) not in flushed_set]
            return len(to_flush)
        except Exception as exc:
            logger.warning("Failed to sync pending audit logs: %s", exc)
            return 0

    async def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Retrieve recent audit logs from PostgreSQL (merging pending entries or falling back to memory)."""
        clamped = max(1, min(limit, 1000))
        try:
            async with self._db.session_factory() as session:
                stmt = (
                    select(AuditLog)
                    .order_by(desc(AuditLog.created_at), desc(AuditLog.id))
                    .limit(clamped)
                )
                res = await session.execute(stmt)
                rows = [
                    AuditEntry(
                        id=int(r.id),
                        created_at=r.created_at,
                        username=r.username,
                        role=r.role,
                        action=r.action,
                        target=r.target,
                        details_json=r.details_json,
                        result=r.result,
                        client_ip=r.client_ip,
                    ).to_dict()
                    for r in res.scalars()
                ]
            async with self._lock:
                pending_dicts = [p.to_dict() for p in reversed(self._pending)]
            combined = pending_dicts + rows
            return combined[:clamped]
        except Exception as exc:
            logger.warning("Audit DB query failed (%s); returning in-memory audit buffer", exc)
            async with self._lock:
                return [entry.to_dict() for entry in list(self._recent)[:clamped]]
