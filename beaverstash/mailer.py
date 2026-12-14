"""Gmail SMTP delivery (STARTTLS + app password), HTML/text report formatting,
and email threading headers so split-part emails land in ONE Gmail thread.

Threading recipe (RFC 5322 / Gmail):
  * every part gets its own Message-ID:  <beaverstash-<label>-<random>@domain>
  * part 1's Message-ID is the thread root
  * later parts:  In-Reply-To = previous part's Message-ID,
                  References  = thread root + all earlier part Message-IDs
  * later parts also use subject "Re: <same subject as part 1>"
Gmail groups them into a single conversation when subject + References match.
"""
from __future__ import annotations

import html
import smtplib
import socket
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .config import Settings
from .utils import human_size, reassembly_instructions, slugify

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
# Gmail rejects messages over 25 MB, and mail attachments are base64-encoded
# (~33% larger on the wire), so cap each attachment well under the limit.
# Large backups are sent as one email PER PART (never all parts in one message),
# threaded together into a single Gmail conversation.
GMAIL_SAFE_ATTACHMENT_BYTES = 18 * 1024 * 1024

_STATUS_COLORS = {
    "success": ("#1a7f37", "✓ Success"),
    "partial": ("#bf8700", "⚠ Partial"),
    "failed": ("#cf222e", "✗ Failed"),
    "running": ("#0969da", "● Running"),
}


