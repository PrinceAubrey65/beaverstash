"""Ordered, forward-only migrations for Beaverstash's own metadata database.

Rules for adding a migration:
  * NEVER edit a released migration — add a new one at the end of MIGRATIONS.
  * Versions must stay unique and strictly increasing (unit-tested).
  * Every migration must be safe to re-run: use ``CREATE TABLE IF NOT EXISTS``
    or existence guards before ``ALTER``. MySQL DDL auto-commits, so a crash
    between a statement and its ``schema_migrations`` row must not break the
    next attempt.
  * Keep migrations quick and independent of application code where possible;
    they only receive a DB cursor and the Settings object.

The runner lives in ``db.py`` (``migrate()`` / ``ensure_migrated()``); it
acquires a MySQL advisory lock, applies pending versions in order, and records
each one in ``schema_migrations``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .config import Settings

Cursor = Any


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[Cursor, Settings], None]


def _column_names(cur: Cursor, db_name: str, table: str) -> set[str]:
    cur.execute(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (db_name, table),
    )
    names: set[str] = set()
    for row in cur.fetchall():
        # meta connections use DictCursor; tuples are supported for tests.
        names.add(str(row["COLUMN_NAME"] if isinstance(row, dict) else row[0]))
    return names


# ---------------------------------------------------------------- baseline

_BASELINE_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS projects (
        id               INT AUTO_INCREMENT PRIMARY KEY,
        name             VARCHAR(100) NOT NULL UNIQUE,
        slug             VARCHAR(100) NOT NULL UNIQUE,
        path             VARCHAR(1024) NOT NULL,
        database_name    VARCHAR(128) NULL,
        delivery_mode    ENUM('local','email','drive','both') NOT NULL DEFAULT 'local',
        email_to         VARCHAR(1024) NULL,
        drive_folder_name VARCHAR(255) NULL,
        drive_folder_id  VARCHAR(255) NULL,
        split_size_mb    INT NOT NULL DEFAULT 20,
        keep_last_n      INT NOT NULL DEFAULT 3,
        zip_password     VARCHAR(255) NULL,
        enabled          TINYINT(1) NOT NULL DEFAULT 1,
        created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                         ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS project_folders (
        id            INT AUTO_INCREMENT PRIMARY KEY,
        project_id    INT NOT NULL,
        relative_path VARCHAR(512) NOT NULL,
        UNIQUE KEY uq_project_folder (project_id, relative_path),
        CONSTRAINT fk_folders_project FOREIGN KEY (project_id)
            REFERENCES projects(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS backup_runs (
        id                  INT AUTO_INCREMENT PRIMARY KEY,
        project_id          INT NULL,
        project_name        VARCHAR(100) NULL,
        started_at          DATETIME NOT NULL,
        finished_at         DATETIME NULL,
        status              ENUM('running','success','failed','partial') NOT NULL DEFAULT 'running',
        zip_path            VARCHAR(1024) NULL,
        zip_size_bytes      BIGINT NULL,
        db_dump_size_bytes  BIGINT NULL,
        manifest            JSON NULL,
        email_sent          TINYINT(1) NOT NULL DEFAULT 0,
        drive_file_id       VARCHAR(255) NULL,
        drive_file_url      VARCHAR(1024) NULL,
        triggered_by        VARCHAR(50) NULL,
        delivery_state      JSON NULL,
        error_message       TEXT NULL,
        CONSTRAINT fk_runs_project FOREIGN KEY (project_id)
            REFERENCES projects(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS email_log (
        id              INT AUTO_INCREMENT PRIMARY KEY,
        run_id          INT NULL,
        project_id      INT NULL,
        project_name    VARCHAR(100) NULL,
        kind            VARCHAR(50) NOT NULL DEFAULT 'notification',
        recipients      VARCHAR(1024) NULL,
        subject         VARCHAR(255) NOT NULL,
        body            MEDIUMTEXT NULL,
        html_body       MEDIUMTEXT NULL,
        status          ENUM('pending','success','failed') NOT NULL DEFAULT 'pending',
        error_message   TEXT NULL,
        message_id      VARCHAR(255) NULL,
        created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        sent_at         DATETIME NULL,
        INDEX idx_email_log_run (run_id),
        INDEX idx_email_log_project (project_name),
        CONSTRAINT fk_emails_run FOREIGN KEY (run_id)
            REFERENCES backup_runs(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]


def _m001_baseline(cur: Cursor, settings: Settings) -> None:
    """Current full schema, IF NOT EXISTS so existing databases are adopted
    without touching their data."""
    for ddl in _BASELINE_TABLES:
        cur.execute(ddl)


def _m002_delivery_state(cur: Cursor, settings: Settings) -> None:
    """Very old databases predate backup_runs.delivery_state (resumable
    delivery); add it when missing. Fresh databases already have it."""
    if "delivery_state" not in _column_names(cur, settings.db_name, "backup_runs"):
        cur.execute("ALTER TABLE backup_runs ADD COLUMN delivery_state JSON NULL")


MIGRATIONS: list[Migration] = [
    Migration(1, "baseline schema (projects, folders, runs, email log)", _m001_baseline),
    Migration(2, "add backup_runs.delivery_state for legacy databases", _m002_delivery_state),
]
