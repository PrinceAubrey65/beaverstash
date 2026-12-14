#!/usr/bin/env python3
"""Beaverstash CLI.

    backup.py init-db                 create metadata DB + tables
    backup.py add-project             interactive setup wizard
    backup.py list-projects
    backup.py edit-project <name>
    backup.py delete-project <name>
    backup.py list-backups [project]
    backup.py list-emails [project] [--limit N]   # emails recorded in the metadata DB
    backup.py show-email <id>                     # one email with its stored content
    backup.py migrate [--status|--check] [--backup]  # apply pending schema migrations
    backup.py run [project|--all] [--dry-run] [--interactive-drive-auth]
    backup.py retry-delivery <project> [--run-id N]   # re-send only failed parts / finish Drive upload
    backup.py doctor
    backup.py test-email <address>
    backup.py test-drive [--interactive]

Cron (non-interactive):
    0 2 * * * cd /path/to/beaverstash && .venv/bin/python backup.py run --all >> logs/cron.log 2>&1
"""
from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from beaverstash import __version__, db as meta_db
from beaverstash.backup import mysqldump_path, retry_delivery, run_project_backup
from beaverstash.config import load_settings
from beaverstash.picker import choose, is_interactive_tty
from beaverstash.utils import human_size


@contextmanager
def run_lock(settings):
    """Prevent overlapping cron runs."""
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    lock_path = log_dir / "backup.lock"
    fh = lock_path.open("w")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("⚠ Another backup run is already in progress (logs/backup.lock). Exiting.")
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()


def cmd_init_db(args) -> int:
    settings = load_settings()
    applied = meta_db.init_db(settings)
    status = meta_db.migration_status(settings)
    print(f"✅ Metadata database '{settings.db_name}' is ready "
          f"(schema version {status['current']}).")
    for version, name in applied:
        print(f"   applied {version:03d} — {name}")
    return 0


def _snapshot_metadata_db(settings) -> Path:
    """Dump the metadata DB to backups/_metadata/ before migrating (mode 600)."""
    out_dir = settings.backups_root / "_metadata"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{settings.db_name}_{datetime.now():%Y-%m-%d_%H%M%S}.sql"
    env = dict(os.environ)
    env["MYSQL_PWD"] = settings.db_password  # keeps the password out of argv/ps
    cmd = [
        mysqldump_path(), "--single-transaction", "--skip-lock-tables",
        "--no-tablespaces", "--routines", "--triggers",
        f"--host={settings.db_host}", f"--port={settings.db_port}",
        f"--user={settings.db_user}", "--", settings.db_name,
    ]
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        subprocess.run(cmd, env=env, stdout=fh, check=True)
    return out_path


def cmd_migrate(args) -> int:
    settings = load_settings()

    if args.status or args.check:
        status = meta_db.migration_status(settings)
        if not status["initialized"]:
            print(f"Metadata database '{settings.db_name}' does not exist. "
                  "Run: python backup.py init-db")
            return 1 if args.check else 0
        print(f"Metadata schema: version {status['current']} "
              f"(latest {status['latest']})")
        for version, name in status["applied"]:
            print(f"  ✓ {version:03d} {name}")
        if status["pending"]:
            print("Pending migrations:")
            for version, name in status["pending"]:
                print(f"  • {version:03d} {name}")
        else:
            print("Schema is up to date.")
        return 1 if (args.check and status["pending"]) else 0

    status = meta_db.migration_status(settings)
    if not status["initialized"]:
        print(f"Metadata database '{settings.db_name}' does not exist. "
              "Run: python backup.py init-db")
        return 1
    if not status["pending"]:
        print(f"✅ Schema is already up to date (version {status['current']}).")
        return 0
    if args.backup:
        snapshot = _snapshot_metadata_db(settings)
        print(f"📦 Metadata DB snapshot: {snapshot}")
    applied = meta_db.migrate(settings)
    current = meta_db.migration_status(settings)["current"]
    print(f"✅ Applied {len(applied)} migration(s); schema version {current}.")
    for version, name in applied:
        print(f"   {version:03d} — {name}")
    return 0


def cmd_add_project(args) -> int:
    from beaverstash.wizard import add_project_flow

    settings = load_settings()
    add_project_flow(settings)
    return 0


