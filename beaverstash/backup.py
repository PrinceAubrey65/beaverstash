"""Backup engine: mysqldump (read-only) + folder zip + rotation + delivery.

Hard rule: project databases are never written to. The dump user needs only
SELECT/SHOW VIEW/TRIGGER/LOCK TABLES on project DBs.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import db as meta_db
from .config import Settings
from .mailer import GMAIL_SAFE_ATTACHMENT_BYTES, build_backup_body, parse_recipients, send_email
from .utils import dir_size, human_size, rotate_backups, slugify, split_file

DUMP_ARCNAME = "database.sql"


# ---------------------------------------------------------------- dump

def mysqldump_path() -> str:
    found = shutil.which("mysqldump")
    if not found:
        raise RuntimeError("mysqldump not found on PATH — install the MySQL/MariaDB client tools.")
    return found


def dump_database(settings: Settings, database_name: str, outfile: Path) -> int:
    """Stream a read-only dump to *outfile*; returns bytes written."""
    outfile.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if settings.dump_password:
        env["MYSQL_PWD"] = settings.dump_password  # keeps password out of argv/ps
    cmd = [
        mysqldump_path(),
        "--single-transaction",
        "--routines",
        "--triggers",
        "--skip-lock-tables",
        "--no-tablespaces",
        f"--host={settings.dump_host}",
        f"--port={settings.dump_port}",
        f"--user={settings.dump_user}",
        "--",
        database_name,
    ]
    with outfile.open("wb") as fh:
        proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, env=env)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"mysqldump failed for database {database_name!r}: {err}")
    size = outfile.stat().st_size
    if size == 0:
        raise RuntimeError(f"mysqldump produced an empty file for database {database_name!r}")
    return size


# ---------------------------------------------------------------- zip

def _should_skip(path: Path, skip_abs: set[Path]) -> bool:
    try:
        return path.resolve() in skip_abs
    except OSError:
        return False


def create_zip(
    project: dict,
    dump_file: Path | None,
    zip_path: Path,
    backups_root: Path,
    started_at: datetime,
    host: str,
    zip_password: str | None = None,
) -> dict:
    """Create the single project zip: folders (relative paths preserved) +
    database.sql + manifest.json. Returns manifest dict."""
    project_path = Path(project["path"]).resolve()
    folders: list[str] = project.get("folders") or []
    backups_root_abs = Path(backups_root).resolve()
    warnings: list[str] = []
    included: list[dict] = []

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = zip_path.with_suffix(".zip.tmp")

    if zip_password:
        import pyzipper  # optional AES encryption, only needed when set

        zf = pyzipper.AESZipFile(str(tmp_zip), "w", encryption=pyzipper.WZ_AES)
        zf.setpassword(zip_password.encode())
    else:
        zf = zipfile.ZipFile(str(tmp_zip), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6)

    with zf as archive:
        for rel in folders:
            src = project_path / rel
            if not src.exists():
                warnings.append(f"Skipped missing folder: {rel}")
                continue
            arc_prefix = Path(rel)
            if src.is_file():
                archive.write(src, arcname=str(arc_prefix))
                included.append({"path": rel, "type": "file", "size_bytes": src.stat().st_size})
            else:
                count = 0
                folder_bytes = 0
                for root, dirs, files in os.walk(src, followlinks=False):
                    root_p = Path(root)
                    kept = []
                    for d in dirs:
                        dp = root_p / d
                        if dp.is_symlink():
                            warnings.append(f"Skipped symlinked directory: {dp.relative_to(project_path)}")
                            continue
                        if _should_skip(dp, {backups_root_abs}):
                            warnings.append(f"Skipped backups folder inside project: {dp.relative_to(project_path)}")
                            continue
                        kept.append(d)
                    dirs[:] = kept
                    for f in files:
                        fp = root_p / f
                        if _should_skip(fp, {backups_root_abs}):
                            continue
                        arc = str(arc_prefix / fp.relative_to(src))
                        try:
                            archive.write(fp, arcname=arc)
                            count += 1
                            folder_bytes += fp.stat().st_size
                        except OSError as exc:
                            warnings.append(f"Skipped unreadable file {fp.relative_to(project_path)}: {exc}")
                included.append({"path": rel, "type": "dir", "file_count": count, "size_bytes": folder_bytes})
        if dump_file and Path(dump_file).exists():
            archive.write(dump_file, arcname=DUMP_ARCNAME)
        manifest = {
            "tool": "beaverstash",
            "project": project.get("name"),
            "slug": project.get("slug") or slugify(str(project.get("name", "project"))),
            "project_path": str(project_path),
            "database": project.get("database_name"),
            "host": host,
            "created_at": started_at.isoformat(timespec="seconds"),
            "folders": included,
            "database_dump": DUMP_ARCNAME if dump_file else None,
            "warnings": warnings,
            "zip_encrypted": bool(zip_password),
        }
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
    tmp_zip.replace(zip_path)
    manifest["zip_size_bytes"] = zip_path.stat().st_size
    return manifest


def estimate_project(project: dict, backups_root: Path) -> dict:
    project_path = Path(project["path"]).resolve()
    warnings: list[str] = []
    total = 0
    per_folder = {}
    skip = {Path(backups_root).resolve()}
    for rel in project.get("folders") or []:
        src = project_path / rel
        if not src.exists():
            warnings.append(f"Missing folder: {rel}")
            per_folder[rel] = 0
            continue
        size, w = dir_size(src, skip_dirs=skip)
        warnings.extend(w)
        per_folder[rel] = size
        total += size
    return {"total_bytes": total, "per_folder": per_folder, "warnings": warnings}


# ---------------------------------------------------------------- orchestration

def run_project_backup(
    settings: Settings,
    project: dict,
    triggered_by: str = "cli",
    dry_run: bool = False,
    interactive_drive: bool = False,
    mailer_fn: Callable | None = None,
    drive_fn: Callable | None = None,
) -> dict:
    """Full backup for one project. Returns a result dict (also recorded in DB
    unless dry_run). Delivery failures downgrade status to 'partial'."""
    started = datetime.now()
    slug = project.get("slug") or slugify(project["name"])
    project_dir = Path(settings.backups_root) / slug
    result: dict[str, Any] = {
        "project_name": project["name"],
        "project_path": project["path"],
        "folders": list(project.get("folders") or []),
        "database_name": project.get("database_name"),
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": None,
        "status": "running",
        "zip_path": None,
        "zip_size_bytes": None,
        "db_dump_size_bytes": None,
        "manifest": None,
        "email_sent": False,
        "drive_file_id": None,
        "drive_file_url": None,
        "warnings": [],
        "delivery_notes": [],
        "split_parts": [],
        "rotated_out": [],
        "keep_last_n": project.get("keep_last_n", settings.default_keep_last_n),
        "error_message": None,
    }

    if dry_run:
        est = estimate_project(project, settings.backups_root)
        result["estimate"] = est
        result["warnings"] = est["warnings"]
        result["status"] = "dry-run"
        result["finished_at"] = datetime.now().isoformat(timespec="seconds")
        return result

    mailer_fn = mailer_fn or send_email
    run_id = None
    errors: list[str] = []
    zip_path: Path | None = None
    try:
        try:
            run_id = meta_db.start_run(settings, project, triggered_by)
        except Exception as exc:  # DB down should not silently skip the backup itself
            result["warnings"].append(f"Could not record run start in metadata DB: {exc}")

        project_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(project_dir).free
        est = estimate_project(project, settings.backups_root)
        result["warnings"].extend(est["warnings"])
        if free < est["total_bytes"]:
            result["warnings"].append(
                f"Low disk space: free {human_size(free)} vs estimated {human_size(est['total_bytes'])} of folder data"
            )

        timestamp = started.strftime("%Y-%m-%d_%H%M%S")
        zip_path = project_dir / f"{slug}_{timestamp}.zip"

        with tempfile.TemporaryDirectory(prefix="beaverstash-", dir=str(project_dir)) as td:
            dump_file = None
            if project.get("database_name"):
                dump_file = Path(td) / "database.sql"
                result["db_dump_size_bytes"] = dump_database(settings, project["database_name"], dump_file)
            manifest = create_zip(
                project, dump_file, zip_path, settings.backups_root,
                started, settings.server_name, zip_password=project.get("zip_password"),
            )
        result["manifest"] = manifest
        result["warnings"].extend(manifest.get("warnings", []))
        result["zip_path"] = str(zip_path)
        result["zip_size_bytes"] = zip_path.stat().st_size

        rotated = rotate_backups(project_dir, keep=int(project.get("keep_last_n") or settings.default_keep_last_n))
        result["rotated_out"] = [str(p) for p in rotated]
        result["status"] = "success"
    except Exception as exc:
        errors.append(str(exc))
        result["status"] = "failed"
        result["error_message"] = str(exc)

    # ---- delivery (only if zip was created) ----
    if zip_path and zip_path.exists() and result["status"] == "success":
        mode = project.get("delivery_mode") or "local"
        recipients = parse_recipients(project.get("email_to"))
        # Drive first so the email can include the link
        if mode in {"drive", "both"}:
            try:
                uploader = drive_fn
                if uploader is None:
                    from .drive import upload_backup

                    uploader = lambda p: upload_backup(  # noqa: E731
                        settings, p, project.get("drive_folder_name") or slug,
                        folder_id=project.get("drive_folder_id"), interactive=interactive_drive,
                    )
                up = uploader(zip_path)
                result["drive_file_id"] = up.get("id")
                result["drive_file_url"] = up.get("webViewLink") or ""
                if up.get("folder_id") and up["folder_id"] != project.get("drive_folder_id"):
                    try:
                        meta_db.update_project(settings, project["id"], {"drive_folder_id": up["folder_id"]})
                    except Exception:
                        pass
                result["delivery_notes"].append("Uploaded to Google Drive.")
            except Exception as exc:
                result["status"] = "partial"
                errors.append(f"Drive upload failed: {exc}")
        if mode in {"email", "both"}:
            try:
                attachments: list[Path] = [zip_path]
                split_mb = int(project.get("split_size_mb") or settings.default_split_size_mb or 20)
                threshold = min(split_mb * 1024 * 1024, GMAIL_SAFE_ATTACHMENT_BYTES)
                if zip_path.stat().st_size > threshold:
                    # One email PER PART — attaching every part to a single
                    # message would exceed Gmail's 25 MB limit (552 error).
                    with tempfile.TemporaryDirectory(prefix="beaverstash-mail-", dir=str(project_dir)) as td:
                        parts = split_file(zip_path, threshold, Path(td))
                        result["split_parts"] = [str(p) for p in parts]
                        sent_parts = 0
                        for idx, part in enumerate(parts, 1):
                            result["finished_at"] = datetime.now().isoformat(timespec="seconds")
                            subject = (f"[{result['status']}] Beaverstash backup: {project['name']} "
                                       f"({human_size(zip_path.stat().st_size)}, part {idx}/{len(parts)})")
                            body = build_backup_body({**result, "status": result["status"]}, settings)
                            body += (f"\nThis email contains part {idx} of {len(parts)}: {part.name}\n"
                                     f"Please download all {len(parts)} part emails to reassemble the backup.\n")
                            # part file must survive until its send completes
                            try:
                                mailer_fn(settings, recipients, subject, body, attachment_paths=[part])
                                sent_parts += 1
                            except Exception as exc:
                                result["status"] = "partial"
                                errors.append(f"Email part {idx}/{len(parts)} ({part.name}) failed: {exc}")
                        if sent_parts:
                            result["delivery_notes"].append(
                                f"Email sent: {sent_parts}/{len(parts)} backup parts "
                                "(one separate email per part).")
                        result["email_sent"] = sent_parts == len(parts)
                        attachments = []
                    # parts are temp copies; the real zip stays under backups/<project>/
                    result["split_parts"] = [Path(p).name for p in result["split_parts"]]
                if attachments:
                    result["finished_at"] = datetime.now().isoformat(timespec="seconds")
                    subject = (f"[{result['status']}] Beaverstash backup: {project['name']} "
                               f"({human_size(zip_path.stat().st_size)})")
                    mailer_fn(
                        settings, recipients, subject,
                        build_backup_body({**result, "status": result["status"]}, settings),
                        attachment_paths=attachments,
                    )
                    result["delivery_notes"].append("Email sent with zip attached.")
                    result["email_sent"] = True
            except Exception as exc:
                result["status"] = "partial"
                errors.append(f"Email delivery failed: {exc}")

    if errors and result["status"] == "success":
        result["status"] = "partial"
    if errors and result["status"] != "failed":
        result["error_message"] = "; ".join(errors)
    result["finished_at"] = result["finished_at"] or datetime.now().isoformat(timespec="seconds")

    # failure notification (best effort, only when email is a configured channel)
    if result["status"] == "failed" and (project.get("delivery_mode") in {"email", "both"}):
        recipients = parse_recipients(project.get("email_to"))
        if recipients:
            try:
                mailer_fn(
                    settings, recipients,
                    f"[failed] Beaverstash backup: {project['name']}",
                    build_backup_body(result, settings),
                )
                result["email_sent"] = True
            except Exception as exc:
                result["warnings"].append(f"Failure notification email also failed: {exc}")

    if run_id is not None:
        try:
            meta_db.finish_run(
                settings, run_id,
                status=result["status"] if result["status"] in {"success", "failed", "partial"} else "partial",
                zip_path=result["zip_path"],
                zip_size_bytes=result["zip_size_bytes"],
                db_dump_size_bytes=result["db_dump_size_bytes"],
                manifest=result["manifest"],
                email_sent=1 if result["email_sent"] else 0,
                drive_file_id=result["drive_file_id"],
                drive_file_url=result["drive_file_url"],
                error_message=result["error_message"] or ("; ".join(errors) if errors else None),
            )
        except Exception as exc:
            result["warnings"].append(f"Could not record run finish in metadata DB: {exc}")
    return result
