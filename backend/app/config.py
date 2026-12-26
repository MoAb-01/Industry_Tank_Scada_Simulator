"""Configuration settings for the Industrial Tank SCADA Backend."""

from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent


class Settings(BaseSettings):
    """Application configuration loaded from environment variables with defaults."""

    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://scada@127.0.0.1:5432/tank_scada"
    plant_url: str = "http://127.0.0.1:8001"
    spool_db_path: str = str(BACKEND_DIR / "historian_spool.db")
    footprint_json_path: str = str(PROJECT_ROOT / "firmware" / "build" / "footprint.json")
    hmi_dist_dir: str = ""

    # JWT / Auth settings
    jwt_secret: str = "tk101-industrial-scada-hs256-secret-key-2026"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 720

    # Historian batching & resilience
    historian_flush_interval_ms: int = 250
    historian_batch_size: int = 25
    historian_drain_batch_size: int = 250
    historian_retry_min_s: float = 0.5
    historian_retry_max_s: float = 1.0
    historian_ring_size: int = 3600

    # WebSocket & HTTP client timeouts
    ws_broadcast_hz: float = 10.0
    plant_timeout_s: float = 3.0
    db_connect_timeout_s: float = 2.5
    db_command_timeout_s: float = 5.0
