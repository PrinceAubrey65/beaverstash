"""Terminal folder browser for the interactive wizard.

No curses/TUI dependency — a numbered keyboard loop that works over plain SSH:

    Enter a number      open that folder
    x<number>           toggle-select that folder (e.g. x3)
    a                   select all folders in the current level
    c                   clear all selections
    b                   go back one level
    d                   done
    q                   quit / cancel
"""
from __future__ import annotations

from pathlib import Path

# Never offered for selection (would cause recursion / bloat / VCS noise)
EXCLUDED_NAMES = {".git", ".venv", "__pycache__", "backups", ".idea", ".vscode"}


def list_subdirs(directory: Path) -> list[Path]:
    try:
        entries = sorted(
            (p for p in directory.iterdir() if p.is_dir() and not p.is_symlink()),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return []
    return [p for p in entries if p.name not in EXCLUDED_NAMES]


def validate_relative(root: Path, rel: str) -> Path:
    """Resolve *rel* under *root*, rejecting escapes and excluded dirs."""
    root = root.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"Path escapes project folder: {rel!r}")
    parts = Path(rel).parts
    if any(part in EXCLUDED_NAMES for part in parts):
        raise ValueError(f"Folder is excluded from backups: {rel!r}")
    return target


def pick_folders(root: Path, initial: list[str] | None = None, input_fn=input, print_fn=print) -> list[str]:
    root = Path(root).expanduser().resolve()
    selected: set[str] = set(initial or [])
    current = root

    while True:
        rel_current = "." if current == root else str(current.relative_to(root))
        subdirs = list_subdirs(current)
        print_fn("")
        print_fn(f"📁 {root}   (browsing: {rel_current})")
        if selected:
            print_fn("Selected: " + ", ".join(sorted(selected)))
        else:
            print_fn("Selected: (nothing yet)")
        print_fn("-" * 60)
        shown = []
        for i, d in enumerate(subdirs, 1):
            rel = str(d.relative_to(root))
            mark = "[x]" if rel in selected else "[ ]"
            suffix = "  ← selected" if rel in selected else ""
            print_fn(f"  {i:>2}. {mark} {d.name}/{suffix}")
            shown.append(rel)
        if not subdirs:
            print_fn("  (no subfolders here — press d when done, or b to go back)")
        print_fn("-" * 60)
        print_fn("Enter number = open folder | x<number> = select/deselect | "
                 "a = select all here | c = clear | b = back | d = done | q = quit")

        try:
            choice = input_fn("Your choice: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print_fn("\nCancelled.")
            raise SystemExit(1)

        if choice in {"q", "quit"}:
            print_fn("Cancelled.")
            raise SystemExit(1)
        if choice == "d" or choice == "done" or choice == "":
            return sorted(selected)
        if choice == "b":
            if current != root:
                current = current.parent
            continue
        if choice == "c":
            selected.clear()
            continue
        if choice == "a":
            selected.update(shown)
            continue
        if choice.startswith("x") and choice[1:].isdigit():
            n = int(choice[1:])
            if 1 <= n <= len(shown):
                rel = shown[n - 1]
                selected.symmetric_difference_update({rel})
            else:
                print_fn("No such folder number.")
            continue
        if choice.isdigit():
            n = int(choice)
            if 1 <= n <= len(subdirs):
                current = subdirs[n - 1]
            else:
                print_fn("No such folder number.")
            continue
        print_fn("Please enter a number, x<number>, a, c, b, d or q.")
