"""Settings loaded from .env (see .env.example). Secrets never leave this module
except to the services that need them (MySQL, Gmail, Google)."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # metadata DB (beaverstash's own tracking DB)
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "beaverstash"
    db_password: str = ""
    db_name: str = "beaverstash"

    # read-only dump user (falls back to metadata user when unset)
    dump_db_host: str = ""
    dump_db_port: int = 3306
    dump_db_user: str = ""
    dump_db_password: str = ""

    # Gmail
    gmail_address: str = ""
    gmail_app_password: str = ""
    email_from_name: str = "Beaverstash Backups"
    # Where Drive-only delivery notifications go when a project has no
    # email_to of its own (fallback: the Gmail address itself).
    notification_email: str = ""

    # Google Drive
    google_credentials_path: Path = REPO_ROOT / "credentials.json"
    google_token_path: Path = REPO_ROOT / "token.json"
    google_drive_root_folder: str = "Beaverstash Backups"

    # defaults
    default_keep_last_n: int = 3
    default_split_size_mb: int = 20
    delivery_retries: int = 1   # extra in-run rounds that re-send only failed email parts
    drive_retries: int = 2      # total Drive upload attempts per run before giving up
    backups_root: Path = REPO_ROOT / "backups"
    server_label: str = ""

    @property
    def dump_host(self) -> str:
        return self.dump_db_host or self.db_host

    @property
    def dump_port(self) -> int:
        return self.dump_db_port or self.db_port

    @property
    def dump_user(self) -> str:
        return self.dump_db_user or self.db_user

    @property
    def dump_password(self) -> str:
        return self.dump_db_password or self.db_password

    @property
    def server_name(self) -> str:
        return self.server_label or socket.gethostname()

    @property
    def gmail_configured(self) -> bool:
        return bool(self.gmail_address and self.gmail_app_password)

    def require_db(self) -> None:
        if not self.db_password:
            raise RuntimeError(
                "DB_PASSWORD is not set in .env (copy .env.example to .env first)."
            )

    def require_gmail(self) -> None:
        if not self.gmail_configured:
            raise RuntimeError(
                "Gmail is not configured: set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env."
            )


def load_settings(env_path: Path | None = None) -> Settings:
    load_dotenv(env_path or REPO_ROOT / ".env")

    def _path(name: str, default: str) -> Path:
        raw = os.getenv(name, default)
        p = Path(raw).expanduser()
        return p if p.is_absolute() else REPO_ROOT / p

    backups_root_raw = os.getenv("BACKUPS_ROOT", "backups")
    backups_root = Path(backups_root_raw).expanduser()
    if not backups_root.is_absolute():
        backups_root = REPO_ROOT / backups_root

    return Settings(
        db_host=os.getenv("DB_HOST", "127.0.0.1"),
        db_port=int(os.getenv("DB_PORT", "3306") or 3306),
        db_user=os.getenv("DB_USER", "beaverstash"),
        db_password=os.getenv("DB_PASSWORD", ""),
        db_name=os.getenv("DB_NAME", "beaverstash"),
        dump_db_host=os.getenv("DUMP_DB_HOST", ""),
        dump_db_port=int(os.getenv("DUMP_DB_PORT", "0") or 0),
        dump_db_user=os.getenv("DUMP_DB_USER", ""),
        dump_db_password=os.getenv("DUMP_DB_PASSWORD", ""),
        gmail_address=os.getenv("GMAIL_ADDRESS", ""),
        # Gmail app passwords are often pasted with spaces — strip them.
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", ""),
        email_from_name=os.getenv("EMAIL_FROM_NAME", "Beaverstash Backups"),
        notification_email=os.getenv("NOTIFICATION_EMAIL", ""),
        google_credentials_path=_path("GOOGLE_CREDENTIALS_PATH", "credentials.json"),
        google_token_path=_path("GOOGLE_TOKEN_PATH", "token.json"),
        google_drive_root_folder=os.getenv("GOOGLE_DRIVE_ROOT_FOLDER", "Beaverstash Backups"),
        default_keep_last_n=int(os.getenv("DEFAULT_KEEP_LAST_N", "3") or 3),
        default_split_size_mb=int(os.getenv("DEFAULT_SPLIT_SIZE_MB", "20") or 20),
        delivery_retries=int(os.getenv("DELIVERY_RETRIES", "1") or 0),
        drive_retries=int(os.getenv("DRIVE_RETRIES", "2") or 1),
        backups_root=backups_root,
        server_label=os.getenv("SERVER_LABEL", ""),
    )
