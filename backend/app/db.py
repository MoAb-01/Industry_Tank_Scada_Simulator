"""Async SQLAlchemy 2.0 database management with graceful offline startup & user seeding."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .auth import AuthService, DEFAULT_USERS, hash_password
from .config import Settings
from .models import Base, User

logger = logging.getLogger(__name__)


class DatabaseManager:
    """Manages AsyncEngine, session factory, schema initialization, and idempotent seeding."""

    def __init__(self, settings: Settings, auth_service: AuthService | None = None) -> None:
        self.settings = settings
        self._auth_service = auth_service
        connect_args: dict[str, object] = {}
        if settings.database_url.startswith("postgresql+asyncpg"):
            connect_args = {
                "timeout": settings.db_connect_timeout_s,
                "command_timeout": settings.db_command_timeout_s,
            }
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
            pool_timeout=settings.db_connect_timeout_s,
            connect_args=connect_args,
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self.schema_initialized: bool = False
        self._init_lock = asyncio.Lock()

    async def init_db(self) -> bool:
        """Create tables and seed default users idempotently.

        Never raises if PostgreSQL is temporarily unreachable so the SCADA backend
        and SQLite WAL historian spool can start up gracefully.
        """
        async with self._init_lock:
            try:
                async with self.engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                await self._seed_default_users()
                self.schema_initialized = True
                logger.info("PostgreSQL schema initialized and default users verified.")
                return True
            except Exception as exc:
                logger.warning(
                    "PostgreSQL unreachable during init_db (%s). "
                    "Backend will operate in store-and-forward mode until DB recovers.",
                    exc,
                )
                self.schema_initialized = False
                return False

    async def ensure_initialized(self) -> bool:
        """Lazily initialize schema and seed users if startup occurred while DB was offline."""
        if self.schema_initialized:
            return True
        return await self.init_db()

    async def _seed_default_users(self) -> None:
        """Idempotently seed operator/engineer/viewer accounts."""
        async with self.session_factory() as session:
            async with session.begin():
                for username, raw_password, role in DEFAULT_USERS:
                    result = await session.execute(
                        select(User).where(User.username == username)
                    )
                    existing = result.scalar_one_or_none()
                    if existing is None:
                        user = User(
                            username=username,
                            password_hash=hash_password(raw_password),
                            role=role,
                            created_at=datetime.now(timezone.utc),
                        )
                        session.add(user)
                        await session.flush()
                        if self._auth_service is not None:
                            self._auth_service.update_cache_from_db_user(user)
                    else:
                        if self._auth_service is not None:
                            self._auth_service.update_cache_from_db_user(existing)

    async def ping(self) -> bool:
        """Run a lightweight connectivity check against PostgreSQL."""
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def dispose(self) -> None:
        """Cleanly dispose all pooled database connections."""
        try:
            await self.engine.dispose()
        except Exception as exc:
            logger.debug("Error disposing DB engine: %s", exc)
