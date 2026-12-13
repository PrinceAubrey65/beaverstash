"""MySQL metadata layer — beaverstash tracks projects & runs in its OWN database
(default name `beaverstash`). This is the ONLY database the tool writes to;
project databases are only ever read (SHOW DATABASES / SELECT + mysqldump).
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

import pymysql
import pymysql.cursors

from .config import SYSTEM_DATABASES, Settings
from .utils import slugify

SCHEMA = [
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
        error_message       TEXT NULL,
        CONSTRAINT fk_runs_project FOREIGN KEY (project_id)
            REFERENCES projects(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]


_USE_DEFAULT_DB = object()


def connect(settings: Settings, database: str | None = _USE_DEFAULT_DB, **kwargs: Any):
    """database=None means 'no database selected' (needed to CREATE DATABASE);
    omitting the argument selects the metadata DB."""
    settings.require_db()
    return pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name if database is _USE_DEFAULT_DB else database,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
        connect_timeout=10,
        **kwargs,
    )


def connect_for_dump(settings: Settings, database: str | None = None):
    """Connection as the read-only dump user (for SHOW DATABASES / listing)."""
    return pymysql.connect(
        host=settings.dump_host,
        port=settings.dump_port,
        user=settings.dump_user,
        password=settings.dump_password,
        database=database,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
        connect_timeout=10,
    )


@contextmanager
def meta_conn(settings: Settings) -> Iterator:
    conn = connect(settings)
    try:
        yield conn
    finally:
        conn.close()


def init_db(settings: Settings) -> None:
    """Create the metadata database (if needed) and its tables. Idempotent."""
    settings.require_db()
    # connect without a selected DB first so we can CREATE DATABASE IF NOT EXISTS
    conn = connect(settings, database=None)
    try:
        with conn.cursor() as cur:
            db_ident = "`" + settings.db_name.replace("`", "``") + "`"
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS {db_ident} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        conn.close()

    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            for stmt in SCHEMA:
                cur.execute(stmt)


def ping(settings: Settings) -> None:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            cur.fetchone()


# ---------------------------------------------------------------- projects

def slug_for_name(name: str, existing_slug: str | None = None) -> str:
    return slugify(name)


def create_project(settings: Settings, project: dict, folders: list[str]) -> int:
    project = dict(project)
    project.setdefault("slug", slugify(project["name"]))
    cols = [
        "name", "slug", "path", "database_name", "delivery_mode", "email_to",
        "drive_folder_name", "drive_folder_id", "split_size_mb", "keep_last_n",
        "zip_password", "enabled",
    ]
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            placeholders = ", ".join(["%s"] * len(cols))
            col_sql = ", ".join(cols)
            cur.execute(
                f"INSERT INTO projects ({col_sql}) VALUES ({placeholders})",
                [project.get(c) for c in cols],
            )
            pid = cur.lastrowid
            for rel in folders:
                cur.execute(
                    "INSERT IGNORE INTO project_folders (project_id, relative_path) VALUES (%s, %s)",
                    (pid, rel),
                )
    return pid


def get_project(settings: Settings, name_or_slug: str) -> dict | None:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM projects WHERE name = %s OR slug = %s",
                (name_or_slug, slugify(name_or_slug)),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                "SELECT relative_path FROM project_folders WHERE project_id = %s ORDER BY relative_path",
                (row["id"],),
            )
            row["folders"] = [r["relative_path"] for r in cur.fetchall()]
            return row


def list_projects(settings: Settings, enabled_only: bool = False) -> list[dict]:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            sql = "SELECT * FROM projects"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY name"
            cur.execute(sql)
            rows = cur.fetchall()
            for row in rows:
                cur.execute(
                    "SELECT relative_path FROM project_folders WHERE project_id = %s ORDER BY relative_path",
                    (row["id"],),
                )
                row["folders"] = [r["relative_path"] for r in cur.fetchall()]
            return rows


def update_project(settings: Settings, project_id: int, fields: dict, folders: list[str] | None = None) -> None:
    allowed = {
        "name", "slug", "path", "database_name", "delivery_mode", "email_to",
        "drive_folder_name", "drive_folder_id", "split_size_mb", "keep_last_n",
        "zip_password", "enabled",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            if fields:
                assignments = ", ".join(f"{k} = %s" for k in fields)
                cur.execute(
                    f"UPDATE projects SET {assignments} WHERE id = %s",
                    [*fields.values(), project_id],
                )
            if folders is not None:
                cur.execute("DELETE FROM project_folders WHERE project_id = %s", (project_id,))
                for rel in folders:
                    cur.execute(
                        "INSERT IGNORE INTO project_folders (project_id, relative_path) VALUES (%s, %s)",
                        (project_id, rel),
                    )


def delete_project(settings: Settings, name_or_slug: str) -> bool:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM projects WHERE name = %s OR slug = %s",
                (name_or_slug, slugify(name_or_slug)),
            )
            return cur.rowcount > 0


def database_owner_map(settings: Settings) -> dict[str, str]:
    """database_name -> project name, for projects that claimed a database."""
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT database_name, name FROM projects WHERE database_name IS NOT NULL"
            )
            return {r["database_name"]: r["name"] for r in cur.fetchall()}


def list_user_databases(settings: Settings) -> list[str]:
    """All non-system databases visible to the dump user. Read-only."""
    conn = connect_for_dump(settings, database=None)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW DATABASES")
            rows = cur.fetchall()
    finally:
        conn.close()
    names = []
    for r in rows:
        name = list(r.values())[0]
        if name not in SYSTEM_DATABASES and name != settings.db_name:
            names.append(name)
    return sorted(names)


# ---------------------------------------------------------------- runs

def start_run(settings: Settings, project: dict, triggered_by: str) -> int:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_runs (project_id, project_name, started_at, status, triggered_by) "
                "VALUES (%s, %s, %s, 'running', %s)",
                (project.get("id"), project.get("name"), datetime.now(), triggered_by),
            )
            return cur.lastrowid


def finish_run(settings: Settings, run_id: int, **fields: Any) -> None:
    allowed = {
        "status", "zip_path", "zip_size_bytes", "db_dump_size_bytes", "manifest",
        "email_sent", "drive_file_id", "drive_file_url", "error_message",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields.get("manifest") is not None and not isinstance(fields["manifest"], str):
        fields["manifest"] = json.dumps(fields["manifest"])
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            if fields:
                assignments = ", ".join(f"{k} = %s" for k in fields)
                cur.execute(
                    f"UPDATE backup_runs SET {assignments}, finished_at = %s WHERE id = %s",
                    [*fields.values(), datetime.now(), run_id],
                )
            else:
                cur.execute(
                    "UPDATE backup_runs SET finished_at = %s WHERE id = %s",
                    (datetime.now(), run_id),
                )


def list_runs(settings: Settings, project_name: str | None = None, limit: int = 20) -> list[dict]:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            if project_name:
                cur.execute(
                    "SELECT * FROM backup_runs WHERE project_name = %s ORDER BY id DESC LIMIT %s",
                    (project_name, limit),
                )
            else:
                cur.execute(
                    "SELECT * FROM backup_runs ORDER BY id DESC LIMIT %s", (limit,)
                )
            return cur.fetchall()
