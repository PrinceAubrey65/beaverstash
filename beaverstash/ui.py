"""Full-screen terminal UI for the interactive mode.

The terminal's alternate screen is used so menus redraw in place instead of
stacking output below the previous menu.  ``←``/``Esc`` walks back to the
previous screen, ``q`` quits, and long-running commands temporarily hand the
terminal back so their output streams normally.

No curses dependency — plain ANSI escape codes, so it works over SSH.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass

from .picker import read_key

BACK = object()  # returned when the user pressed ← / Esc


class QuitApp(Exception):
    """The user asked to leave the interactive application."""


@dataclass(frozen=True)
class Section:
    """A non-selectable section heading inside a Menu."""

    title: str


@dataclass
class _Option:
    value: object
    label: str
    hint: str = ""


# ------------------------------------------------------------------ styling

def color_enabled(stream=None) -> bool:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") is not None or os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _style(text: str, codes: str, enabled: bool) -> str:
    return f"\033[{codes}m{text}\033[0m" if enabled and codes else text


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) >= width:
        return text[:width]
    return text + " " * (width - len(text))


def _clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _wrap(text: str, width: int) -> list[str]:
    """Hard-wrap text, preserving blank lines and leading indentation."""
    width = max(1, width)
    lines: list[str] = []
    for raw in str(text).replace("\r\n", "\n").replace("\t", "    ").split("\n"):
        if not raw:
            lines.append("")
            continue
        while len(raw) > width:
            lines.append(raw[:width])
            raw = raw[width:]
        lines.append(raw)
    return lines or [""]


def _header(title: str, width: int, color: bool) -> str:
    text = _clip(f" Beaverstash  ·  {title}", width)
    return _style(_fit(text, width), "7", color)


def exception_text(exc: BaseException) -> str:
    """Short human text for a command that stopped early."""
    if isinstance(exc, KeyboardInterrupt):
        return "Cancelled."
    if isinstance(exc, SystemExit):
        code = exc.code
        return code if isinstance(code, str) and code else "Cancelled."
    return str(exc) or exc.__class__.__name__


# ------------------------------------------------------------------ menu

class Menu:
    """State machine for a full-screen single-choice menu (no terminal I/O).

    Options are ``value``, ``(value, label)`` or ``(value, label, hint)``.
    ``Section`` entries add a non-selectable heading and are skipped by the
    cursor.  Long menus are windowed around the selection.
    """

    def __init__(self, title: str, options: list, default_index: int = 0,
                 subtitle: str | None = None, back: bool = True,
                 footer: str | None = None):
        self.title = title
        self.subtitle = subtitle
        self.back = back
        self.footer = footer
        self.entries: list[Section | _Option] = []
        for item in options:
            if isinstance(item, Section):
                if not self.entries or not isinstance(self.entries[-1], Section):
                    self.entries.append(item)
                continue
            if isinstance(item, str):
                self.entries.append(_Option(item, item))
            elif len(item) == 2:
                self.entries.append(_Option(item[0], item[1]))
            elif len(item) == 3:
                self.entries.append(_Option(item[0], item[1], item[2] or ""))
            else:
                raise ValueError(f"Bad menu option: {item!r}")
        self.positions = [i for i, e in enumerate(self.entries)
                          if isinstance(e, _Option)]
        if not self.positions:
            raise ValueError("Menu needs at least one option")
        self.pos = max(0, min(int(default_index), len(self.positions) - 1))
        self.done = False
        self.cancelled = False
        self.quit = False
        self.result = None

    @property
    def current(self) -> _Option:
        return self.entries[self.positions[self.pos]]

    def handle_key(self, token: str) -> None:
        count = len(self.positions)
        if token == "up":
            self.pos = (self.pos - 1) % count
        elif token == "down":
            self.pos = (self.pos + 1) % count
        elif token == "home":
            self.pos = 0
        elif token == "end":
            self.pos = count - 1
        elif token == "enter":
            self.result = self.current.value
            self.done = True
        elif token in ("left", "back"):
            if self.back:
                self.cancelled = True
                self.done = True
            else:
                self.quit = True
                self.done = True
        elif token == "quit":
            self.quit = True
            self.done = True

    def _block_height(self, entry: Section | _Option) -> int:
        if isinstance(entry, Section):
            return 1
        return 2 if entry.hint else 1

    def _window(self, cursor_block: int, body_height: int) -> tuple[int, int]:
        blocks = [self._block_height(e) for e in self.entries]
        start = end = cursor_block
        used = blocks[cursor_block]
        while True:
            grew = False
            if end + 1 < len(blocks) and used + blocks[end + 1] <= body_height:
                end += 1
                used += blocks[end]
                grew = True
            if start - 1 >= 0 and used + blocks[start - 1] <= body_height:
                start -= 1
                used += blocks[start - 1]
                grew = True
            if not grew:
                break
        return start, end

    def render(self, width: int = 80, height: int = 24, color: bool = False) -> list[str]:
        width = max(20, width)
        lines = [_header(self.title, width, color)]
        if self.subtitle:
            for part in _wrap(self.subtitle, width - 2)[:2]:
                lines.append(_style("  " + part, "2", color))
        lines.append("")

        if self.footer:
            keys = self.footer
        elif self.back:
            keys = "↑/↓ move   Enter open   ←/Esc back   q quit"
        else:
            keys = "↑/↓ move   Enter open   q quit"
        footer = ["", _style(_fit(" " + keys, width), "7", color)]

        # Reserve two body lines for the "more above/below" hints.
        body_height = max(3, height - len(lines) - len(footer) - 2)
        cursor_block = self.positions[self.pos]
        start, end = self._window(cursor_block, body_height)

        body: list[str] = []
        if start > 0:
            body.append(_style("  ↑ more above", "2", color))
        for index in range(start, end + 1):
            entry = self.entries[index]
            if isinstance(entry, Section):
                body.append(_style("  " + entry.title.upper(), "1;36", color))
                continue
            selected = index == cursor_block
            prefix = "  ❯ " if selected else "    "
            label = _clip(prefix + entry.label, width)
            if selected:
                body.append(_style(_fit(label, width), "7", color))
            else:
                body.append(label)
            if entry.hint:
                body.append(_style(_clip("      " + entry.hint, width), "2", color))
        if end + 1 < len(self.entries):
            body.append(_style("  ↓ more below", "2", color))

        return lines + body + footer


# ------------------------------------------------------------------ text view

class TextView:
    """Scrollable read-only text screen used for command output and messages."""

    def __init__(self, title: str, text: str = "", subtitle: str | None = None,
                 any_key: bool = False, footer: str | None = None):
        self.title = title
        self.text = text
        self.subtitle = subtitle
        self.any_key = any_key
        self.footer = footer
        self.offset = 0
        self.done = False
        self.quit = False

    def handle_key(self, token: str) -> None:
        if token == "quit":
            self.quit = True
            self.done = True
        elif self.any_key:
            self.done = True
        elif token == "up":
            self.offset = max(0, self.offset - 1)
        elif token == "down":
            self.offset += 1
        elif token == "pageup":
            self.offset = max(0, self.offset - 10)
        elif token == "pagedown":
            self.offset += 10
        elif token == "home":
            self.offset = 0
        elif token == "end":
            self.offset = 10 ** 9
        elif token in ("left", "back", "enter"):
            self.done = True

    def render(self, width: int = 80, height: int = 24, color: bool = False) -> list[str]:
        width = max(20, width)
        lines = [_header(self.title, width, color)]
        if self.subtitle:
            for part in _wrap(self.subtitle, width - 2)[:2]:
                lines.append(_style("  " + part, "2", color))
        lines.append("")

        content = _wrap(self.text, width - 4)
        body_height = max(3, height - len(lines) - 3)
        max_offset = max(0, len(content) - body_height)
        self.offset = min(max(0, self.offset), max_offset)
        visible = content[self.offset:self.offset + body_height]
        body = ["    " + line for line in visible]

        if self.footer:
            keys = self.footer
        elif self.any_key:
            keys = "Press any key to go back   ·   q quits"
        elif len(content) > body_height:
            last = min(len(content), self.offset + body_height)
            keys = (f"{self.offset + 1}–{last}/{len(content)}   ·   "
                    "↑/↓ scroll   PgUp/PgDn page   ←/Esc back   q quit")
        else:
            keys = "←/Esc back   q quit"
        footer = ["", _style(_fit(" " + keys, width), "7", color)]
        return lines + body + footer


# ------------------------------------------------------------------ app

class App:
    """A small alternate-screen application session.

    The session is entered once; nested menus reuse it, so navigating back
    never tears the screen down.  ``run_live`` suspends it for commands that
    need real streaming output or typed input.
    """

    def __init__(self, out=None, fd: int | None = None):
        self.out = out or sys.stdout
        self.fd = fd if fd is not None else sys.stdin.fileno()
        self.color = color_enabled(self.out)
        self._saved_attrs = None
        self._active = False
        self._memo: dict[str, int] = {}

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.stop()
        return False

    # -- terminal lifecycle ------------------------------------------------

    @staticmethod
    def _termios():
        import termios
        import tty

        return termios, tty

    def start(self) -> None:
        if self._active:
            return
        if self._saved_attrs is None:
            termios, _tty = self._termios()
            self._saved_attrs = termios.tcgetattr(self.fd)
        self._enter()

    def _enter(self) -> None:
        _termios, tty = self._termios()
        tty.setcbreak(self.fd)
        # Alternate screen + clear + hide cursor.
        self.out.write("\033[?1049h\033[H\033[2J\033[?25l")
        self.out.flush()
        self._active = True

    def suspend(self) -> None:
        """Hand the terminal back for normal output / interactive input."""
        if not self._active:
            return
        termios, _tty = self._termios()
        self.out.write("\033[?25h\033[?1049l\033[H\033[2J")
        self.out.flush()
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved_attrs)
        self._active = False

    def resume(self) -> None:
        if self._active:
            return
        self._enter()

    def stop(self) -> None:
        if self._active:
            self.suspend()

    # -- drawing -----------------------------------------------------------

    def size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.fd)
            columns, lines = size.columns, size.lines
        except OSError:
            size = shutil.get_terminal_size()
            columns, lines = size.columns, size.lines
        if columns <= 0 or lines <= 0:  # some PTYs report 0×0
            columns, lines = 80, 24
        return max(20, columns), max(10, lines)

    def draw(self, lines: list[str]) -> None:
        self.out.write("\033[H\033[2J")
        self.out.write("\n".join(lines))
        self.out.write("\n")
        self.out.flush()

    def _run_screen(self, screen):
        while not screen.done:
            width, height = self.size()
            self.draw(screen.render(width, height, self.color))
            screen.handle_key(read_key(self.fd))
        if screen.quit:
            raise QuitApp
        return screen.result if hasattr(screen, "result") else None

    # -- screens -----------------------------------------------------------

    def choose(self, title: str, options: list, default_index: int = 0,
               subtitle: str | None = None, back: bool = True,
               footer: str | None = None, remember: bool = True):
        menu = Menu(title, options, default_index=default_index,
                    subtitle=subtitle, back=back, footer=footer)
        if remember and title in self._memo:
            menu.pos = min(self._memo[title], len(menu.positions) - 1)
        self._run_screen(menu)
        if remember:
            self._memo[title] = menu.pos
        return BACK if menu.cancelled else menu.result

    def textview(self, title: str, text: str, subtitle: str | None = None,
                 footer: str | None = None) -> None:
        view = TextView(title, text, subtitle=subtitle, footer=footer)
        self._run_screen(view)

    def message(self, title: str, lines: list[str], subtitle: str | None = None) -> None:
        view = TextView(title, "\n".join(lines), subtitle=subtitle,
                        any_key=True, footer="Press any key to go back   ·   q quits")
        self._run_screen(view)

    def confirm(self, title: str, question: str, default: bool = True) -> bool:
        result = self.choose(
            title,
            [(True, "Yes"), (False, "No")],
            default_index=0 if default else 1,
            subtitle=question,
            footer="↑/↓ choose   Enter confirm   ←/Esc cancel   q quit",
            remember=False,
        )
        return result

    # -- handing the terminal back to a command ---------------------------

    def pause(self, text: str = "Press any key to return to the menu…") -> None:
        """Wait for one keypress in the normal (suspended) screen."""
        if self._active:
            self.message("Done", [text])
            return
        termios, tty = self._termios()
        saved = termios.tcgetattr(self.fd)
        try:
            tty.setcbreak(self.fd)
            self.out.write("\n" + text)
            self.out.flush()
            try:
                read_key(self.fd)
            except KeyboardInterrupt:
                pass
        finally:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)
            self.out.write("\n")
            self.out.flush()

    def run_live(self, fn, *args,
                 pause_text: str = "Press any key to return to the menu…",
                 intro: str | None = None, **kwargs):
        """Run an interactive/streaming command outside the alternate screen."""
        self.suspend()
        if intro:
            self.out.write(intro + "\n\n")
            self.out.flush()
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            message = exception_text(exc)
            if message == "Cancelled.":
                self.pause("Cancelled — press any key to return…")
            else:
                self.pause(f"✗ {message}  ·  press any key to return…")
            self.resume()
            raise
        self.pause(pause_text)
        self.resume()
        return result