def parse_recipients(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [a.strip() for a in raw.replace(";", ",").split(",") if "@" in a.strip()]


def make_message_id(settings: Settings, label: str) -> str:
    """Unique Message-ID like <beaverstash-my-project-9f2ab31c4d5e@gmail.com>."""
    domain = ""
    if settings.gmail_address and "@" in settings.gmail_address:
        domain = settings.gmail_address.rsplit("@", 1)[1]
    if not domain:
        try:
            domain = socket.getfqdn() or "beaverstash.local"
        except Exception:
            domain = "beaverstash.local"
    return f"<beaverstash-{slugify(label)}-{uuid.uuid4().hex[:16]}@{domain}>"


def _duration_text(result: dict[str, Any]) -> str | None:
    try:
        from datetime import datetime

        start = datetime.fromisoformat(str(result.get("started_at")))
        end = datetime.fromisoformat(str(result.get("finished_at")))
        secs = int((end - start).total_seconds())
        if secs < 0:
            return None
        if secs < 60:
            return f"{secs}s"
        return f"{secs // 60}m {secs % 60:02d}s"
    except Exception:
        return None


def _part_line(result: dict[str, Any]) -> str:
    idx, total = result.get("_part_index"), result.get("_part_total")
    if idx and total:
        return f"This email contains part {idx} of {total}."
    return ""


def build_backup_body(result: dict[str, Any], settings: Settings) -> str:
    """Plain-text report (also the fallback for mail clients without HTML)."""
    color_label = _STATUS_COLORS.get(str(result.get("status", "")).lower(),
                                     (None, str(result.get("status", "?")).upper()))[1]
    lines = [
        f"Beaverstash backup — {result.get('project_name', '?')}",
        "=" * 60,
        f"Status:     {color_label}",
        f"Server:     {settings.server_name}",
    ]
    duration = _duration_text(result)
    if duration:
        lines.append(f"Duration:   {duration}")
    lines += [
        f"Started:    {result.get('started_at', '?')}",
        f"Finished:   {result.get('finished_at', '?')}",
        "",
        f"Project:    {result.get('project_path', '?')}",
        f"Folders:    {', '.join(result.get('folders') or []) or '(none)'}",
        f"Database:   {result.get('database_name') or '(none)'}"
        + (f"   (dump {human_size(result['db_dump_size_bytes'])})"
           if result.get("db_dump_size_bytes") is not None else ""),
        f"Zip file:   {Path(result['zip_path']).name if result.get('zip_path') else '(none)'}"
        + (f"   ({human_size(result['zip_size_bytes'])})" if result.get("zip_size_bytes") else ""),
    ]
    if result.get("email_parts_total"):
        lines.append(
            f"Email parts delivered: {len(result.get('email_parts_sent') or [])}"
            f"/{result['email_parts_total']}"
            + (f"  (failed: {', '.join(str(i) for i in result.get('email_parts_failed') or [])})"
               if result.get("email_parts_failed") else ""))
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
        lines += ["", "Delivery:"] + [f"  - {n}" for n in result["delivery_notes"]]
    part_line = _part_line(result)
    if part_line:
        lines += ["", part_line]
    lines += ["", "— Beaverstash"]
    return "\n".join(lines)


def build_backup_html(result: dict[str, Any], settings: Settings) -> str:
    """Styled HTML report (inline CSS only — renders in Gmail/webmail)."""
    esc = html.escape
    status_key = str(result.get("status", "")).lower()
    color, label = _STATUS_COLORS.get(status_key, ("#57606a", str(result.get("status", "?")).upper()))
    zip_name = Path(result["zip_path"]).name if result.get("zip_path") else "(none)"

    rows = [
        ("Server", settings.server_name),
        ("Started", str(result.get("started_at", "?"))),
        ("Finished", str(result.get("finished_at", "?"))),
    ]
    duration = _duration_text(result)
    if duration:
        rows.append(("Duration", duration))
    rows.append(("Project path", str(result.get("project_path", "?"))))
    rows.append(("Folders", ", ".join(result.get("folders") or []) or "(none)"))
    db_text = result.get("database_name") or "(none)"
    if result.get("db_dump_size_bytes") is not None:
        db_text += f" · dump {human_size(result['db_dump_size_bytes'])}"
    rows.append(("Database", db_text))
    rows.append(("Zip file", zip_name + (f" · {human_size(result['zip_size_bytes'])}"
                                         if result.get("zip_size_bytes") else "")))
    if result.get("email_parts_total"):
        sent = len(result.get("email_parts_sent") or [])
        rows.append(("Email parts", f"{sent}/{result['email_parts_total']} delivered"
                     + (f" (failed: {', '.join(str(i) for i in result.get('email_parts_failed') or [])})"
                        if result.get("email_parts_failed") else "")))

    part_html = ""
    idx, total = result.get("_part_index"), result.get("_part_total")
    if idx and total:
        pct = round(100 * idx / total)
        part_html = f"""
        <div style="background:#0969da;color:#fff;border-radius:8px;padding:12px 16px;margin:16px 0;font-size:15px">
          📦 <strong>Part {idx} of {total}</strong> — this email contains part {idx} only.
          <div style="background:rgba(255,255,255,.35);border-radius:4px;height:6px;margin-top:8px">
            <div style="background:#fff;border-radius:4px;height:6px;width:{pct}%"></div>
          </div>
        </div>"""

    split_html = ""
    if result.get("split_parts"):
        instructions = reassembly_instructions(
            zip_name, [Path(p).name for p in result["split_parts"]])
        split_html = f"""
        <h3 style="margin:20px 0 6px;font-size:14px;color:#24292f">🧩 Reassemble the backup</h3>
        <p style="margin:0 0 8px;color:#57606a;font-size:13px">Download every part email, then rebuild the zip:</p>
        <pre style="background:#0d1117;color:#e6edf3;border-radius:8px;padding:12px 14px;overflow-x:auto;font-size:12.5px">{esc(instructions)}</pre>"""

    drive_html = ""
    if result.get("drive_file_url"):
        drive_html = f"""
        <p style="margin:16px 0">
          <a href="{esc(str(result['drive_file_url']), quote=True)}"
             style="display:inline-block;background:#1a7f37;color:#fff;text-decoration:none;
                    padding:9px 18px;border-radius:6px;font-size:14px">☁️ Open in Google Drive</a>
        </p>"""

    warnings_html = ""
    if result.get("warnings"):
        items = "".join(f"<li>{esc(w)}</li>" for w in result["warnings"])
        warnings_html = f"""
        <div style="background:#fff8c5;border:1px solid #d4a72c;border-radius:8px;padding:10px 16px;margin:16px 0">
          <strong>⚠ Warnings</strong><ul style="margin:6px 0 0">{items}</ul></div>"""

    error_html = ""
    if result.get("error_message"):
        error_html = f"""
        <div style="background:#ffebe9;border:1px solid #cf222e;border-radius:8px;padding:10px 16px;margin:16px 0">
          <strong>✗ Error</strong><div style="margin-top:4px;font-size:13px">{esc(str(result['error_message']))}</div></div>"""

    notes_html = ""
    if result.get("delivery_notes"):
        items = "".join(f"<li>{esc(n)}</li>" for n in result["delivery_notes"])
        notes_html = f"""<div style="margin:16px 0"><strong>Delivery</strong><ul style="margin:6px 0 0;color:#24292f">{items}</ul></div>"""

    rotated_html = ""
    if result.get("rotated_out"):
        names = ", ".join(esc(Path(p).name) for p in result["rotated_out"])
        rotated_html = f'<p style="color:#57606a;font-size:12.5px">Removed older local copies (keeping last {esc(str(result.get("keep_last_n", 3)))}): {names}</p>'

    table_rows = "".join(
        f'<tr><td style="padding:7px 12px 7px 0;color:#57606a;white-space:nowrap;font-size:13px">{esc(k)}</td>'
        f'<td style="padding:7px 0;font-size:13px;color:#24292f">{esc(str(v))}</td></tr>'
        for k, v in rows
    )

    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f6f8fa;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif">
<div style="max-width:640px;margin:24px auto;background:#fff;border:1px solid #d0d7de;border-radius:12px;overflow:hidden">
  <div style="background:{color};color:#fff;padding:20px 24px">
    <div style="font-size:12px;letter-spacing:1.5px;text-transform:uppercase;opacity:.85">Beaverstash backup</div>
    <div style="font-size:22px;font-weight:700;margin-top:2px">{esc(str(result.get('project_name', '?')))}</div>
    <div style="margin-top:8px"><span style="background:rgba(255,255,255,.25);border-radius:20px;padding:3px 12px;font-size:13px;font-weight:600">{esc(label)}</span></div>
  </div>
  <div style="padding:8px 24px 20px">
    {part_html}
    <table style="border-collapse:collapse;width:100%">{table_rows}</table>
    {drive_html}{split_html}{warnings_html}{error_html}{notes_html}{rotated_html}
    <div style="border-top:1px solid #eaeef2;margin-top:20px;padding-top:12px;color:#8b949e;font-size:12px">
      Beaverstash · {esc(settings.server_name)} · sent automatically after a scheduled backup
    </div>
  </div>
</div>
</body></html>"""


def build_drive_notification(result: dict[str, Any], settings: Settings,
                             uploaded: bool) -> tuple[str, str, str]:
    """(subject, plain text, HTML) for the Drive-only delivery notification.

    Only sent when a project delivers to Google Drive WITHOUT an email
    channel: in 'both' mode the backup report already carries the Drive link.
    """
    esc = html.escape
    project = str(result.get("project_name") or "?")
    zip_name = Path(result["zip_path"]).name if result.get("zip_path") else "(none)"
    size = human_size(result["zip_size_bytes"]) if result.get("zip_size_bytes") else "-"
    drive_url = str(result.get("drive_file_url") or "")
    folder = str(result.get("drive_folder_name") or "")
    attempts = ((result.get("delivery_state") or {}).get("drive") or {}).get("attempts")
    finished = str(result.get("finished_at") or "?")
    error = str(result.get("error_message") or "").strip()

    label = "✓ Uploaded to Google Drive" if uploaded else "✗ Google Drive upload failed"
    subject = (
        f"[success] Beaverstash: {project} backed up to Google Drive ({size})"
        if uploaded else
        f"[failed] Beaverstash: Google Drive upload failed for {project}"
    )

    # ---- plain text ----
    lines = [
        "Beaverstash backup — Google Drive",
        "=" * 60,
        f"Status:       {label}",
        f"Server:       {settings.server_name}",
        f"Project:      {project}",
        f"Backup file:  {zip_name} ({size})",
        f"Finished:     {finished}",
    ]
    if folder:
        lines.append(f"Drive folder: {folder}")
    if uploaded and drive_url:
        lines.append(f"Drive link:   {drive_url}")
    if attempts:
        lines.append(f"Upload tries: {attempts}")
    if result.get("delivery_notes"):
        lines += ["", "Delivery:"] + [f"  - {n}" for n in result["delivery_notes"]]
    if result.get("warnings"):
        lines += ["", "Warnings:"] + [f"  - {w}" for w in result["warnings"]]
    if error:
        lines += ["", f"Error: {error}"]
    lines += ["", "— Beaverstash"]
    body = "\n".join(lines)

    # ---- HTML ----
    color = "#1a7f37" if uploaded else "#cf222e"
    intro = (
        "Your backup was uploaded to Google Drive successfully."
        if uploaded else
        "Your backup could NOT be uploaded to Google Drive."
    )
    rows = [
        ("Server", settings.server_name),
        ("Project", project),
        ("Backup file", f"{zip_name} ({size})"),
        ("Finished", finished),
    ]
    if folder:
        rows.append(("Drive folder", folder))
    if attempts:
        rows.append(("Upload attempts", str(attempts)))
    table_rows = "".join(
        f'<tr><td style="padding:7px 12px 7px 0;color:#57606a;white-space:nowrap;font-size:13px;vertical-align:top">{esc(k)}</td>'
        f'<td style="padding:7px 0;font-size:13px;color:#24292f">{esc(str(v))}</td></tr>'
        for k, v in rows
    )

    cta_html = ""
    if uploaded and drive_url:
        cta_html = f"""
    <p style="margin:18px 0 0">
      <a href="{esc(drive_url, quote=True)}"
         style="display:inline-block;background:#1a7f37;color:#fff;text-decoration:none;
                padding:9px 18px;border-radius:6px;font-size:14px">Open in Google Drive</a>
    </p>"""

    error_html = ""
    if error:
        error_html = f"""
    <div style="background:#ffebe9;border:1px solid #cf222e;border-radius:8px;padding:10px 16px;margin:16px 0 0">
      <strong style="font-size:14px">✗ Upload error</strong>
      <div style="margin-top:4px;font-size:13px;color:#24292f">{esc(error)}</div>
    </div>"""

    notes_html = ""
    if result.get("delivery_notes"):
        items = "".join(f"<li>{esc(str(n))}</li>" for n in result["delivery_notes"])
        notes_html = f"""
    <div style="margin:18px 0 0">
      <strong style="font-size:14px">Delivery</strong>
      <ul style="margin:6px 0 0;padding-left:20px;color:#24292f;font-size:13px">{items}</ul>
    </div>"""

    warnings_html = ""
    if result.get("warnings"):
        items = "".join(f"<li>{esc(str(w))}</li>" for w in result["warnings"])
        warnings_html = f"""
    <div style="background:#fff8c5;border:1px solid #d4a72c;border-radius:8px;padding:10px 16px;margin:16px 0 0">
      <strong style="font-size:14px">⚠ Warnings</strong>
      <ul style="margin:6px 0 0;padding-left:20px;font-size:13px">{items}</ul>
    </div>"""

    html_body = f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f6f8fa;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif">
<div style="max-width:640px;margin:24px auto;background:#fff;border:1px solid #d0d7de;border-radius:12px;overflow:hidden">
  <div style="background:{color};color:#fff;padding:20px 24px">
    <div style="font-size:12px;letter-spacing:1.5px;text-transform:uppercase;opacity:.85">Beaverstash · Google Drive backup</div>
    <div style="font-size:22px;font-weight:700;margin-top:2px">{esc(project)}</div>
    <div style="margin-top:8px"><span style="background:rgba(255,255,255,.25);border-radius:20px;padding:3px 12px;font-size:13px;font-weight:600">{esc(label)}</span></div>
  </div>
  <div style="padding:20px 24px">
    <p style="margin:0 0 16px;font-size:14px;color:#24292f">{esc(intro)}</p>
    <table style="border-collapse:collapse;width:100%">{table_rows}</table>{cta_html}{error_html}{notes_html}{warnings_html}
    <div style="border-top:1px solid #eaeef2;margin-top:20px;padding-top:12px;color:#8b949e;font-size:12px">
      Beaverstash · {esc(settings.server_name)} · sent automatically after a scheduled backup
    </div>
  </div>
</div>
</body></html>"""
    return subject, body, html_body


def send_email(
    settings: Settings,
    to_addrs: list[str],
    subject: str,
    body: str,
    attachment_paths: list[Path] | None = None,
    html_body: str | None = None,
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
) -> None:
    settings.require_gmail()
    if not to_addrs:
        raise RuntimeError("No email recipients configured for this project.")
    msg = EmailMessage()
    msg["From"] = f"{settings.email_from_name} <{settings.gmail_address}>"
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = subject
    if message_id:
        msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = " ".join(references)
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    for att in attachment_paths or []:
        att = Path(att)
        data = att.read_bytes()
        msg.add_attachment(data, maintype="application", subtype="octet-stream",
                           filename=att.name)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=120) as smtp:
        smtp.starttls()
        smtp.login(settings.gmail_address, settings.gmail_app_password)
        smtp.send_message(msg)


def send_test_email(settings: Settings, to_addr: str) -> None:
    body = (
        f"Beaverstash on {settings.server_name} can send email.\n"
        "If you received this, Gmail delivery for backups is configured correctly."
    )
    html_body = f"""<!DOCTYPE html>
<html><body style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:#f6f8fa;margin:0">
<div style="max-width:560px;margin:24px auto;background:#fff;border:1px solid #d0d7de;border-radius:12px;overflow:hidden">
  <div style="background:#1a7f37;color:#fff;padding:18px 24px;font-size:19px;font-weight:700">✓ Beaverstash test email</div>
  <div style="padding:16px 24px 22px;color:#24292f;font-size:14px">
    Beaverstash on <strong>{html.escape(settings.server_name)}</strong> can send email successfully.
    Backup reports from this server will look like this one.
  </div>
</div></body></html>"""
    send_email(
        settings, [to_addr],
        subject=f"[Beaverstash] Test email from {settings.server_name}",
        body=body, html_body=html_body,
    )
