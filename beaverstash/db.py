"""MySQL metadata layer — beaverstash tracks projects & runs in its OWN database
(default name `beaverstash`). This is the ONLY database the tool writes to;
project databases are only ever read (SHOW DATABASES / SELECT + mysqldump).
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

import pymysql
import pymysql.cursors

from .config import SYSTEM_DATABASES, Settings
from .migrations import MIGRATIONS
from .utils import slugify

# Book-keeping for the versioned migrations in beaverstash/migrations.py.
SCHEMA_MIGRATIONS_TABLE = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version      INT PRIMARY KEY,
        name         VARCHAR(200) NOT NULL,
        applied_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        execution_ms INT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def _latest_version() -> int:
    return MIGRATIONS[-1].version if MIGRATIONS else 0


def _migration_lock_name(settings: Settings) -> str:
    # MySQL advisory lock names are limited to 64 characters.
    return f"beaverstash:{settings.db_name}:migrate"[:64]


def _row_value(row: Any, key: str, index: int = 0) -> Any:
    """Read a column from a DictCursor row (tuples are tolerated for tests)."""
    if isinstance(row, dict):
        return row.get(key)
    if isinstance(row, (tuple, list)):
        return row[index]
    return row


def _read_applied(cur) -> set[int]:
    """Versions already recorded; an absent schema_migrations means none."""
    try:
        cur.execute("SELECT version FROM schema_migrations")
    except pymysql.err.ProgrammingError:
        return set()
    return {int(_row_value(r, "version")) for r in cur.fetchall()}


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


def init_db(settings: Settings) -> list[tuple[int, str]]:
    """Create the metadata database (if needed) and apply every migration.

    Returns the migrations applied by this call (empty when already current).
    """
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
    return migrate(settings)


def migrate(settings: Settings) -> list[tuple[int, str]]:
    """Apply pending schema migrations in order; returns [(version, name), ...].

    Safe under concurrency: a MySQL advisory lock serializes migrators (cron,
    manual `backup.py migrate`, another host). The fast path is a single SELECT
    when the schema is already current.
    """
    settings.require_db()
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            applied = _read_applied(cur)
            if all(m.version in applied for m in MIGRATIONS):
                return []

            lock_name = _migration_lock_name(settings)
            cur.execute("SELECT GET_LOCK(%s, 30) AS ok", (lock_name,))
            if not _row_value(cur.fetchone(), "ok"):
                raise RuntimeError(
                    f"Could not acquire the schema migration lock '{lock_name}' "
                    "within 30s — another migration may be running. Try again."
                )
            try:
                # Another process may have applied migrations while we waited.
                applied = _read_applied(cur)
                if not applied:
                    cur.execute(SCHEMA_MIGRATIONS_TABLE)
                newly: list[tuple[int, str]] = []
                for migration in MIGRATIONS:
                    if migration.version in applied:
                        continue
                    started = time.monotonic()
                    migration.apply(cur, settings)
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, name, execution_ms) "
                        "VALUES (%s, %s, %s)",
                        (migration.version, migration.name, elapsed_ms),
                    )
                    newly.append((migration.version, migration.name))
                return newly
            finally:
                try:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass


def migration_status(settings: Settings) -> dict:
    """Describe the metadata schema state for `migrate --status` and doctor."""
    latest = _latest_version()
    pending_all = [(m.version, m.name) for m in MIGRATIONS]
    try:
        with meta_conn(settings) as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "SELECT version, name FROM schema_migrations ORDER BY version"
                    )
                    rows = cur.fetchall()
                    applied = [
                        (int(_row_value(r, "version")), str(_row_value(r, "name", 1)))
                        for r in rows
                    ]
                except pymysql.err.ProgrammingError:
                    applied = []
    except pymysql.err.OperationalError as exc:
        if exc.args and exc.args[0] == 1049:  # unknown database
            return {"initialized": False, "current": 0, "latest": latest,
                    "applied": [], "pending": pending_all}
        raise
    done = {version for version, _ in applied}
    pending = [(m.version, m.name) for m in MIGRATIONS if m.version not in done]
    current = max(done, default=0)
    return {"initialized": True, "current": current, "latest": latest,
            "applied": applied, "pending": pending}


def ensure_migrated(settings: Settings) -> None:
    """Apply pending schema migrations before metadata writes.

    Called automatically by run/email writes. It is intentionally called
    `ensure_...`: ``backup.py migrate`` is the explicit production step, and
    this is the safety net if a deploy forgets it. One SELECT when current.
    """
    migrate(settings)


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
    ensure_migrated(settings)
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_runs (project_id, project_name, started_at, status, triggered_by) "
                "VALUES (%s, %s, %s, 'running', %s)",
                (project.get("id"), project.get("name"), datetime.now(), triggered_by),
            )
            return cur.lastrowid


def finish_run(settings: Settings, run_id: int, **fields: Any) -> None:
    ensure_migrated(settings)
    allowed = {
        "status", "zip_path", "zip_size_bytes", "db_dump_size_bytes", "manifest",
        "email_sent", "drive_file_id", "drive_file_url", "error_message", "delivery_state",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    for key in ("manifest", "delivery_state"):
        if fields.get(key) is not None and not isinstance(fields[key], str):
            fields[key] = json.dumps(fields[key])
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
            rows = cur.fetchall()
            for row in rows:
                row["delivery_state"] = _parse_state(row.get("delivery_state"))
            return rows


def get_run(settings: Settings, run_id: int) -> dict | None:
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM backup_runs WHERE id = %s", (run_id,))
            row = cur.fetchone()
            if row:
                row["delivery_state"] = _parse_state(row.get("delivery_state"))
            return row


def _parse_state(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def delivery_incomplete(state: dict) -> bool:
    """True if a stored delivery_state shows email parts or Drive still owed."""
    email = state.get("email") or {}
    if email.get("failed"):
        return True
    drive = state.get("drive") or {}
    if drive.get("attempted") and not drive.get("complete"):
        return True
    return False


def get_retryable_run(settings: Settings, project_name: str | None = None,
                      run_id: int | None = None) -> dict | None:
    """Latest run whose delivery is incomplete (for `retry-delivery`).

    With run_id, returns that run regardless (explicit operator choice);
    without, the newest partial/failed run for the project that still owes
    email parts or a Drive upload.
    """
    if run_id is not None:
        return get_run(settings, run_id)
    ensure_migrated(settings)
    runs = list_runs(settings, project_name=project_name, limit=50)
    for run in runs:
        if run.get("status") not in ("partial", "failed"):
            continue
        state = _parse_state(run.get("delivery_state"))
        if delivery_incomplete(state):
            run["delivery_state"] = state
            return run
        # runs recorded before delivery_state existed: a partial run with an
        # email/drive error is still worth retrying from scratch delivery
        if not state and run.get("zip_path"):
            run["delivery_state"] = state
            return run
    return None


# ---------------------------------------------------------------- emails

def log_email(
    settings: Settings,
    *,
    kind: str,
    subject: str,
    recipients: str | None = None,
    body: str | None = None,
    html_body: str | None = None,
    status: str = "pending",
    error_message: str | None = None,
    project_id: int | None = None,
    project_name: str | None = None,
    run_id: int | None = None,
    message_id: str | None = None,
) -> int:
    """Record one outgoing email (content + outcome) in email_log; returns its id."""
    ensure_migrated(settings)
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO email_log (run_id, project_id, project_name, kind, recipients, "
                "subject, body, html_body, status, error_message, message_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (run_id, project_id, project_name, kind, recipients, subject, body,
                 html_body, status, error_message, message_id),
            )
            return cur.lastrowid


def finish_email_log(settings: Settings, log_id: int, status: str,
                     error_message: str | None = None) -> None:
    """Mark a logged email as sent (success) or failed (with the SMTP error)."""
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE email_log SET status = %s, error_message = %s, sent_at = %s "
                "WHERE id = %s",
                (status, error_message,
                 datetime.now() if status in {"success", "failed"} else None, log_id),
            )


def list_email_log(settings: Settings, project_name: str | None = None,
                   limit: int = 20) -> list[dict]:
    """Recent email records (without the bulky body columns)."""
    ensure_migrated(settings)
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            sql = (
                "SELECT id, run_id, project_id, project_name, kind, recipients, subject, "
                "status, error_message, message_id, created_at, sent_at FROM email_log"
            )
            params: list[Any] = []
            if project_name:
                sql += " WHERE project_name = %s"
                params.append(project_name)
            sql += " ORDER BY id DESC LIMIT %s"
            params.append(limit)
            cur.execute(sql, params)
            return cur.fetchall()


def get_email_log(settings: Settings, log_id: int) -> dict | None:
    """One email record including its plain-text and HTML content."""
    ensure_migrated(settings)
    with meta_conn(settings) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM email_log WHERE id = %s", (log_id,))
            return cur.fetchone()
