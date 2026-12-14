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
from .mailer import (
    GMAIL_SAFE_ATTACHMENT_BYTES,
    build_backup_body,
    build_backup_html,
    build_drive_notification,
    make_message_id,
    parse_recipients,
    send_email,
)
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


# ---------------------------------------------------------------- delivery

def _email_state(result: dict) -> dict:
    state = result.setdefault("delivery_state", {})
    return state.setdefault("email", {"sent": [], "failed": [], "attempts": 0})


def _drive_state(result: dict) -> dict:
    state = result.setdefault("delivery_state", {})
    return state.setdefault("drive", {"complete": False, "attempted": False, "attempts": 0})


def _sync_part_counts(result: dict, total: int) -> None:
    estate = _email_state(result)
    sent = sorted(estate.get("sent") or [])
    result["email_parts_total"] = total
    result["email_parts_sent"] = sent
    result["email_parts_failed"] = [i for i in range(1, total + 1) if i not in sent]
    result["split_parts"] = estate.get("part_names") or result.get("split_parts") or []


def _send_email_logged(settings, result, kind, mailer_fn, to_addrs, subject, body,
                       html_body=None, **kwargs) -> None:
    """Send one email and record it in email_log with its outcome.

    Logging is best effort: a metadata-DB problem must never stop the email
    itself from being sent (it becomes a warning on the run instead).
    """
    log_id = None
    try:
        log_id = meta_db.log_email(
            settings,
            kind=kind,
            recipients=", ".join(to_addrs or []),
            subject=subject,
            body=body,
            html_body=html_body,
            project_id=result.get("project_id"),
            project_name=result.get("project_name"),
            run_id=result.get("run_id"),
            message_id=kwargs.get("message_id"),
        )
    except Exception as exc:
        result.setdefault("warnings", []).append(
            f"Could not record email in metadata DB: {exc}")
    try:
        mailer_fn(settings, to_addrs, subject, body, html_body=html_body, **kwargs)
    except Exception as exc:
        if log_id is not None:
            try:
                meta_db.finish_email_log(settings, log_id, "failed", str(exc))
            except Exception:
                pass
        raise
    if log_id is not None:
        try:
            meta_db.finish_email_log(settings, log_id, "success")
        except Exception as exc:
            result.setdefault("warnings", []).append(
                f"Could not update email log in metadata DB: {exc}")


def _notification_recipients(settings, project) -> list[str]:
    """Who gets Drive-only notifications: project recipients, then
    NOTIFICATION_EMAIL, then the Gmail account itself."""
    recipients = parse_recipients(project.get("email_to"))
    if not recipients:
        recipients = parse_recipients(settings.notification_email)
    if not recipients and settings.gmail_address:
        recipients = [settings.gmail_address]
    return recipients


def _notify_drive(settings, project, result, uploaded: bool, mailer_fn, errors=None) -> None:
    """Email a Drive upload outcome for Drive-only projects (best effort)."""
    recipients = _notification_recipients(settings, project)
    if not recipients:
        result["delivery_notes"].append(
            "Google Drive notification skipped: no notification email configured.")
        return
    view = {**result, "drive_folder_name": project.get("drive_folder_name")}
    if not uploaded:
        # errors are only folded into result['error_message'] after delivery
        view["error_message"] = view.get("error_message") or "; ".join(errors or [])
    view["finished_at"] = view.get("finished_at") or datetime.now().isoformat(timespec="seconds")
    subject, body, html_body = build_drive_notification(view, settings, uploaded)
    try:
        _send_email_logged(
            settings, result, "drive_notification", mailer_fn, recipients,
            subject, body, html_body=html_body,
            message_id=make_message_id(settings, project["name"]),
        )
        result["delivery_notes"].append(
            "Google Drive notification email sent to " + ", ".join(recipients) + ".")
    except Exception as exc:
        result["warnings"].append(f"Google Drive notification email failed: {exc}")


