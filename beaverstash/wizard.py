"""Interactive project setup wizard (`backup.py add-project` / `edit-project`)."""
from __future__ import annotations

import getpass
from pathlib import Path

from . import db as meta_db
from .config import Settings
from .picker import pick_folders
from .utils import slugify

DELIVERY_MODES = {
    "1": "local",
    "2": "email",
    "3": "drive",
    "4": "both",
}


def _ask(prompt: str, default: str = "", input_fn=input) -> str:
    suffix = f" [{default}]" if default else ""
    val = input_fn(f"{prompt}{suffix}: ").strip()
    return val or default


def _ask_yes_no(prompt: str, default: bool = True, input_fn=input) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        val = input_fn(f"{prompt} ({hint}): ").strip().lower()
        if not val:
            return default
        if val in {"y", "yes"}:
            return True
        if val in {"n", "no"}:
            return False
        print("Please answer y or n.")


def pick_database(settings: Settings, current_project: str | None = None,
                  current_db: str | None = None, input_fn=input, print_fn=print) -> str | None:
    """List user databases, marking any already claimed by another project."""
    try:
        databases = meta_db.list_user_databases(settings)
    except Exception as exc:
        print_fn(f"⚠ Could not list databases ({exc}).")
        manual = _ask("Type a database name manually (blank = none)", "", input_fn)
        return manual or None
    try:
        owners = meta_db.database_owner_map(settings)
    except Exception:
        owners = {}

    print_fn("")
    print_fn("Available databases (read-only dump; system databases hidden):")
    print_fn("   0. (none — files-only backup)")
    for i, name in enumerate(databases, 1):
        owner = owners.get(name)
        if owner and owner != current_project:
            tag = f"   [USED by project: {owner}]"
        elif owner:
            tag = "   [used by this project]"
        else:
            tag = ""
        current_tag = "   ← current selection" if name == current_db else ""
        print_fn(f"{i:>4}. {name}{tag}{current_tag}")
    if not databases:
        print_fn("  (no user databases visible to the dump user)")

    while True:
        raw = _ask("Choose a database number", "0", input_fn)
        if raw.isdigit():
            n = int(raw)
            if n == 0:
                return None
            if 1 <= n <= len(databases):
                chosen = databases[n - 1]
                owner = owners.get(chosen)
                if owner and owner != current_project:
                    print_fn(f"⚠ Database '{chosen}' is already chosen for project '{owner}'.")
                    if not _ask_yes_no("Use it for this project too?", default=False, input_fn=input_fn):
                        continue
                return chosen
        print_fn("Please enter a number from the list.")


def _ask_delivery(settings: Settings, project_name: str, current: dict | None = None,
                  input_fn=input, print_fn=print) -> dict:
    current = current or {}
    print_fn("")
    print_fn("Delivery method:")
    print_fn("  1. Local only (zip kept under backups/<project>/, last 3)")
    print_fn("  2. Email attachment (Gmail)")
    print_fn("  3. Google Drive upload")
    print_fn("  4. Both email + Drive")
    default_mode = current.get("delivery_mode", "local")
    default_key = {v: k for k, v in DELIVERY_MODES.items()}[default_mode]
    while True:
        raw = _ask("Choose delivery method", default_key, input_fn)
        if raw in DELIVERY_MODES:
            mode = DELIVERY_MODES[raw]
            break
        print_fn("Please enter 1, 2, 3 or 4.")
    out: dict = {"delivery_mode": mode}
    if mode in {"email", "both"}:
        out["email_to"] = _ask("Notify / send to (comma-separated emails)",
                               current.get("email_to") or "", input_fn)
        if "@" not in out["email_to"]:
            print_fn("⚠ That doesn't look like an email address — delivery will fail until fixed.")
    if mode in {"drive", "both"}:
        out["drive_folder_name"] = _ask(
            "Google Drive folder name (created under the root folder)",
            current.get("drive_folder_name") or project_name, input_fn)
    split_default = str(current.get("split_size_mb") or settings.default_split_size_mb)
    out["split_size_mb"] = int(_ask("Max MB per email part (zip is split above this)",
                                    split_default, input_fn) or split_default)
    return out


