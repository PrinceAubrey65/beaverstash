"""Terminal folder browser for the interactive wizard.

Two front-ends over the same selection state:

* **Arrow-key picker** (real TTY):  ↑/↓ navigate · Enter select/deselect ·
  → open folder · ← back · a select all here · c clear · d done · q quit
* **Numbered picker** (fallback for pipes/scripts/non-TTY):
  type a number to open, ``x<number>`` to select, b/a/c/d/q as above

Everything is plain-terminal (works over SSH); no curses/TUI dependency.
"""
from __future__ import annotations

import os
import sys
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


# ------------------------------------------------------------ numbered picker

def pick_folders_numbered(root: Path, initial: list[str] | None = None, input_fn=input, print_fn=print) -> list[str]:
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


# ------------------------------------------------------------ arrow-key picker

_KEY_BYTES = {
    b"\x1b[A": "up", b"\x1bOA": "up", b"k": "up",
    b"\x1b[B": "down", b"\x1bOB": "down", b"j": "down",
    b"\x1b[C": "right", b"\x1bOC": "right",
    b"\x1b[D": "left", b"\x1bOD": "left", b"\x1b": "back",
    b"\x1b[H": "home", b"\x1bOH": "home", b"\x1b[1~": "home",
    b"\x1b[F": "end", b"\x1bOF": "end", b"\x1b[4~": "end",
    b"\x1b[5~": "pageup", b"\x1b[6~": "pagedown",
    b"\x1b[3~": "delete",
    b"\r": "enter", b"\n": "enter", b" ": "enter",
    b"a": "all", b"c": "clear", b"d": "done", b"q": "quit", b"\x03": "quit",
}


def parse_key_bytes(data: bytes) -> str | None:
    """Map raw terminal bytes to a picker token (None = ignore)."""
    return _KEY_BYTES.get(data)


def read_key(fd: int = 0) -> str:
    """Read one keypress from a raw-mode terminal fd.

    Arrow keys arrive as ESC [ A/B/C/D; PageUp/PageDown/Home/End arrive as
    longer CSI sequences.  A lone ESC (with nothing following within 50 ms)
    is reported as 'back'.  EOF is reported as 'quit'.
    """
    import select

    first = os.read(fd, 1)
    if not first:
        return "quit"
    if first != b"\x1b":
        return parse_key_bytes(first) or "unknown"

    # ESC can be a lone Escape or the start of a CSI/SS3 sequence.  Read the
    # whole sequence so PageUp/PageDown etc. are not split into stray bytes.
    seq = bytearray(first)
    while len(seq) < 8:
        ready, _, _ = select.select([fd], [], [], 0.05 if len(seq) == 1 else 0.01)
        if not ready:
            break
        seq += os.read(fd, 1)
        if len(seq) == 2:
            if seq[1] not in (ord("["), ord("O")):
                break  # Alt+key — treat as Escape/back
        elif seq[1] == ord("["):
            if 0x40 <= seq[-1] <= 0x7E:
                break  # CSI final byte reached
        elif seq[1] == ord("O"):
            break  # SS3 sequence is two bytes after ESC
    token = parse_key_bytes(bytes(seq))
    if token:
        return token
    return "back" if len(seq) == 1 else "unknown"


