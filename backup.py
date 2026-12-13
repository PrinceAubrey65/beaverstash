#!/usr/bin/env python3
"""Beaverstash CLI.

    backup.py init-db                 create metadata DB + tables
    backup.py add-project             interactive setup wizard
    backup.py list-projects
    backup.py edit-project <name>
    backup.py delete-project <name>
    backup.py list-backups [project]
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
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from beaverstash import __version__, db as meta_db
from beaverstash.backup import mysqldump_path, retry_delivery, run_project_backup
from beaverstash.config import load_settings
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
    meta_db.init_db(settings)
    print(f"✅ Metadata database '{settings.db_name}' is ready.")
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="backup.py", description="Beaverstash — project backup tool")
    p.add_argument("--version", action="version", version=f"beaverstash {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create metadata DB + tables")

    sub.add_parser("add-project", help="interactive setup wizard")

    lp = sub.add_parser("list-projects", help="list configured projects")
    lp.set_defaults(fn=cmd_list_projects)

    ep = sub.add_parser("edit-project", help="edit a project interactively")
    ep.add_argument("name")

    dp = sub.add_parser("delete-project", help="delete a project (keeps zip files on disk)")
    dp.add_argument("name")

    lb = sub.add_parser("list-backups", help="show recent backup runs")
    lb.add_argument("project", nargs="?", default=None)

    run = sub.add_parser("run", help="run backups (cron-friendly)")
    group = run.add_mutually_exclusive_group(required=True)
    group.add_argument("project", nargs="?", help="project name to back up")
    group.add_argument("--all", action="store_true", help="back up all enabled projects")
    run.add_argument("--dry-run", action="store_true", help="estimate sizes only; no dump/zip/delivery")
    run.add_argument("--interactive-drive-auth", action="store_true",
                     help="allow the interactive OAuth browser flow during this run (not for cron)")

    rd = sub.add_parser("retry-delivery",
                        help="re-send only failed email parts / finish Drive upload for a past run")
    rd.add_argument("project", help="project name whose latest incomplete delivery should be retried")
    rd.add_argument("--run-id", type=int, default=None, help="retry a specific backup_runs id instead of the latest incomplete")
    rd.add_argument("--interactive-drive-auth", action="store_true",
                    help="allow the interactive OAuth browser flow during this retry (not for cron)")
    rd.set_defaults(fn=cmd_retry_delivery)

    sub.add_parser("doctor", help="check mysqldump, DB, Gmail, Drive, disk")

    te = sub.add_parser("test-email", help="send a test email")
    te.add_argument("address")

    td = sub.add_parser("test-drive", help="check Google Drive auth")
    td.add_argument("--interactive", action="store_true",
                    help="run the browser OAuth flow if not yet authorized")

    for s in sub.choices.values():
        if not hasattr(s, "fn"):
            s.set_defaults(fn={
                "init-db": cmd_init_db,
                "add-project": cmd_add_project,
                "doctor": cmd_doctor,
                "test-email": cmd_test_email,
                "test-drive": cmd_test_drive,
                "run": cmd_run,
                "list-backups": cmd_list_backups,
                "edit-project": cmd_edit_project,
                "delete-project": cmd_delete_project,
                "retry-delivery": cmd_retry_delivery,
            }[s.prog.split()[-1]] if s.prog.split()[-1] in {
                "init-db", "add-project", "doctor", "test-email", "test-drive",
                "run", "list-backups", "edit-project", "delete-project", "retry-delivery",
            } else cmd_list_projects)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"✗ Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