def cmd_list_projects(args) -> int:
    settings = load_settings()
    projects = meta_db.list_projects(settings)
    if not projects:
        print("No projects yet. Run: backup.py add-project")
        return 0
    for p in projects:
        status = "enabled" if p["enabled"] else "DISABLED"
        print(f"- {p['name']} ({status})")
        print(f"    path:     {p['path']}")
        print(f"    folders:  {', '.join(p.get('folders') or []) or '(none)'}")
        print(f"    database: {p['database_name'] or '(none)'}")
        print(f"    delivery: {p['delivery_mode']}"
              + (f" → {p['email_to']}" if p.get("email_to") else "")
              + (f" → Drive/{p.get('drive_folder_name')}" if p.get("drive_folder_name") else ""))
        print(f"    keep:     last {p['keep_last_n']} local zips, split >{p['split_size_mb']} MB")
    return 0


def cmd_edit_project(args) -> int:
    from beaverstash.wizard import edit_project_flow

    settings = load_settings()
    edit_project_flow(settings, args.name)
    return 0


def cmd_delete_project(args) -> int:
    settings = load_settings()
    if meta_db.delete_project(settings, args.name):
        print(f"✅ Project '{args.name}' deleted (local zip files under backups/ were NOT deleted).")
        return 0
    print(f"No project named '{args.name}'.")
    return 1


def cmd_list_backups(args) -> int:
    settings = load_settings()
    runs = meta_db.list_runs(settings, project_name=args.project, limit=50)
    if not runs:
        print("No backup runs recorded yet.")
        return 0
    for r in runs:
        zip_size = human_size(r["zip_size_bytes"]) if r.get("zip_size_bytes") else "-"
        print(f"#{r['id']} [{r['status']}] {r['project_name']}  {r['started_at']}  "
              f"zip={zip_size}  email={'yes' if r['email_sent'] else 'no'}  "
              f"drive={r['drive_file_url'] or '-'}")
        if r.get("error_message"):
            print(f"    error: {r['error_message']}")
        state = r.get("delivery_state") or {}
        email_state = state.get("email") or {}
        if email_state.get("failed"):
            print(f"    delivery incomplete: email parts failed {email_state['failed']} "
                  f"(retry with: backup.py retry-delivery {r['project_name']})")
        elif (state.get("drive") or {}).get("attempted") and not (state.get("drive") or {}).get("complete"):
            print(f"    delivery incomplete: Drive upload pending "
                  f"(retry with: backup.py retry-delivery {r['project_name']})")
    return 0


def cmd_run(args) -> int:
    settings = load_settings()
    if args.all:
        projects = meta_db.list_projects(settings, enabled_only=True)
        if not projects:
            print("No enabled projects. Run: backup.py add-project")
            return 1
    else:
        project = meta_db.get_project(settings, args.project)
        if not project:
            print(f"No project named '{args.project}'. Run `list-projects` to see them.")
            return 1
        projects = [project]

    exit_code = 0
    with run_lock(settings):
        for project in projects:
            print(f"▶ Backup: {project['name']}"
                  + (" (dry run)" if args.dry_run else ""))
            result = run_project_backup(
                settings, project, triggered_by="cron" if args.all else "cli",
                dry_run=args.dry_run, interactive_drive=args.interactive_drive_auth,
            )
            if args.dry_run:
                est = result.get("estimate", {})
                print(f"  folders would be ~{human_size(est.get('total_bytes', 0))}:")
                for rel, size in (est.get("per_folder") or {}).items():
                    print(f"    {rel}: {human_size(size)}")
                if result.get("database_name"):
                    print(f"  database '{result['database_name']}' would be dumped with mysqldump (read-only)")
                for w in result.get("warnings", []):
                    print(f"  ⚠ {w}")
                continue
            print(f"  status: {result['status']}"
                  + (f"  zip: {result['zip_path']} ({human_size(result['zip_size_bytes'] or 0)})"
                     if result.get("zip_path") else ""))
            for note in result.get("delivery_notes", []):
                print(f"  ✓ {note}")
            for w in result.get("warnings", []):
                print(f"  ⚠ {w}")
            if result.get("error_message"):
                print(f"  ✗ {result['error_message']}")
                exit_code = 1
            if result["status"] not in {"success", "dry-run"}:
                exit_code = 1 if result["status"] == "failed" else max(exit_code, 0)
    return exit_code


