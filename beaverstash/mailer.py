"""Gmail SMTP delivery (STARTTLS + app password) and report formatting."""
from __future__ import annotations

import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .config import Settings
from .utils import human_size, reassembly_instructions

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
# Gmail rejects messages over 25 MB, and mail attachments are base64-encoded
# (~33% larger on the wire), so cap each attachment well under the limit.
# Large backups are sent as one email PER PART (never all parts in one message).
GMAIL_SAFE_ATTACHMENT_BYTES = 18 * 1024 * 1024


def parse_recipients(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [a.strip() for a in raw.replace(";", ",").split(",") if "@" in a.strip()]


def build_backup_body(result: dict[str, Any], settings: Settings) -> str:
    lines = [
        f"Beaverstash backup report — {result.get('project_name', '?')}",
        f"Server: {settings.server_name}",
        f"Status: {result.get('status', '?').upper()}",
        f"Started: {result.get('started_at', '?')}",
        f"Finished: {result.get('finished_at', '?')}",
        "",
        f"Project path: {result.get('project_path', '?')}",
        f"Folders backed up: {', '.join(result.get('folders') or []) or '(none)'}",
        f"Database: {result.get('database_name') or '(none)'}"
        + (f"  (dump: {human_size(result['db_dump_size_bytes'])})"
           if result.get("db_dump_size_bytes") is not None else ""),
        f"Zip file: {Path(result['zip_path']).name if result.get('zip_path') else '(none)'}"
        + (f"  ({human_size(result['zip_size_bytes'])})" if result.get("zip_size_bytes") else ""),
    ]
    if result.get("drive_file_url"):
        lines += ["", f"Google Drive: {result['drive_file_url']}"]
    if result.get("split_parts"):
        lines += ["", reassembly_instructions(
            Path(result["zip_path"]).name if result.get("zip_path") else "backup.zip",
            [Path(p).name for p in result["split_parts"]],
        )]
    if result.get("rotated_out"):
        lines += ["", "Removed older local copies (keeping last "
                  f"{result.get('keep_last_n', 3)}): "
                  + ", ".join(Path(p).name for p in result["rotated_out"])]
    if result.get("warnings"):
        lines += ["", "Warnings:"] + [f"  - {w}" for w in result["warnings"]]
    if result.get("error_message"):
        lines += ["", f"Error: {result['error_message']}"]
    if result.get("delivery_notes"):
        lines += [""] + [f"  - {n}" for n in result["delivery_notes"]]
    lines += ["", "— Beaverstash"]
    return "\n".join(lines)


def send_email(
    settings: Settings,
    to_addrs: list[str],
    subject: str,
    body: str,
    attachment_paths: list[Path] | None = None,
) -> None:
    settings.require_gmail()
    if not to_addrs:
        raise RuntimeError("No email recipients configured for this project.")
    msg = EmailMessage()
    msg["From"] = f"{settings.email_from_name} <{settings.gmail_address}>"
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = subject
    msg.set_content(body)
    for att in attachment_paths or []:
        att = Path(att)
        data = att.read_bytes()
        msg.add_attachment(data, maintype="application", subtype="octet-stream",
                           filename=att.name)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as smtp:
        smtp.starttls()
        smtp.login(settings.gmail_address, settings.gmail_app_password)
        smtp.send_message(msg)


def send_test_email(settings: Settings, to_addr: str) -> None:
    send_email(
        settings,
        [to_addr],
        subject=f"[Beaverstash] Test email from {settings.server_name}",
        body=(
            f"Beaverstash on {settings.server_name} can send email.\n"
            "If you received this, Gmail delivery for backups is configured correctly."
        ),
    )