def _deliver_drive(settings, project, zip_path, result, errors, drive_fn, interactive_drive) -> str:
    """Upload the zip to Drive; returns 'uploaded', 'skipped' (already there)
    or 'failed'."""
    dstate = _drive_state(result)
    if dstate.get("complete") and result.get("drive_file_id"):
        result["delivery_notes"].append("Google Drive: already uploaded (skipped on retry).")
        return "skipped"
    attempts_allowed = max(1, int(getattr(settings, "drive_retries", 2) or 1))
    slug = project.get("slug") or slugify(project["name"])
    last_exc = None
    for _attempt in range(attempts_allowed):
        dstate["attempted"] = True
        dstate["attempts"] = int(dstate.get("attempts") or 0) + 1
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
            result["drive_file_url"] = up.get("webViewLink") or result.get("drive_file_url") or ""
            dstate.update({"complete": True, "file_id": result["drive_file_id"],
                           "url": result["drive_file_url"]})
            if up.get("folder_id") and up["folder_id"] != project.get("drive_folder_id"):
                try:
                    meta_db.update_project(settings, project["id"], {"drive_folder_id": up["folder_id"]})
                    project["drive_folder_id"] = up["folder_id"]
                except Exception:
                    pass
            if up.get("skipped_existing"):
                result["delivery_notes"].append("Google Drive: file already present with same size (reused, not re-uploaded).")
            elif up.get("replaced_existing"):
                result["delivery_notes"].append("Google Drive: replaced incomplete earlier upload.")
            else:
                result["delivery_notes"].append("Uploaded to Google Drive.")
            return "uploaded"
        except Exception as exc:
            last_exc = exc
    dstate["complete"] = False
    result["status"] = "partial"
    errors.append(f"Drive upload failed: {last_exc}")
    return "failed"


def _deliver_email(settings, project, zip_path, result, errors, mailer_fn) -> None:
    """Send the backup by email: one message per split part, all threaded
    into a single conversation; retry rounds re-send ONLY failed parts.
    Honors previously sent parts in result['delivery_state'] (retry-delivery).
    """
    recipients = parse_recipients(project.get("email_to"))
    estate = _email_state(result)
    sent: set[int] = set(estate.get("sent") or [])
    if not recipients:
        errors.append("Email delivery failed: no recipients configured for this project.")
        result["status"] = "partial"
        return

    zip_size = zip_path.stat().st_size
    # reuse the original chunk size on retries so part boundaries match what
    # the recipient already received
    threshold = estate.get("chunk_bytes")
    if not threshold:
        split_mb = int(project.get("split_size_mb") or settings.default_split_size_mb or 20)
        threshold = min(split_mb * 1024 * 1024, GMAIL_SAFE_ATTACHMENT_BYTES)
        estate["chunk_bytes"] = threshold
    threshold = int(threshold)
    retry_rounds = max(0, int(getattr(settings, "delivery_retries", 1) or 0))

    base_subject = (f"[{result['status']}] Beaverstash backup: {project['name']} "
                    f"({human_size(zip_size)})")

    if zip_size <= threshold:
        estate["mode"] = "single"
        _sync_part_counts(result, 1)
        if 1 in sent:
            result["delivery_notes"].append("Email: already sent (skipped on retry).")
            result["email_sent"] = True
            return
        subject = base_subject
        result["finished_at"] = datetime.now().isoformat(timespec="seconds")
        msg_id = make_message_id(settings, project["name"])
        estate.setdefault("part_message_ids", {})["1"] = msg_id
        body_result = {**result, "status": result["status"]}
        try:
            estate["attempts"] = int(estate.get("attempts") or 0) + 1
            _send_email_logged(
                settings, result, "backup_report", mailer_fn, recipients, subject,
                build_backup_body(body_result, settings),
                attachment_paths=[zip_path],
                html_body=build_backup_html(body_result, settings),
                message_id=msg_id,
            )
            sent.add(1)
            estate["sent"] = sorted(sent)
            estate["failed"] = []
            result["delivery_notes"].append("Email sent with zip attached.")
            result["email_sent"] = True
        except Exception as exc:
            estate["failed"] = [1]
            result["status"] = "partial"
            errors.append(f"Email delivery failed: {exc}")
        _sync_part_counts(result, 1)
        return

    # --- split mode: one threaded email per part ---
    estate["mode"] = "split"
    thread_id = estate.get("thread_id") or make_message_id(settings, project["name"])
    estate["thread_id"] = thread_id
    part_ids: dict[str, str] = {str(k): v for k, v in (estate.get("part_message_ids") or {}).items()}
    with tempfile.TemporaryDirectory(prefix="beaverstash-mail-", dir=str(zip_path.parent)) as td:
        parts = split_file(zip_path, threshold, Path(td))
        total = len(parts)
        estate["part_names"] = [p.name for p in parts]
        _sync_part_counts(result, total)
        base_subject += f", {total} parts"
        for round_no in range(retry_rounds + 1):
            pending = [i for i in range(1, total + 1) if i not in sent]
            if not pending:
                break
            if round_no > 0:
                result["delivery_notes"].append(
                    f"Email retry round {round_no}: re-sending only failed part(s) "
                    f"{', '.join(str(i) for i in pending)}.")
            for idx in pending:
                part = parts[idx - 1]
                is_first = idx == 1
                msg_id = thread_id if (is_first and str(idx) not in part_ids) else make_message_id(settings, project["name"])
                # References: thread root + ids of all earlier parts (best effort)
                refs = [thread_id]
                for prev in range(1, idx):
                    pid = part_ids.get(str(prev))
                    if pid and pid not in refs:
                        refs.append(pid)
                in_reply_to = None if (is_first and msg_id == thread_id) else (
                    part_ids.get(str(idx - 1)) or thread_id)
                subject = base_subject if is_first else f"Re: {base_subject}"
                result["finished_at"] = datetime.now().isoformat(timespec="seconds")
                body_result = {**result, "status": result["status"],
                               "_part_index": idx, "_part_total": total}
                body = build_backup_body(body_result, settings)
                html_body = build_backup_html(body_result, settings)
                try:
                    estate["attempts"] = int(estate.get("attempts") or 0) + 1
                    _send_email_logged(
                        settings, result, "backup_report", mailer_fn, recipients,
                        subject, body,
                        attachment_paths=[part],
                        html_body=html_body,
                        message_id=msg_id,
                        in_reply_to=in_reply_to,
                        references=refs,
                    )
                    part_ids[str(idx)] = msg_id
                    sent.add(idx)
                    estate["sent"] = sorted(sent)
                    estate["failed"] = [i for i in range(1, total + 1) if i not in sent]
                except Exception as exc:
                    part_ids.setdefault(str(idx), msg_id)
                    estate["failed"] = [i for i in range(1, total + 1) if i not in sent]
                    result["status"] = "partial"
                    errors.append(f"Email part {idx}/{total} ({part.name}) failed: {exc}")
                estate["part_message_ids"] = part_ids
                _sync_part_counts(result, total)
    estate["failed"] = [i for i in range(1, total + 1) if i not in sent]
    result["email_sent"] = not estate["failed"]
    if sent:
        result["delivery_notes"].append(
            f"Email sent: {len(sent)}/{total} backup parts "
            "(one threaded email per part).")
    _sync_part_counts(result, total)


def _deliver(settings, project, zip_path, result, errors, mailer_fn, drive_fn, interactive_drive) -> None:
    mode = project.get("delivery_mode") or "local"
    drive_outcome = None
    if mode in {"drive", "both"}:
        drive_outcome = _deliver_drive(settings, project, zip_path, result, errors, drive_fn, interactive_drive)
    if mode in {"email", "both"}:
        _deliver_email(settings, project, zip_path, result, errors, mailer_fn)
    # Drive-only projects get a delivery notification email: in 'both' mode
    # the backup report email already carries the Drive link.
    if mode == "drive" and drive_outcome in {"uploaded", "failed"}:
        _notify_drive(settings, project, result, drive_outcome == "uploaded", mailer_fn, errors)


def retry_delivery(settings, project, run, mailer_fn=None, drive_fn=None,
                   interactive_drive: bool = False) -> dict:
    """Re-attempt ONLY the missing delivery for an existing zip on disk:
    email parts not yet sent, and Drive upload only if not already complete.
    Does not re-dump or re-zip. Updates the original backup_runs row."""
    zip_path = Path(run.get("zip_path") or "")
    if not zip_path.is_file():
        raise RuntimeError(
            f"Backup zip for run #{run.get('id')} not found on disk: {zip_path} "
            "(it may have been rotated away — run a fresh backup instead).")
    mailer_fn = mailer_fn or send_email
    state = run.get("delivery_state")
    if isinstance(state, str):
        try:
            state = json.loads(state) if state.strip() else {}
        except Exception:
            state = {}
    state = state or {}
    started = run.get("started_at")
    result: dict[str, Any] = {
        "project_name": project["name"],
        "project_id": project.get("id"),
        "run_id": run.get("id"),
        "project_path": project["path"],
        "folders": list(project.get("folders") or []),
        "database_name": project.get("database_name"),
        "started_at": started.isoformat(timespec="seconds") if hasattr(started, "isoformat") else str(started or ""),
        "finished_at": None,
        "status": "success",
        "zip_path": str(zip_path),
        "zip_size_bytes": zip_path.stat().st_size,
        "db_dump_size_bytes": run.get("db_dump_size_bytes"),
        "manifest": run.get("manifest"),
        "email_sent": bool(run.get("email_sent")),
        "drive_file_id": run.get("drive_file_id") or (state.get("drive") or {}).get("file_id"),
        "drive_file_url": run.get("drive_file_url") or (state.get("drive") or {}).get("url") or "",
        "warnings": [],
        "delivery_notes": [f"Retry of run #{run.get('id')} delivery (zip reused, no re-backup)."],
        "delivery_state": state,
        "email_parts_total": 0, "email_parts_sent": [], "email_parts_failed": [],
        "split_parts": (state.get("email") or {}).get("part_names") or [],
        "rotated_out": [],
        "keep_last_n": project.get("keep_last_n", settings.default_keep_last_n),
        "error_message": None,
    }
    # seed counts from previous state so builders show overall progress
    prev_email = state.get("email") or {}
    prev_sent = sorted(prev_email.get("sent") or [])
    prev_total = len(prev_email.get("part_names") or [])
    if prev_total:
        _sync_part_counts(result, prev_total)
    errors: list[str] = []
    _deliver(settings, project, zip_path, result, errors, mailer_fn, drive_fn, interactive_drive)
    mode = project.get("delivery_mode") or "local"
    email_ok = mode not in {"email", "both"} or result["email_sent"]
    drive_ok = mode not in {"drive", "both"} or bool(_drive_state(result).get("complete"))
    result["status"] = "success" if (email_ok and drive_ok and not errors) else "partial"
    if errors:
        result["error_message"] = "; ".join(errors)
    result["finished_at"] = datetime.now().isoformat(timespec="seconds")
    if run.get("id"):
        try:
            meta_db.finish_run(
                settings, run["id"],
                status=result["status"],
                email_sent=1 if result["email_sent"] else 0,
                drive_file_id=result["drive_file_id"],
                drive_file_url=result["drive_file_url"],
                delivery_state=result["delivery_state"],
                error_message=result["error_message"],
            )
        except Exception as exc:
            result["warnings"].append(f"Could not update run #{run['id']} in metadata DB: {exc}")
    return result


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
        "project_id": project.get("id"),
        "run_id": None,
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
        "delivery_state": {},
        "email_parts_total": 0,
        "email_parts_sent": [],
        "email_parts_failed": [],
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
            result["run_id"] = run_id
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
    # Drive first so the email can include the link; email parts are threaded
    # into one conversation and failed parts are retried in-run, then remain
    # resumable later via `backup.py retry-delivery <project>` (delivery_state
    # persisted on the backup_runs row — see finish_run below).
    if zip_path and zip_path.exists() and result["status"] == "success":
        _deliver(settings, project, zip_path, result, errors,
                 mailer_fn, drive_fn, interactive_drive)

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
                _send_email_logged(
                    settings, result, "failure_notification", mailer_fn, recipients,
                    f"[failed] Beaverstash backup: {project['name']}",
                    build_backup_body(result, settings),
                    html_body=build_backup_html(result, settings),
                    message_id=make_message_id(settings, project["name"]),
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
                delivery_state=result.get("delivery_state") or {},
                error_message=result["error_message"] or ("; ".join(errors) if errors else None),
            )
        except Exception as exc:
            result["warnings"].append(f"Could not record run finish in metadata DB: {exc}")
    return result