def add_project_flow(settings: Settings, input_fn=input, print_fn=print) -> dict:
    print_fn("== Beaverstash: add a project ==")
    while True:
        name = _ask("Project name", "", input_fn)
        if not name:
            print_fn("Project name cannot be empty.")
            continue
        if meta_db.get_project(settings, name):
            print_fn(f"⚠ A project named '{name}' already exists. Choose another name.")
            continue
        break

    default_path = f"/var/www/html/{slugify(name)}"
    while True:
        raw_path = _ask("Project full path", default_path, input_fn)
        path = Path(raw_path).expanduser()
        if path.exists() and path.is_dir():
            break
        print_fn(f"⚠ '{path}' does not exist or is not a directory.")
        if not _ask_yes_no("Use it anyway (you may create it later)?", default=False, input_fn=input_fn):
            continue
        break
    path = path.resolve() if path.exists() else path

    folders: list[str] = []
    if path.exists() and _ask_yes_no("Pick folders to back up now (e.g. media)?", default=True, input_fn=input_fn):
        folders = pick_folders(path, input_fn=input_fn, print_fn=print_fn)
    elif _ask_yes_no("Enter folders manually, one per line (blank line = done)?", default=False, input_fn=input_fn):
        print_fn("Enter folder paths relative to the project (e.g. media). Blank line finishes.")
        while True:
            rel = input_fn("  folder: ").strip()
            if not rel:
                break
            folders.append(rel)
    if not folders:
        print_fn("⚠ No folders selected — this will be a database-only backup (or empty).")

    database_name = pick_database(settings, input_fn=input_fn, print_fn=print_fn)
    delivery = _ask_delivery(settings, name, input_fn=input_fn, print_fn=print_fn)

    keep_default = str(settings.default_keep_last_n)
    keep = int(_ask("How many local zip copies to keep (older ones are deleted)",
                    keep_default, input_fn) or keep_default)

    zip_password = None
    if _ask_yes_no("Password-protect the zip (database dump inside is sensitive)?", default=False, input_fn=input_fn):
        while True:
            pw1 = getpass.getpass("Zip password: ")
            pw2 = getpass.getpass("Confirm zip password: ")
            if pw1 and pw1 == pw2:
                zip_password = pw1
                break
            print_fn("Passwords don't match or are empty — try again.")

    project = {
        "name": name,
        "slug": slugify(name),
        "path": str(path),
        "database_name": database_name,
        "keep_last_n": keep,
        "zip_password": zip_password,
        "enabled": 1,
        **delivery,
    }
    print_fn("")
    print_fn("---- Summary ----")
    print_fn(f"Name:     {name}")
    print_fn(f"Path:     {path}")
    print_fn(f"Folders:  {', '.join(folders) or '(none)'}")
    print_fn(f"Database: {database_name or '(none)'}")
    print_fn(f"Delivery: {delivery['delivery_mode']}"
             + (f" to {delivery.get('email_to')}" if delivery.get("email_to") else "")
             + (f" → Drive/{delivery.get('drive_folder_name')}" if delivery.get("drive_folder_name") else ""))
    print_fn(f"Keep:     last {keep} local zips | Split above {delivery['split_size_mb']} MB")
    if not _ask_yes_no("Save this project?", default=True, input_fn=input_fn):
        print_fn("Cancelled — nothing saved.")
        raise SystemExit(1)
    pid = meta_db.create_project(settings, project, folders)
    project["id"] = pid
    project["folders"] = folders
    print_fn(f"✅ Project '{name}' saved (id {pid}).")
    print_fn("Suggested cron line (nightly 02:00, all projects):")
    print_fn(f"0 2 * * * cd {Path(settings.backups_root).parent} && .venv/bin/python backup.py run --all >> logs/cron.log 2>&1")
    return project


def edit_project_flow(settings: Settings, name_or_slug: str, input_fn=input, print_fn=print) -> dict:
    project = meta_db.get_project(settings, name_or_slug)
    if not project:
        raise SystemExit(f"No project named {name_or_slug!r}. Run `list-projects` to see them.")
    print_fn(f"== Editing '{project['name']}' (blank keeps current value) ==")
    fields: dict = {}
    fields["path"] = _ask("Project full path", project["path"], input_fn)
    if _ask_yes_no("Re-pick folders to back up?", default=False, input_fn=input_fn):
        if Path(fields["path"]).exists():
            fields_folders = pick_folders(Path(fields["path"]), initial=project.get("folders") or [],
                                          input_fn=input_fn, print_fn=print_fn)
        else:
            fields_folders = project.get("folders") or []
    else:
        print_fn(f"Folders (unchanged): {', '.join(project.get('folders') or []) or '(none)'}")
        fields_folders = None
    if _ask_yes_no("Change database selection?", default=False, input_fn=input_fn):
        fields["database_name"] = pick_database(
            settings, current_project=project["name"], current_db=project.get("database_name"),
            input_fn=input_fn, print_fn=print_fn)
    delivery = _ask_delivery(settings, project["name"], current=project, input_fn=input_fn, print_fn=print_fn)
    fields.update(delivery)
    fields["keep_last_n"] = int(_ask("Keep last N local zips", str(project.get("keep_last_n", 3)), input_fn) or project.get("keep_last_n", 3))
    if _ask_yes_no("Change enabled/disabled?", default=False, input_fn=input_fn):
        fields["enabled"] = 1 if _ask_yes_no("Enabled?", default=True, input_fn=input_fn) else 0
    if _ask_yes_no("Change zip password?", default=False, input_fn=input_fn):
        if _ask_yes_no("Remove zip password?", default=False, input_fn=input_fn):
            fields["zip_password"] = None
        else:
            fields["zip_password"] = getpass.getpass("New zip password: ") or project.get("zip_password")
    meta_db.update_project(settings, project["id"], fields, folders=fields_folders)
    print_fn(f"✅ Project '{project['name']}' updated.")
    updated = meta_db.get_project(settings, project["name"])
    return updated or project
