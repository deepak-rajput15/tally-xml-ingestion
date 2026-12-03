"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB


@dataclass(frozen=True)
class Config:
    """Service configuration."""

    host: str
    port: int
    db_path: str
    migrations_dir: Path
    max_upload_bytes: int
    log_level: str

    @classmethod
    def from_env(cls) -> "Config":
        """Build configuration from environment variables with safe defaults."""
        project_root = Path(__file__).resolve().parent.parent
        default_db = str(project_root / "data" / "tally_ingestor.db")
        migrations_dir = Path(
            os.environ.get("TALLY_MIGRATIONS_DIR", str(project_root / "migrations"))
        )
        max_bytes_raw = os.environ.get(
            "MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES)
        )
        max_upload_bytes = int(max_bytes_raw)
        if max_upload_bytes <= 0:
            raise ValueError("MAX_UPLOAD_BYTES must be positive")

        port = int(os.environ.get("PORT", "8000"))
        return cls(
            host=os.environ.get("HOST", "127.0.0.1"),
            port=port,
            db_path=os.environ.get("DB_PATH", default_db),
            migrations_dir=migrations_dir,
            max_upload_bytes=max_upload_bytes,
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )
