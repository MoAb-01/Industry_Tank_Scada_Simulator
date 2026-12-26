"""JWT HS256 authentication, bcrypt password hashing, and RBAC dependencies."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from sqlalchemy import select

from .config import Settings
from .models import User

logger = logging.getLogger(__name__)

# Default seeded credentials per docs/INTERFACE_CONTRACT.md
DEFAULT_USERS: list[tuple[str, str, str]] = [
    ("operator", "scada123", "OPERATOR"),
    ("engineer", "eng123", "ENGINEER"),
    ("viewer", "view123", "VIEWER"),
]

VALID_ROLES = frozenset({"OPERATOR", "ENGINEER", "VIEWER"})

bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    salt = bcrypt.gensalt(rounds=10)
    return bcrypt.hashpw(plain_password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), password_hash.encode("utf-8")
        )
    except Exception:
        return False


@dataclass(slots=True)
class AuthenticatedUser:
    """Represents an authenticated operator/engineer/viewer extracted from JWT."""

    id: int | None
    username: str
    role: str


class AuthService:
    """Handles user authentication, JWT token lifecycle, and DB-outage-safe user cache."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Fallback in-memory credential cache so operators can still authenticate
        # and issue E-STOP/commands even during a PostgreSQL historian outage.
        self._fallback_users: dict[str, dict[str, object]] = {
            username: {
                "id": idx + 1,
                "username": username,
                "password_hash": hash_password(password),
                "role": role,
            }
            for idx, (username, password, role) in enumerate(DEFAULT_USERS)
        }

    def update_cache_from_db_user(self, user: User) -> None:
        self._fallback_users[user.username] = {
            "id": user.id,
            "username": user.username,
            "password_hash": user.password_hash,
            "role": user.role,
        }

    async def authenticate_user(
        self, username: str, password: str, session_factory
    ) -> AuthenticatedUser | None:
        """Validate credentials against PostgreSQL, falling back to cache on DB outage."""
        try:
            async with session_factory() as session:
                result = await session.execute(
                    select(User).where(User.username == username)
                )
                user = result.scalar_one_or_none()
                if user is not None:
                    self.update_cache_from_db_user(user)
                    if verify_password(password, user.password_hash):
                        return AuthenticatedUser(
                            id=user.id, username=user.username, role=user.role
                        )
                    return None
                # If DB is reachable and user does not exist, reject cleanly
                return None
        except Exception as exc:
            logger.warning(
                "PostgreSQL unavailable during login for '%s' (%s); using in-memory auth cache",
                username,
                exc,
            )
            cached = self._fallback_users.get(username)
            if cached and verify_password(password, str(cached["password_hash"])):
                return AuthenticatedUser(
                    id=int(cached["id"]),  # type: ignore[arg-type]
                    username=str(cached["username"]),
                    role=str(cached["role"]),
                )
            return None

    def create_access_token(self, user: AuthenticatedUser) -> str:
        """Issue an HS256 JWT containing username, role, and expiration."""
        now = datetime.now(timezone.utc)
        exp = now + timedelta(minutes=self._settings.jwt_expire_minutes)
        payload = {
            "sub": user.username,
            "role": user.role,
            "uid": user.id,
            "iat": int(now.timestamp()),
            "exp": int(exp.timestamp()),
        }
        return jwt.encode(
            payload,
            self._settings.jwt_secret,
            algorithm=self._settings.jwt_algorithm,
        )

    def decode_token(self, token: str) -> AuthenticatedUser:
        """Decode and validate an HS256 Bearer JWT."""
        try:
            payload = jwt.decode(
                token,
                self._settings.jwt_secret,
                algorithms=[self._settings.jwt_algorithm],
            )
            username = payload.get("sub")
            role = payload.get("role")
            uid = payload.get("uid")
            if not username or role not in VALID_ROLES:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid authentication token payload",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return AuthenticatedUser(
                id=int(uid) if uid is not None else None,
                username=str(username),
                role=str(role),
            )
        except JWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired authentication token",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedUser:
    """FastAPI dependency requiring a valid Bearer JWT."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    auth_service: AuthService = request.app.state.auth_service
    return auth_service.decode_token(credentials.credentials)


def require_roles(allowed_roles: Iterable[str]) -> Callable[..., AuthenticatedUser]:
    """Return a FastAPI dependency enforcing RBAC roles on mutating endpoints."""
    allowed = frozenset(allowed_roles)

    async def _role_guard(
        user: AuthenticatedUser = Depends(get_current_user),
    ) -> AuthenticatedUser:
        if user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Role '{user.role}' is not authorized for this operation "
                    f"(required: {', '.join(sorted(allowed))})"
                ),
            )
        return user

    return _role_guard
