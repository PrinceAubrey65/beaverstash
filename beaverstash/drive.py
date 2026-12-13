"""Google Drive delivery via OAuth2 (personal account).

First authorization is interactive (browser/localhost redirect) and caches a
refresh token in token.json; cron runs afterwards need no interaction.
"""
from __future__ import annotations

import time
from pathlib import Path

from .config import Settings

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def get_drive_service(settings: Settings, interactive: bool = False):
    """Return an authorized googleapiclient Drive service.

    interactive=True may open a browser / wait on localhost for OAuth consent
    (use for `test-drive --interactive`); cron must leave it False.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = None
    token_path: Path = settings.google_token_path
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if creds is None or not creds.valid:
        if creds is not None and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif interactive:
            if not settings.google_credentials_path.exists():
                raise RuntimeError(
                    f"Google credentials not found at {settings.google_credentials_path}. "
                    "Download an OAuth2 'Desktop app' client from Google Cloud Console "
                    "and save it there (see README)."
                )
            from google_auth_oauthlib.flow import InstalledAppFlow

            flow = InstalledAppFlow.from_client_secrets_file(
                str(settings.google_credentials_path), SCOPES
            )
            creds = flow.run_local_server(port=0)
        else:
            raise RuntimeError(
                "Google Drive is not authorized yet. Run once interactively: "
                "`backup.py test-drive --interactive`"
            )
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def ensure_folder(service, name: str, parent_id: str | None = None) -> str:
    """Find or create a Drive folder by name; returns its id."""
    q = f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    resp = service.files().list(q=q, spaces="drive", fields="files(id,name)").execute()
    files = resp.get("files", [])
    if files:
        return files[0]["id"]
    body = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        body["parents"] = [parent_id]
    created = service.files().create(body=body, fields="id").execute()
    return created["id"]


def _is_transient(exc: Exception) -> bool:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if status is not None:
        return status in (408, 429, 500, 502, 503, 504)
    text = str(exc)
    return any(code in text for code in ("408", "429", "500", "502", "503", "504",
                                         "Connection", "timed out", "Broken pipe"))


def _drive_chunked_upload(request, path: Path, progress: bool = False,
                           max_retries: int = 5, backoff: float = 2.0) -> dict:
    """Drive a resumable upload request to completion, retrying transient
    chunk failures with exponential backoff (same session — no restart)."""
    response = None
    retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            retries = 0
            if status and progress:
                pct = int(status.progress() * 100)
                print(f"  uploading {path.name}… {pct}%", end="\r", flush=True)
        except Exception as exc:
            if retries >= max_retries or not _is_transient(exc):
                raise
            retries += 1
            delay = backoff * (2 ** (retries - 1))
            if progress:
                print(f"  upload hiccup ({exc}); retrying in {delay}s…", flush=True)
            time.sleep(delay)
    if progress:
        print(f"  uploading {path.name}… 100%")
    return response


def find_existing_file(service, name: str, folder_id: str) -> dict | None:
    """Existing file with this name in the folder, if any (idempotency)."""
    q = (f"name = '{name.replace(chr(39), chr(92) + chr(39))}' "
         f"and '{folder_id}' in parents and trashed = false")
    resp = service.files().list(q=q, spaces="drive",
                                fields="files(id,name,size,webViewLink)").execute()
    files = resp.get("files", [])
    return files[0] if files else None


def upload_file(service, path: Path, folder_id: str, progress: bool = False,
                max_retries: int = 5, backoff: float = 2.0) -> dict:
    """Resumable upload with per-chunk retry. Returns {'id', 'webViewLink'}."""
    from googleapiclient.http import MediaFileUpload

    path = Path(path)
    media = MediaFileUpload(str(path), resumable=True)
    request = service.files().create(
        body={"name": path.name, "parents": [folder_id]},
        media_body=media,
        fields="id,webViewLink",
    )
    response = _drive_chunked_upload(request, path, progress, max_retries, backoff)
    # webViewLink may be absent on create response for some scopes — fetch it
    if not response.get("webViewLink"):
        try:
            full = service.files().get(fileId=response["id"], fields="webViewLink").execute()
            response["webViewLink"] = full.get("webViewLink", "")
        except Exception:
            response["webViewLink"] = ""
    return response


def upload_backup(settings: Settings, zip_path: Path, folder_name: str,
                  folder_id: str | None = None, interactive: bool = False,
                  service=None) -> dict:
    """Upload *zip_path* under root/<folder_name>. Returns upload result + folder id.

    Idempotent: if a file with the same name and byte size already exists in
    the destination folder (e.g. a previous attempt actually completed but
    its response was lost), it is reused instead of uploading a duplicate.
    If a same-name file exists with a different size, its content is replaced
    via update() so retries converge on one complete file.
    """
    from googleapiclient.http import MediaFileUpload

    zip_path = Path(zip_path)
    service = service or get_drive_service(settings, interactive=interactive)
    root_id = ensure_folder(service, settings.google_drive_root_folder)
    project_folder_id = folder_id or ensure_folder(service, folder_name, parent_id=root_id)

    existing = find_existing_file(service, zip_path.name, project_folder_id)
    if existing and str(existing.get("size", "")) == str(zip_path.stat().st_size):
        result = {
            "id": existing["id"],
            "webViewLink": existing.get("webViewLink", ""),
            "folder_id": project_folder_id,
            "skipped_existing": True,
        }
        if not result["webViewLink"]:
            try:
                full = service.files().get(fileId=result["id"], fields="webViewLink").execute()
                result["webViewLink"] = full.get("webViewLink", "")
            except Exception:
                pass
        return result
    if existing:
        media = MediaFileUpload(str(zip_path), resumable=True)
        request = service.files().update(fileId=existing["id"], media_body=media,
                                         fields="id,webViewLink")
        result = _drive_chunked_upload(request, zip_path)
        if not result.get("webViewLink"):
            result = {**existing, **result}
        result["folder_id"] = project_folder_id
        result["replaced_existing"] = True
        return result

    result = upload_file(service, zip_path, project_folder_id)
    result["folder_id"] = project_folder_id
    return result
