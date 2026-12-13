"""Pure helpers: slugs, sizes, zip splitting and local rotation.

Kept dependency-free and free of DB/network access so they are easy to unit test.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug or "project"


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"  # pragma: no cover


def dir_size(path: Path, skip_dirs: set[Path] | None = None) -> tuple[int, list[str]]:
    """Total size of a file/dir without following symlinked directories.

    Returns (bytes, warnings). Symlinks to files count their target size via
    stat; broken/unreadable entries become warnings instead of exceptions.
    """
    skip_dirs = {p.resolve() for p in (skip_dirs or set())}
    warnings: list[str] = []
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size, warnings
        except OSError as exc:
            return 0, [f"{path}: {exc}"]
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        root_p = Path(root)
        # prune skipped dirs and symlinked dirs (os.walk won't follow them,
        # but prune explicitly so they never get descended into)
        keep = []
        for d in dirs:
            dp = root_p / d
            if dp.resolve() in skip_dirs:
                continue
            if dp.is_symlink():
                continue
            keep.append(d)
        dirs[:] = keep
        for f in files:
            fp = root_p / f
            try:
                total += fp.stat().st_size
            except OSError as exc:
                warnings.append(f"{fp}: {exc}")
    return total, warnings


def split_file(path: Path, chunk_bytes: int, out_dir: Path | None = None) -> list[Path]:
    """Split *path* into numbered parts ``<name>.001``, ``<name>.002`` …

    Returns the part paths. Reassembly: ``cat <name>.001 <name>.002 … > <name>``.
    """
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")
    path = Path(path)
    out_dir = Path(out_dir) if out_dir else path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    idx = 1
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_bytes)
            if not chunk:
                break
            part = out_dir / f"{path.name}.{idx:03d}"
            part.write_bytes(chunk)
            parts.append(part)
            idx += 1
    return parts


def reassembly_instructions(zip_name: str, part_names: list[str]) -> str:
    joined = " ".join(part_names)
    return (
        f"This backup zip ({zip_name}) was too large for one email and has been "
        "split into numbered parts attached to this message.\n"
        "To reassemble it, download all parts into one folder, then run:\n"
        f"    cat {joined} > {zip_name}\n"
        f"On Windows PowerShell:\n"
        f"    Get-Content {', '.join(part_names)} -Encoding Byte | Set-Content {zip_name} -Encoding Byte\n"
        "Then unzip the restored file as normal."
    )


def rotate_backups(project_dir: Path, keep: int, pattern: str = "*.zip") -> list[Path]:
    """Keep only the newest *keep* zips in *project_dir*; delete the rest.

    Sorted by mtime (then name). Returns the deleted paths.
    """
    project_dir = Path(project_dir)
    if not project_dir.exists():
        return []
    zips = sorted(
        (p for p in project_dir.glob(pattern) if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    if keep < 0:
        keep = 0
    excess = zips[: max(0, len(zips) - keep)]
    deleted: list[Path] = []
    for p in excess:
        try:
            p.unlink()
            deleted.append(p)
        except OSError:
            pass
    return deleted


def copy_with_progress(src: Path, dst: Path) -> None:  # pragma: no cover - thin wrapper
    shutil.copyfile(src, dst)