def cmd_retry_delivery(args) -> int:
    settings = load_settings()
    project = meta_db.get_project(settings, args.project)
    if not project:
        print(f"No project named '{args.project}'. Run `list-projects` to see them.")
        return 1
    run = meta_db.get_retryable_run(settings, project_name=project["name"], run_id=args.run_id)
    if not run:
        print(f"No incomplete delivery found for '{project['name']}' "
              "(nothing to retry — latest runs delivered fully, or no runs yet).")
        return 1
    if run.get("project_name") and run["project_name"] != project["name"]:
        print(f"Run #{run['id']} belongs to project '{run['project_name']}', not '{project['name']}'.")
        return 1
    print(f"▶ Retrying delivery for run #{run['id']} ({project['name']}) — "
          "only missing email parts / Drive upload will be attempted.")
    with run_lock(settings):
        result = retry_delivery(
            settings, project, run, interactive_drive=args.interactive_drive_auth,
        )
    print(f"  status: {result['status']}")
    if result.get("email_parts_total"):
        print(f"  email parts: {len(result.get('email_parts_sent') or [])}/"
              f"{result['email_parts_total']} sent"
              + (f" (still failed: {', '.join(str(i) for i in result.get('email_parts_failed') or [])})"
                 if result.get("email_parts_failed") else ""))
    for note in result.get("delivery_notes", []):
        print(f"  ✓ {note}")
    for w in result.get("warnings", []):
        print(f"  ⚠ {w}")
    if result.get("error_message"):
        print(f"  ✗ {result['error_message']}")
    return 0 if result["status"] == "success" else 1


def cmd_list_emails(args) -> int:
    settings = load_settings()
    rows = meta_db.list_email_log(settings, project_name=args.project, limit=args.limit)
    if not rows:
        print("No emails recorded yet.")
        return 0
    for r in rows:
        when = r.get("sent_at") or r.get("created_at")
        print(f"#{r['id']} [{r['status']}] {r['kind']}  {r.get('project_name') or '-'}  {when}")
        print(f"    to:      {r.get('recipients') or '-'}")
        print(f"    subject: {r.get('subject')}")
        if r.get("error_message"):
            print(f"    error:   {r['error_message']}")
    return 0


def cmd_show_email(args) -> int:
    settings = load_settings()
    row = meta_db.get_email_log(settings, args.id)
    if not row:
        print(f"No email #{args.id} recorded.")
        return 1
    print(f"#{row['id']} [{row['status']}] {row['kind']}")
    print(f"to:      {row.get('recipients') or '-'}")
    print(f"subject: {row['subject']}")
    print(f"created: {row.get('created_at')}   sent: {row.get('sent_at') or '-'}")
    if row.get("error_message"):
        print(f"error:   {row['error_message']}")
    print("-" * 60)
    print(row.get("body") or "(no text body recorded)")
    if row.get("html_body"):
        print("-" * 60)
        print("(an HTML version is stored in the html_body column as well)")
    return 0


def cmd_doctor(args) -> int:
    settings = load_settings()
    ok = True

    def line(label, good, detail="", critical=True):
        nonlocal ok
        if good:
            mark = "✅"
        elif critical:
            mark = "❌"
            ok = False
        else:
            mark = "⚠️"
        print(f"{mark} {label}" + (f" — {detail}" if detail else ""))

    print(f"Beaverstash {__version__} doctor (server: {settings.server_name})")
    dump_bin = shutil.which("mysqldump")
    line("mysqldump on PATH", bool(dump_bin), dump_bin or "install mysql-client / mariadb-client")
    line(".env DB_PASSWORD set", bool(settings.db_password))
    if settings.db_password:
        try:
            meta_db.ping(settings)
            line("Metadata DB connection", True, f"{settings.db_host}:{settings.db_port}/{settings.db_name}")
        except Exception as exc:
            line("Metadata DB connection", False, str(exc))
        try:
            status = meta_db.migration_status(settings)
            if not status["initialized"]:
                line("Metadata schema", False,
                     "database not initialized — run: backup.py init-db")
            elif status["pending"]:
                pending = ", ".join(f"{v:03d}" for v, _ in status["pending"])
                line("Metadata schema", False,
                     f"version {status['current']} — pending: {pending} "
                     "(run: backup.py migrate)")
            else:
                line("Metadata schema", True,
                     f"version {status['current']} (up to date)")
        except Exception as exc:
            line("Metadata schema", False, str(exc))
        try:
            dbs = meta_db.list_user_databases(settings)
            line("Dump user can list databases", True, f"{len(dbs)} user database(s) visible")
        except Exception as exc:
            line("Dump user can list databases", False, str(exc))
    line("Backups root writable", settings.backups_root.parent.exists(),
         str(settings.backups_root))
    try:
        settings.backups_root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(settings.backups_root).free
        line("Disk space at backups root", free > 100 * 1024 * 1024, f"{human_size(free)} free")
    except Exception as exc:
        line("Disk space at backups root", False, str(exc))
    line("Gmail configured", settings.gmail_configured,
         settings.gmail_address or "set GMAIL_ADDRESS/GMAIL_APP_PASSWORD in .env",
         critical=False)
    line("Drive credentials file", settings.google_credentials_path.exists(),
         str(settings.google_credentials_path), critical=False)
    line("Drive token (first interactive auth done)", settings.google_token_path.exists(),
         str(settings.google_token_path), critical=False)
    try:
        projects = meta_db.list_projects(settings) if settings.db_password else []
        for p in projects:
            exists = Path(p["path"]).exists()
            line(f"Project '{p['name']}' path exists", exists, p["path"])
    except Exception:
        pass
    print("Doctor:", "all checks passed" if ok else "some checks FAILED (see above)")
    return 0 if ok else 1


