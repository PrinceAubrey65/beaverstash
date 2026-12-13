"""Google Drive delivery via OAuth2 (personal account).

First authorization is interactive (browser/localhost redirect) and caches a
refresh token in token.json; cron runs afterwards need no interaction.
"""
from __future__ import annotations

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


def upload_file(service, path: Path, folder_id: str, progress: bool = False) -> dict:
    """Resumable upload. Returns {'id': ..., 'webViewLink': ...}."""
    from googleapiclient.http import MediaFileUpload

    path = Path(path)
    media = MediaFileUpload(str(path), resumable=True)
    request = service.files().create(
        body={"name": path.name, "parents": [folder_id]},
        media_body=media,
        fields="id,webViewLink",
    )
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status and progress:
            pct = int(status.progress() * 100)
            print(f"  uploading {path.name}… {pct}%", end="\r", flush=True)
    if progress:
        print(f"  uploading {path.name}… 100%")
    # webViewLink may be absent on create response for some scopes — fetch it
    if not response.get("webViewLink"):
        try:
            full = service.files().get(fileId=response["id"], fields="webViewLink").execute()
            response["webViewLink"] = full.get("webViewLink", "")
        except Exception:
            response["webViewLink"] = ""
    return response


def upload_backup(settings: Settings, zip_path: Path, folder_name: str,
                  folder_id: str | None = None, interactive: bool = False) -> dict:
    """Upload *zip_path* under root/<folder_name>. Returns upload result + folder id."""
    service = get_drive_service(settings, interactive=interactive)
    root_id = ensure_folder(service, settings.google_drive_root_folder)
    project_folder_id = folder_id or ensure_folder(service, folder_name, parent_id=root_id)
    result = upload_file(service, zip_path, project_folder_id)
    result["folder_id"] = project_folder_id
    return result