class ArrowKeyPicker:
    """Selection state machine for the arrow-key picker (no terminal I/O,
    so it is fully unit-testable)."""

    def __init__(self, root: Path, initial: list[str] | None = None):
        self.root = Path(root).expanduser().resolve()
        self.selected: set[str] = set(initial or [])
        self.current: Path = self.root
        self.cursor = 0
        self.done = False
        self.cancelled = False

    def entries(self) -> list[Path]:
        return list_subdirs(self.current)

    def highlighted(self) -> Path | None:
        entries = self.entries()
        if 0 <= self.cursor < len(entries):
            return entries[self.cursor]
        return None

    def _rel(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def handle_key(self, token: str) -> None:
        entries = self.entries()
        if token == "up":
            self.cursor = max(0, self.cursor - 1)
        elif token == "down":
            if entries:
                self.cursor = min(len(entries) - 1, self.cursor + 1)
        elif token == "right":
            target = self.highlighted()
            if target is not None:
                self.current = target
                self.cursor = 0
        elif token in ("left", "back"):
            if self.current != self.root:
                self.current = self.current.parent
                self.cursor = 0
        elif token == "enter":
            target = self.highlighted()
            if target is not None:
                self.selected.symmetric_difference_update({self._rel(target)})
        elif token == "all":
            for entry in entries:
                self.selected.add(self._rel(entry))
        elif token == "clear":
            self.selected.clear()
        elif token == "done":
            self.done = True
        elif token == "quit":
            self.cancelled = True
            self.done = True
        # 'unknown' tokens are ignored

    def render(self, width: int = 72) -> str:
        rel_current = "." if self.current == self.root else str(self.current.relative_to(self.root))
        lines = [
            f"📁 {self.root}   (browsing: {rel_current})",
            "Selected: " + (", ".join(sorted(self.selected)) if self.selected else "(nothing yet)"),
            "-" * 60,
        ]
        entries = self.entries()
        if not entries:
            lines.append("  (no subfolders here — ← go back, d done)")
        for i, entry in enumerate(entries):
            rel = self._rel(entry)
            mark = "[x]" if rel in self.selected else "[ ]"
            cursor = "❯" if i == self.cursor else " "
            name = entry.name
            max_name = max(10, width - 12)
            if len(name) > max_name:
                name = name[: max_name - 1] + "…"
            lines.append(f"{cursor} {mark} {name}/")
        lines.append("-" * 60)
        lines.append("↑↓ navigate · Enter select · → open · ← back · a all · c clear · d done · q quit")
        return "\n".join(lines)


def pick_folders_arrow(root: Path, initial: list[str] | None = None, out=None) -> list[str]:
    import shutil
    import termios
    import tty

    out = out or sys.stdout
    picker = ArrowKeyPicker(root, initial)
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        out.write("\033[?25l")  # hide cursor
        out.flush()
        while not picker.done:
            width = shutil.get_terminal_size().columns
            out.write("\033[H\033[2J" + picker.render(width).replace("\n", "\r\n"))
            out.flush()
            picker.handle_key(read_key(fd))
    except KeyboardInterrupt:
        picker.cancelled = True
    finally:
        out.write("\033[?25h")  # show cursor
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        out.flush()
    out.write("\n")
    if picker.cancelled:
        raise SystemExit(1)
    return sorted(picker.selected)


# ------------------------------------------------------------ generic choice menu

class ArrowMenu:
    """State machine for a single-choice arrow menu (↑↓ + Enter).

    Options are (value, label) pairs. Cursor wraps around; long lists are
    windowed in render() so the menu never floods the terminal.
    """

    def __init__(self, title: str, options: list, default_index: int = 0, window: int = 15):
        self.title = title
        self.options = [(o, o) if isinstance(o, str) else (o[0], o[1]) for o in options]
        if not self.options:
            raise ValueError("ArrowMenu needs at least one option")
        self.cursor = max(0, min(default_index, len(self.options) - 1))
        self.window = max(3, window)
        self.done = False
        self.cancelled = False
        self.result = None

    def handle_key(self, token: str) -> None:
        n = len(self.options)
        if token in ("up",):
            self.cursor = (self.cursor - 1) % n
        elif token in ("down",):
            self.cursor = (self.cursor + 1) % n
        elif token == "enter":
            self.result = self.options[self.cursor][0]
            self.done = True
        elif token in ("quit", "back"):
            self.cancelled = True
            self.done = True
        # left/right/all/clear/unknown: no-op for single-choice menus

    def render(self, width: int = 72) -> str:
        lines = [self.title, "-" * 60]
        n = len(self.options)
        if n > self.window:
            start = min(max(0, self.cursor - self.window // 2), n - self.window)
        else:
            start = 0
        if start > 0:
            lines.append("  ↑ more above")
        for i in range(start, min(n, start + self.window)):
            value, label = self.options[i]
            cursor = "❯" if i == self.cursor else " "
            lines.append(f"{cursor} {label}")
        if start + self.window < n:
            lines.append("  ↓ more below")
        lines.append("-" * 60)
        lines.append("↑↓ navigate · Enter select · q quit")
        return "\n".join(lines)


def _choose_arrow(title: str, options: list, default_index: int = 0, out=None):
    import shutil
    import termios
    import tty

    out = out or sys.stdout
    menu = ArrowMenu(title, options, default_index)
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        out.write("\033[?25l")
        out.flush()
        while not menu.done:
            width = shutil.get_terminal_size().columns
            out.write("\033[H\033[2J" + menu.render(width).replace("\n", "\r\n"))
            out.flush()
            menu.handle_key(read_key(fd))
    except KeyboardInterrupt:
        menu.cancelled = True
    finally:
        out.write("\033[?25h")
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        out.flush()
    out.write("\n")
    if menu.cancelled:
        raise SystemExit(1)
    return menu.result


def _choose_numbered(title: str, options: list, default_index: int = 0,
                     input_fn=input, print_fn=print, numbering_start: int = 1):
    normalized = [(o, o) if isinstance(o, str) else (o[0], o[1]) for o in options]
    print_fn(title)
    for i, (_value, label) in enumerate(normalized):
        print_fn(f"{i + numbering_start:>3}. {label}")
    default_label = normalized[default_index][1] if normalized else ""
    while True:
        try:
            raw = input_fn(f"Choose [{numbering_start + default_index}] (blank = {default_label}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print_fn("\nCancelled.")
            raise SystemExit(1)
        if raw == "":
            return normalized[default_index][0]
        if raw.isdigit():
            idx = int(raw) - numbering_start
            if 0 <= idx < len(normalized):
                return normalized[idx][0]
        print_fn(f"Please enter a number between {numbering_start} and {numbering_start + len(normalized) - 1}.")


def is_interactive_tty(input_fn=input) -> bool:
    """True when arrow-key UI is usable: real stdin/stdout terminals and the
    real input() (a fake input_fn in tests/scripts means numbered fallback)."""
    return input_fn is input and sys.stdin.isatty() and sys.stdout.isatty()


def choose(title: str, options: list, default_index: int = 0,
           input_fn=input, print_fn=print, numbering_start: int = 1):
    """Single-choice prompt used for EVERY choice point in the tool.

    On a TTY: arrow menu (↑↓ navigate, Enter select). Otherwise (pipes,
    scripts, tests with a fake input_fn): numbered list with the default
    pre-selected on a blank answer.
    """
    if is_interactive_tty(input_fn):
        try:
            return _choose_arrow(title, options, default_index)
        except (OSError, AttributeError):
            pass  # terminal quirks — fall through to numbered
    return _choose_numbered(title, options, default_index,
                            input_fn=input_fn, print_fn=print_fn,
                            numbering_start=numbering_start)


# ------------------------------------------------------------ dispatcher

def pick_folders(root: Path, initial: list[str] | None = None, input_fn=input, print_fn=print) -> list[str]:
    """Arrow-key picker on a real TTY; numbered picker otherwise (pipes,
    scripts, cron, tests with a fake input_fn)."""
    if is_interactive_tty(input_fn):
        try:
            return pick_folders_arrow(root, initial)
        except (OSError, AttributeError):
            pass  # terminal quirks — fall through to the numbered picker
    return pick_folders_numbered(root, initial, input_fn=input_fn, print_fn=print_fn)