def cmd_test_email(args) -> int:
    from beaverstash.mailer import send_test_email

    settings = load_settings()
    send_test_email(settings, args.address)
    print(f"✅ Test email sent to {args.address}")
    return 0


def cmd_test_drive(args) -> int:
    from beaverstash.drive import get_drive_service

    settings = load_settings()
    service = get_drive_service(settings, interactive=args.interactive)
    about = service.about().get(fields="user").execute()
    email = (about.get("user") or {}).get("emailAddress", "?")
    print(f"✅ Google Drive connected as {email}")
    return 0


_SUBPARSERS: dict[str, argparse.ArgumentParser] = {}
COMMAND_NAMES = [
    "init-db", "migrate", "add-project", "list-projects", "edit-project",
    "delete-project", "list-backups", "list-emails", "show-email", "run",
    "retry-delivery", "doctor", "test-email", "test-drive", "help",
]


def cmd_help(args) -> int:
    parser = build_parser()
    topic = getattr(args, "topic", None)
    if topic and topic in _SUBPARSERS:
        print(_SUBPARSERS[topic].format_help(), end="")
    else:
        print(parser.format_help(), end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    _SUBPARSERS.clear()
    fmt = argparse.RawDescriptionHelpFormatter
    p = argparse.ArgumentParser(
        prog="backup.py",
        description=(
            "Beaverstash — backup tool for web projects on this server.\n"
            "For each project it dumps the MySQL database (read-only), zips the\n"
            "chosen folders (e.g. media/), keeps the last 3 copies locally, and\n"
            "delivers the zip by email (Gmail, split into threaded parts) and/or\n"
            "Google Drive. Projects and runs are tracked in a MySQL metadata DB.\n"
            "\n"
            "TIP: every command has its own help page with all options and\n"
            "examples — run: python backup.py help <command>\n"
            "(for example: python backup.py help migrate)"
        ),
        epilog=(
            "GETTING STARTED (once per server)\n"
            "  1. python backup.py init-db          create metadata DB + schema\n"
            "  2. python backup.py doctor           check mysqldump/DB/Gmail/Drive/disk\n"
            "  3. python backup.py add-project      interactive setup wizard\n"
            "\n"
            "DAILY USE\n"
            "  python backup.py run --all                 back up every enabled project (cron)\n"
            "  python backup.py run my-project --dry-run  preview sizes only, nothing is sent\n"
            "  python backup.py retry-delivery my-project re-send only parts that failed to send\n"
            "\n"
            "INTERACTIVE MODE\n"
            "  python backup.py                     arrow-key menu of commands (terminal only)\n"
            "\n"
            "HELP & OPTIONS\n"
            "  python backup.py help                 list every command (this screen)\n"
            "  python backup.py help <command>       full options + examples for one command\n"
            "  python backup.py <command> --help     exactly the same as help <command>\n"
            "\n"
            "  Every command has its own help page. For example:\n"
            "    python backup.py help migrate         shows --status, --check, --backup\n"
            "    python backup.py help run             shows --all, --dry-run, ...\n"
            "    python backup.py help list-emails     shows --limit and the project filter\n"
            "    python backup.py help retry-delivery  shows --run-id\n"
            "\n"
            "CRON (nightly 02:00, all projects)\n"
            "  0 2 * * * cd /path/to/beaverstash && .venv/bin/python backup.py run --all >> logs/cron.log 2>&1"
        ),
        formatter_class=fmt,
    )
    p.add_argument("--version", action="version", version=f"beaverstash {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    def _sub(name, help_text, description=None, epilog=None):
        sp = sub.add_parser(name, help=help_text, description=description or help_text,
                            epilog=epilog, formatter_class=fmt)
        _SUBPARSERS[name] = sp
        return sp

    _sub("init-db",
         "create the metadata database + schema (first-time setup)",
         description=("Create Beaverstash's own tracking database (DB_NAME in .env,\n"
                      "default 'beaverstash') and apply every schema migration\n"
                      "(projects / project_folders / backup_runs / email_log /\n"
                      "schema_migrations). Safe to re-run."),
         epilog="example:\n  python backup.py init-db")

    mg = _sub("migrate",
              "apply pending metadata DB schema migrations",
              description=("Apply versioned schema migrations to an existing metadata\n"
                           "database (no CREATE DATABASE privilege needed). Safe to\n"
                           "re-run; a MySQL advisory lock prevents concurrent\n"
                           "migrations. Use --status before deploying."),
              epilog=("examples:\n"
                      "  python backup.py migrate --status\n"
                      "  python backup.py migrate\n"
                      "  python backup.py migrate --backup   # snapshot metadata DB first\n"
                      "  python backup.py migrate --check    # exit 1 if pending (deploy scripts)"))
    mg_mode = mg.add_mutually_exclusive_group()
    mg_mode.add_argument("--status", action="store_true",
                         help="show applied/pending migrations without changing anything")
    mg_mode.add_argument("--check", action="store_true",
                         help="like --status, but exit 1 if migrations are pending")
    mg.add_argument("--backup", action="store_true",
                    help="dump the metadata DB to backups/_metadata/ before applying")

    _sub("add-project",
         "interactive setup wizard for a new project",
         description=("Walk through: project name → full path → folder picker\n"
                      "(arrow keys on a terminal: ↑↓ navigate, Enter select,\n"
                      "→ open, ← back) → database picker (databases already used\n"
                      "by another project are marked) → delivery method\n"
                      "(local / email / Drive / both) → retention settings."),
         epilog="example:\n  python backup.py add-project")

    _sub("list-projects",
         "list configured projects and their settings",
         epilog="example:\n  python backup.py list-projects")

    ep = _sub("edit-project",
              "edit a project's settings interactively",
              description=("Change path, folders, database, delivery method,\n"
                           "recipients, retention, zip password, or enabled state.\n"
                           "Pressing Enter keeps the current value."),
              epilog="example:\n  python backup.py edit-project my-project")
    ep.add_argument("name", help="project name (see list-projects)")

    dp = _sub("delete-project",
              "delete a project (zip files on disk are kept)",
              description=("Remove the project from the metadata database.\n"
                           "Backup zips under backups/<project>/ are NOT deleted."),
              epilog="example:\n  python backup.py delete-project my-project")
    dp.add_argument("name", help="project name (see list-projects)")

    lb = _sub("list-backups",
              "show recent backup runs from the metadata DB",
              description=("Show recent runs with status, zip size, and whether\n"
                           "email/Drive delivery completed. Incomplete deliveries\n"
                           "are flagged with the retry-delivery hint."),
              epilog="examples:\n  python backup.py list-backups\n  python backup.py list-backups my-project")
    lb.add_argument("project", nargs="?", default=None,
                    help="only show runs for this project (default: all projects)")

    le = _sub("list-emails",
              "show emails recorded in the metadata DB (with status and errors)",
              description=("Every email Beaverstash tries to send is recorded in the\n"
                           "email_log table with its content, status (pending /\n"
                           "success / failed) and the SMTP error when it failed.\n"
                           "This lists the recent ones."),
              epilog=("examples:\n"
                      "  python backup.py list-emails\n"
                      "  python backup.py list-emails my-project --limit 50"))
    le.add_argument("project", nargs="?", default=None,
                    help="only show emails for this project (default: all projects)")
    le.add_argument("--limit", type=int, default=20,
                    help="how many recent emails to show (default: 20)")

    se = _sub("show-email",
              "show one recorded email including its stored content",
              description=("Print the subject, recipients, status, any error, and\n"
                           "the plain-text body of one email from email_log. The\n"
                           "HTML version is stored in the same row's html_body\n"
                           "column."),
              epilog="example:\n  python backup.py show-email 12")
    se.add_argument("id", type=int, help="email_log id (see list-emails)")

    run = _sub("run",
               "back up one project or all enabled projects (cron-friendly)",
               description=("For each project: dump its database read-only with\n"
                            "mysqldump, zip the selected folders + dump + manifest\n"
                            "into backups/<project>/<project>_<timestamp>.zip,\n"
                            "rotate local copies (keep last N, default 3), then\n"
                            "deliver by email (oversized zips are split into\n"
                            "threaded part emails) and/or Google Drive. The run is\n"
                            "recorded in backup_runs with its delivery state, so a\n"
                            "failed part can be retried later with retry-delivery."),
               epilog=("examples:\n"
                       "  python backup.py run --all                  # cron mode: every enabled project\n"
                       "  python backup.py run my-project             # just this project\n"
                       "  python backup.py run my-project --dry-run   # sizes only; no dump, zip or delivery"))
    group = run.add_mutually_exclusive_group(required=True)
    group.add_argument("project", nargs="?", help="project name to back up (see list-projects)")
    group.add_argument("--all", action="store_true", help="back up all enabled projects")
    run.add_argument("--dry-run", action="store_true",
                     help="estimate folder sizes only; creates no zip and sends nothing")
    run.add_argument("--interactive-drive-auth", action="store_true",
                     help="allow the interactive Google OAuth browser flow during this run (never in cron)")

    rd = _sub("retry-delivery",
              "re-send only failed email parts / finish a Drive upload",
              description=("Resume delivery for a past run WITHOUT re-backing up:\n"
                           "the zip already on disk is reused, only email parts\n"
                           "that never arrived are re-sent (into the original\n"
                           "Gmail thread), and the Drive upload is skipped if\n"
                           "the file is already complete there. The zip must\n"
                           "still exist locally (before rotation removes it)."),
              epilog=("examples:\n"
                      "  python backup.py retry-delivery my-project\n"
                      "  python backup.py retry-delivery my-project --run-id 42"))
    rd.add_argument("project", help="project name whose latest incomplete delivery should be retried")
    rd.add_argument("--run-id", type=int, default=None,
                    help="retry this specific backup_runs id instead of the latest incomplete run")
    rd.add_argument("--interactive-drive-auth", action="store_true",
                    help="allow the interactive Google OAuth browser flow during this retry (never in cron)")

    _sub("doctor",
         "check mysqldump, DB connection, Gmail, Drive and disk space",
         description=("Verify this server is ready: mysqldump on PATH, metadata DB\n"
                      "reachable, dump user can list databases, backups disk\n"
                      "space, Gmail/Drive configuration, and that every\n"
                      "project's path exists. Missing Gmail/Drive config is a\n"
                      "warning (local-only projects are valid); DB/disk/path\n"
                      "problems fail the check (exit code 1)."),
         epilog="example:\n  python backup.py doctor")

    te = _sub("test-email",
              "send a test email (also previews the HTML report style)",
              epilog="example:\n  python backup.py test-email you@example.com")
    te.add_argument("address", help="email address to send the test message to")

    td = _sub("test-drive",
              "check Google Drive authorization (or do the first-time OAuth)",
              description=("Without flags: verify the cached Drive token works.\n"
                           "With --interactive (first time on a server): opens a\n"
                           "browser to authorize Beaverstash on your Google\n"
                           "account and caches token.json for future cron runs."),
              epilog=("examples:\n"
                      "  python backup.py test-drive\n"
                      "  python backup.py test-drive --interactive   # first time only"))
    td.add_argument("--interactive", action="store_true",
                    help="run the browser OAuth flow if not yet authorized")

    hp = _sub("help",
              "show this help; use `help <command>` for options + examples",
              description=("Show the main command list, or the full help page for\n"
                           "one command (all options and examples)."),
              epilog=("examples:\n"
                      "  python backup.py help\n"
                      "  python backup.py help migrate\n"
                      "  python backup.py help run\n"
                      "  python backup.py help list-emails"))
    hp.add_argument("topic", nargs="?", choices=COMMAND_NAMES,
                    help="command to explain (omitted: main help screen)")

    command_fns = {
        "init-db": cmd_init_db,
        "migrate": cmd_migrate,
        "add-project": cmd_add_project,
        "list-projects": cmd_list_projects,
        "edit-project": cmd_edit_project,
        "delete-project": cmd_delete_project,
        "list-backups": cmd_list_backups,
        "list-emails": cmd_list_emails,
        "show-email": cmd_show_email,
        "run": cmd_run,
        "retry-delivery": cmd_retry_delivery,
        "doctor": cmd_doctor,
        "test-email": cmd_test_email,
        "test-drive": cmd_test_drive,
        "help": cmd_help,
    }
    for name, sp in sub.choices.items():
        if name in command_fns:
            sp.set_defaults(fn=command_fns[name])
    return p


def _pause_before_menu() -> None:
    """Let the user read a command's output before the menu clears the screen."""
    try:
        input("\nPress Enter to return to the menu…")
    except (EOFError, KeyboardInterrupt):
        print()


def cmd_interactive_menu() -> int:
    """Bare `python backup.py` on a terminal: arrow-key menu of the common
    commands. Sub-flows that cancel (q / Ctrl-C) return to this menu, and
    their output stays visible until the user presses Enter."""
    from types import SimpleNamespace

    while True:
        try:
            action = choose("Beaverstash — what would you like to do?", [
                ("add", "Add a new project (wizard)"),
                ("list", "List projects"),
                ("run-all", "Back up all projects now"),
                ("dry-run", "Preview backup sizes (dry run — sends nothing)"),
                ("history", "Show recent backups"),
                ("emails", "Show recent emails sent"),
                ("retry", "Retry a failed delivery…"),
                ("migrate", "Apply pending DB migrations"),
                ("edit", "Edit a project…"),
                ("delete", "Delete a project…"),
                ("doctor", "Run doctor health check"),
                ("help-command", "Detailed help for one command…"),
                ("help", "Show full help"),
                ("exit", "Exit"),
            ])
        except SystemExit:
            print("👋 Bye!")
            return 0
        if action == "exit":
            print("👋 Bye!")
            return 0
        try:
            if action == "add":
                cmd_add_project(SimpleNamespace())
            elif action == "list":
                cmd_list_projects(SimpleNamespace())
            elif action == "run-all":
                cmd_run(SimpleNamespace(all=True, project=None, dry_run=False,
                                        interactive_drive_auth=False))
            elif action == "dry-run":
                cmd_run(SimpleNamespace(all=True, project=None, dry_run=True,
                                        interactive_drive_auth=False))
            elif action == "history":
                cmd_list_backups(SimpleNamespace(project=None))
            elif action == "emails":
                cmd_list_emails(SimpleNamespace(project=None, limit=20))
            elif action == "retry":
                name = input("Project name to retry delivery for: ").strip()
                if name:
                    cmd_retry_delivery(SimpleNamespace(project=name, run_id=None,
                                                      interactive_drive_auth=False))
            elif action == "migrate":
                cmd_migrate(SimpleNamespace(status=False, check=False, backup=False))
            elif action == "edit":
                name = input("Project name to edit: ").strip()
                if name:
                    cmd_edit_project(SimpleNamespace(name=name))
            elif action == "delete":
                name = input("Project name to delete: ").strip()
                if name:
                    cmd_delete_project(SimpleNamespace(name=name))
            elif action == "doctor":
                cmd_doctor(SimpleNamespace())
            elif action == "help-command":
                name = input("Command name (e.g. run, migrate, list-emails): ").strip()
                if name:
                    if name in COMMAND_NAMES:
                        cmd_help(SimpleNamespace(topic=name))
                    else:
                        print(f"Unknown command '{name}'. Run `help` to see the list.")
            elif action == "help":
                cmd_help(SimpleNamespace(topic=None))
        except (SystemExit, EOFError, KeyboardInterrupt):
            print("\nCancelled — back to menu.")
        except Exception as exc:
            print(f"✗ Error: {exc}")
        _pause_before_menu()


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        if is_interactive_tty():
            return cmd_interactive_menu()
        parser.print_help()
        return 2
    try:
        return args.fn(args)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"✗ Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
