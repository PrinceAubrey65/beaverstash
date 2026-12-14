"""Unit tests — no MySQL server, network, Gmail or Drive required.

Run: .venv/bin/python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beaverstash.backup import create_zip, estimate_project, run_project_backup
from beaverstash.config import Settings
from beaverstash.mailer import build_backup_body, parse_recipients
from beaverstash.picker import (
    ArrowKeyPicker,
    ArrowMenu,
    choose,
    list_subdirs,
    parse_key_bytes,
    pick_folders,
    validate_relative,
)
from beaverstash.ui import BACK, Menu, Section, TextView
from beaverstash.utils import human_size, rotate_backups, slugify, split_file


class TestUtils(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("My Shop Site!"), "my-shop-site")
        self.assertEqual(slugify("  ACME__Store  "), "acme-store")
        self.assertEqual(slugify("!!!"), "project")

    def test_human_size(self):
        self.assertEqual(human_size(512), "512 B")
        self.assertEqual(human_size(1536), "1.5 KB")
        self.assertEqual(human_size(5 * 1024 * 1024), "5.0 MB")

    def test_split_and_reassemble(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "big.zip"
            data = os.urandom(250_000)
            src.write_bytes(data)
            parts = split_file(src, 100_000, Path(td) / "parts")
            self.assertEqual(len(parts), 3)
            self.assertTrue(parts[0].name.endswith(".001"))
            rejoined = b"".join(p.read_bytes() for p in parts)
            self.assertEqual(rejoined, data)

    def test_rotate_keeps_last_three(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for i in range(5):
                p = d / f"proj_2026-01-0{i+1}_000000.zip"
                p.write_bytes(b"x")
                os.utime(p, (1_700_000_000 + i * 100, 1_700_000_000 + i * 100))
            deleted = rotate_backups(d, keep=3)
            remaining = sorted(p.name for p in d.glob("*.zip"))
            self.assertEqual(len(deleted), 2)
            self.assertEqual(remaining, [
                "proj_2026-01-03_000000.zip",
                "proj_2026-01-04_000000.zip",
                "proj_2026-01-05_000000.zip",
            ])


class TestPickerHelpers(unittest.TestCase):
    def test_list_subdirs_excludes_noise(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "media").mkdir()
            (root / ".git").mkdir()
            (root / "backups").mkdir()
            (root / "file.txt").write_text("hi")
            names = [p.name for p in list_subdirs(root)]
            self.assertEqual(names, ["media"])

    def test_validate_relative_rejects_escape(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                validate_relative(Path(td), "../outside")
            ok = validate_relative(Path(td), "media")
            self.assertTrue(str(ok).endswith("media"))

    def test_parse_key_bytes(self):
        self.assertEqual(parse_key_bytes(b"\x1b[A"), "up")
        self.assertEqual(parse_key_bytes(b"\x1b[B"), "down")
        self.assertEqual(parse_key_bytes(b"\x1b[C"), "right")
        self.assertEqual(parse_key_bytes(b"\x1b[D"), "left")
        self.assertEqual(parse_key_bytes(b"\x1bOA"), "up")  # application-mode arrows
        self.assertEqual(parse_key_bytes(b"\r"), "enter")
        self.assertEqual(parse_key_bytes(b"\n"), "enter")
        self.assertEqual(parse_key_bytes(b" "), "enter")
        self.assertEqual(parse_key_bytes(b"d"), "done")
        self.assertEqual(parse_key_bytes(b"q"), "quit")
        self.assertIsNone(parse_key_bytes(b"z"))

    def test_read_key_reads_whole_escape_sequences(self):
        import os

        from beaverstash.picker import read_key

        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b"\x1b[6~")
            self.assertEqual(read_key(read_fd), "pagedown")
            os.write(write_fd, b"\x1b[A")
            self.assertEqual(read_key(read_fd), "up")
            os.write(write_fd, b"\x1b")
            self.assertEqual(read_key(read_fd), "back")  # lone Escape
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_arrow_picker_navigation_and_selection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "media" / "2024").mkdir(parents=True)
            (root / "media" / "2025").mkdir()
            (root / "uploads").mkdir()
            picker = ArrowKeyPicker(root)
            # entries sorted: media, uploads ; cursor starts on media
            picker.handle_key("down")
            self.assertEqual(picker.highlighted().name, "uploads")
            picker.handle_key("up")
            picker.handle_key("enter")  # select media
            self.assertEqual(picker.selected, {"media"})
            picker.handle_key("enter")  # toggle off again
            self.assertEqual(picker.selected, set())
            picker.handle_key("enter")  # select media again
            picker.handle_key("right")  # drill into media
            self.assertEqual(picker.current, root / "media")
            picker.handle_key("down")   # highlight 2025
            picker.handle_key("enter")  # select media/2025
            self.assertEqual(picker.selected, {"media", "media/2025"})
            picker.handle_key("left")   # back to root
            self.assertEqual(picker.current, root)
            rendered = picker.render()
            self.assertIn("[x] media/", rendered)
            self.assertIn("Enter select", rendered)
            picker.handle_key("done")
            self.assertTrue(picker.done)
            self.assertFalse(picker.cancelled)

    def test_arrow_picker_quit_and_clamping(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "only").mkdir()
            picker = ArrowKeyPicker(root)
            picker.handle_key("up")     # clamp at top
            self.assertEqual(picker.cursor, 0)
            picker.handle_key("down")   # clamp at bottom
            self.assertEqual(picker.cursor, 0)
            picker.handle_key("back")   # already at root: stays
            self.assertEqual(picker.current, root)
            picker.handle_key("quit")
            self.assertTrue(picker.cancelled)

    def test_pick_folders_falls_back_to_numbered_when_not_tty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "media").mkdir()
            answers = iter(["x1", "d"])
            result = pick_folders(root, input_fn=lambda prompt="": next(answers),
                                  print_fn=lambda *a, **k: None)
            self.assertEqual(result, ["media"])

    def test_arrow_menu_navigation_wraps_and_selects(self):
        menu = ArrowMenu("Delivery method:", [("local", "Local"), ("email", "Email"), ("both", "Both")])
        menu.handle_key("down")
        menu.handle_key("down")
        menu.handle_key("down")  # wraps back to first
        self.assertEqual(menu.cursor, 0)
        menu.handle_key("up")    # wraps to last
        self.assertEqual(menu.cursor, 2)
        menu.handle_key("enter")
        self.assertTrue(menu.done)
        self.assertEqual(menu.result, "both")

    def test_arrow_menu_quit_cancels(self):
        menu = ArrowMenu("Pick:", [("a", "A")])
        menu.handle_key("quit")
        self.assertTrue(menu.cancelled)
        self.assertTrue(menu.done)

    def test_arrow_menu_long_list_windows_render(self):
        options = [(f"db{i}", f"db{i}") for i in range(40)]
        menu = ArrowMenu("Databases:", options, default_index=25)
        rendered = menu.render()
        self.assertIn("db25", rendered)          # cursor visible in window
        self.assertIn("↑ more above", rendered)
        self.assertIn("↓ more below", rendered)
        self.assertLessEqual(rendered.count("db"), 20)  # windowed, not all 40

    def test_choose_numbered_fallback_blank_and_number(self):
        answers = iter(["", "2"])
        printed = []
        fake_in = lambda prompt="": next(answers)  # noqa: E731
        # blank -> default (first option)
        v1 = choose("Pick:", [("a", "Alpha"), ("b", "Beta")], default_index=0,
                    input_fn=fake_in, print_fn=printed.append)
        self.assertEqual(v1, "a")
        v2 = choose("Pick:", [("a", "Alpha"), ("b", "Beta")], default_index=0,
                    input_fn=fake_in, print_fn=printed.append)
        self.assertEqual(v2, "b")

    def test_choose_numbered_zero_based(self):
        answers = iter(["0"])
        v = choose("DB:", [(None, "(none)"), ("shopdb", "shopdb")],
                   input_fn=lambda prompt="": next(answers),
                   print_fn=lambda *a, **k: None, numbering_start=0)
        self.assertIsNone(v)

    def test_ask_yes_no_numbered_fallback_preserves_yn(self):
        from beaverstash.wizard import _ask_yes_no

        answers = iter(["", "n", "y"])
        fake_in = lambda prompt="": next(answers)  # noqa: E731
        self.assertTrue(_ask_yes_no("Sure?", default=True, input_fn=fake_in,
                                    print_fn=lambda *a, **k: None))
        self.assertFalse(_ask_yes_no("Sure?", default=True, input_fn=fake_in,
                                     print_fn=lambda *a, **k: None))
        self.assertTrue(_ask_yes_no("Sure?", default=False, input_fn=fake_in,
                                    print_fn=lambda *a, **k: None))


class TestWizardDeliveryQuestions(unittest.TestCase):
    def test_drive_only_mode_does_not_ask_split_size(self):
        from beaverstash.wizard import _ask_delivery

        settings = Settings(default_split_size_mb=20)
        # answers: delivery=3 (Drive), drive folder name. No split-size answer exists.
        answers = iter(["3", "MyDriveFolder"])
        out = _ask_delivery(
            settings, "Demo", current={"split_size_mb": 7},
            input_fn=lambda prompt="": next(answers),
            print_fn=lambda *a, **k: None,
        )
        self.assertEqual(out["delivery_mode"], "drive")
        self.assertEqual(out["drive_folder_name"], "MyDriveFolder")
        self.assertEqual(out["split_size_mb"], 7)  # retained, not asked
        with self.assertRaises(StopIteration):     # exactly 2 answers consumed
            next(answers)

    def test_email_mode_asks_split_size(self):
        from beaverstash.wizard import _ask_delivery

        settings = Settings(default_split_size_mb=20)
        # answers: delivery=2 (Email), recipients, split size
        answers = iter(["2", "owner@example.com", "9"])
        out = _ask_delivery(
            settings, "Demo", current={},
            input_fn=lambda prompt="": next(answers),
            print_fn=lambda *a, **k: None,
        )
        self.assertEqual(out["delivery_mode"], "email")
        self.assertEqual(out["email_to"], "owner@example.com")
        self.assertEqual(out["split_size_mb"], 9)


class TestHelpCommands(unittest.TestCase):
    def _run_main_capture(self, argv):
        import contextlib
        import io

        import backup as cli

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_help_command_shows_all_commands(self):
        code, out = self._run_main_capture(["help"])
        self.assertEqual(code, 0)
        for name in ("init-db", "migrate", "add-project", "run", "retry-delivery",
                     "doctor", "help"):
            self.assertIn(name, out)
        self.assertIn("GETTING STARTED", out)
        self.assertIn("python backup.py run --all", out)

    def test_help_topic_shows_command_detail(self):
        code, out = self._run_main_capture(["help", "run"])
        self.assertEqual(code, 0)
        self.assertIn("--dry-run", out)
        self.assertIn("--all", out)
        self.assertIn("examples:", out)

    def test_dashdash_help_matches_help_command(self):
        code, out = self._run_main_capture(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Beaverstash", out)
        self.assertIn("retry-delivery", out)

    def test_main_help_teaches_per_command_help(self):
        code, out = self._run_main_capture(["help"])
        self.assertEqual(code, 0)
        self.assertIn("HELP & OPTIONS", out)
        self.assertIn("python backup.py help <command>", out)
        self.assertIn("python backup.py help migrate", out)

    def test_every_command_has_a_full_help_page(self):
        import backup as cli

        for name in cli.COMMAND_NAMES:
            code, out = self._run_main_capture(["help", name])
            self.assertEqual(code, 0, f"help {name} failed")
            self.assertIn("usage:", out)
            self.assertIn("example", out.lower())

    def test_help_unknown_topic_errors(self):
        code, _out = self._run_main_capture(["help", "bogus"])
        self.assertEqual(code, 2)

    def test_no_args_non_tty_prints_help_exit2(self):
        code, out = self._run_main_capture([])
        self.assertEqual(code, 2)
        self.assertIn("Beaverstash", out)
        self.assertIn("INTERACTIVE MODE", out)


class _FakeApp:
    """Minimal stand-in for beaverstash.ui.App used by menu-flow tests."""

    def __init__(self, choices):
        self.choices = iter(choices)
        self.calls = []
        self.screens = []
        self.confirms = []
        self.live = []

    def choose(self, title, options, **kwargs):
        self.calls.append({"title": title, "options": list(options), **kwargs})
        value = next(self.choices)
        return value

    def confirm(self, title, question, default=True):
        self.confirms.append({"title": title, "question": question, "default": default})
        return next(self.choices)

    def textview(self, title, text, subtitle=None, footer=None):
        self.screens.append({"title": title, "text": text})

    def message(self, title, lines, subtitle=None):
        self.screens.append({"title": title, "text": "\n".join(lines)})

    def run_live(self, fn, *args, **kwargs):
        kwargs.pop("pause_text", None)
        kwargs.pop("intro", None)
        self.live.append(fn)
        return fn(*args, **kwargs)


class TestInteractiveMenu(unittest.TestCase):
    PROJECTS = [
        {"name": "Demo Site", "path": "/var/www/html/demo",
         "delivery_mode": "email", "database_name": "demo_db", "enabled": 1},
        {"name": "Blog", "path": "/var/www/html/blog",
         "delivery_mode": "local", "database_name": None, "enabled": 0},
    ]

    def _settings(self):
        return mock.MagicMock()

    def test_list_projects_opens_a_text_screen(self):
        import backup as cli

        app = _FakeApp(["list", "exit"])
        with mock.patch.object(cli, "cmd_list_projects") as list_cmd:
            list_cmd.side_effect = lambda args: print("- Demo Site\n    path: /var/www/html/demo")
            cli._interactive_loop(app)
        self.assertEqual(len(app.screens), 1)
        self.assertIn("Demo Site", app.screens[0]["text"])
        self.assertEqual(app.screens[0]["title"], "Projects")

    def test_edit_chooses_from_a_project_list(self):
        import backup as cli

        app = _FakeApp(["edit", "Demo Site", BACK, "exit"])
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=self.PROJECTS), \
                mock.patch.object(cli, "cmd_edit_project") as edit_cmd:
            cli._interactive_loop(app)
        edit_cmd.assert_called_once()
        self.assertEqual(edit_cmd.call_args.args[0].name, "Demo Site")
        project_menu = app.calls[1]
        self.assertEqual(project_menu["title"], "Edit a project")
        labels = [o[1] for o in project_menu["options"] if not isinstance(o, str)]
        self.assertIn("Demo Site", labels)
        self.assertIn("Blog", labels)

    def test_edit_back_returns_to_the_main_menu(self):
        import backup as cli

        app = _FakeApp(["edit", BACK, "exit"])
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=self.PROJECTS), \
                mock.patch.object(cli, "cmd_edit_project") as edit_cmd:
            cli._interactive_loop(app)
        edit_cmd.assert_not_called()
        self.assertEqual(app.calls[-1]["title"], "What would you like to do?")

    def test_edit_cancel_returns_to_the_project_list(self):
        import backup as cli

        app = _FakeApp(["edit", "Demo Site", BACK, "exit"])
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=self.PROJECTS), \
                mock.patch.object(cli, "cmd_edit_project", side_effect=SystemExit(1)):
            cli._interactive_loop(app)
        # calls: main, project list, project list again (after cancel), main
        self.assertEqual(app.calls[2]["title"], "Edit a project")
        self.assertEqual(app.calls[-1]["title"], "What would you like to do?")

    def test_delete_chooses_a_project_then_confirms(self):
        import backup as cli

        app = _FakeApp(["delete", "Blog", True, BACK, "exit"])
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=self.PROJECTS), \
                mock.patch.object(cli, "cmd_delete_project") as delete_cmd:
            delete_cmd.return_value = 0
            delete_cmd.side_effect = lambda args: print(f"deleted {args.name}")
            cli._interactive_loop(app)
        delete_cmd.assert_called_once()
        self.assertEqual(delete_cmd.call_args.args[0].name, "Blog")
        self.assertFalse(app.confirms[0]["default"])  # deletion defaults to "No"
        self.assertTrue(any("deleted Blog" in s["text"] for s in app.screens))

    def test_retry_lists_only_projects_with_incomplete_delivery(self):
        import backup as cli

        app = _FakeApp(["retry", "Blog", "exit"])
        runs = [None, {"id": 7, "started_at": "2026-12-13 02:00", "status": "partial"}]
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=self.PROJECTS), \
                mock.patch.object(cli.meta_db, "get_retryable_run", side_effect=runs), \
                mock.patch.object(cli, "cmd_retry_delivery") as retry_cmd:
            cli._interactive_loop(app)
        retry_cmd.assert_called_once()
        self.assertEqual(retry_cmd.call_args.args[0].project, "Blog")
        retry_menu = app.calls[1]
        values = [o[0] for o in retry_menu["options"]]
        self.assertEqual(values, ["Blog"])
        self.assertIn("run #7", retry_menu["options"][0][2])

    def test_run_one_project_passes_the_selected_name(self):
        import backup as cli

        enabled = [p for p in self.PROJECTS if p["enabled"]]
        app = _FakeApp(["run-one", "Demo Site", "exit"])
        with mock.patch.object(cli, "load_settings", return_value=self._settings()), \
                mock.patch.object(cli.meta_db, "list_projects", return_value=enabled), \
                mock.patch.object(cli, "cmd_run") as run_cmd:
            cli._interactive_loop(app)
        run_cmd.assert_called_once()
        args = run_cmd.call_args.args[0]
        self.assertFalse(args.all)
        self.assertEqual(args.project, "Demo Site")
        self.assertFalse(args.dry_run)

    def test_cancelled_wizard_returns_to_menu(self):
        import backup as cli

        app = _FakeApp(["add", "exit"])
        with mock.patch.object(cli, "cmd_add_project", side_effect=SystemExit(1)):
            cli._interactive_loop(app)
        self.assertEqual(app.calls[-1]["title"], "What would you like to do?")

    def test_command_error_is_shown_and_loop_continues(self):
        import backup as cli

        app = _FakeApp(["doctor", "exit"])
        with mock.patch.object(cli, "cmd_doctor", side_effect=RuntimeError("database unavailable")):
            cli._interactive_loop(app)
        self.assertTrue(any("database unavailable" in s["text"] for s in app.screens))
        self.assertEqual(app.calls[-1]["title"], "What would you like to do?")

    def test_main_menu_has_sections_and_exit(self):
        import backup as cli

        sections = [o.title for o in cli._MAIN_MENU if isinstance(o, Section)]
        values = [o[0] for o in cli._MAIN_MENU if not isinstance(o, Section)]
        self.assertEqual(sections, ["PROJECTS", "BACKUPS & DELIVERY", "SYSTEM"])
        self.assertIn("edit", values)
        self.assertIn("exit", values)


class TestUIScreens(unittest.TestCase):
    def test_menu_skips_sections_and_wraps(self):
        menu = Menu("Pick", [Section("ONE"), ("a", "Alpha"), ("b", "Beta"),
                             Section("TWO"), ("c", "Charlie")])
        self.assertEqual(menu.current.value, "a")
        menu.handle_key("up")
        self.assertEqual(menu.current.value, "c")  # wraps past sections
        menu.handle_key("down")
        self.assertEqual(menu.current.value, "a")
        menu.handle_key("end")
        self.assertEqual(menu.current.value, "c")
        menu.handle_key("home")
        menu.handle_key("enter")
        self.assertTrue(menu.done)
        self.assertEqual(menu.result, "a")

    def test_menu_left_backs_out_and_q_quits(self):
        menu = Menu("Pick", [("a", "Alpha")])
        menu.handle_key("left")
        self.assertTrue(menu.cancelled)
        self.assertFalse(menu.quit)

        root = Menu("Root", [("a", "Alpha")], back=False)
        root.handle_key("back")
        self.assertTrue(root.quit)
        self.assertFalse(root.cancelled)

        other = Menu("Pick", [("a", "Alpha")])
        other.handle_key("quit")
        self.assertTrue(other.quit)

    def test_app_remembers_menu_position_when_returning(self):
        import io

        import beaverstash.ui as ui

        app = ui.App(out=io.StringIO(), fd=0)
        app.draw = lambda lines: None
        app.size = lambda: (80, 24)
        options = [("a", "Alpha"), ("b", "Beta")]
        with mock.patch.object(ui, "read_key", side_effect=["down", "enter", "enter"]):
            first = app.choose("Pick", options)
            second = app.choose("Pick", options)
        self.assertEqual(first, "b")
        self.assertEqual(second, "b")  # cursor was remembered

    def test_menu_render_has_sections_hints_and_footer(self):
        menu = Menu("Choose", [
            Section("PROJECTS"),
            ("demo", "Demo", "/var/www/html/demo · email"),
            ("blog", "Blog", "/var/www/html/blog · local"),
        ])
        rendered = "\n".join(menu.render(70, 24, color=False))
        self.assertIn("Beaverstash", rendered)
        self.assertIn("PROJECTS", rendered)
        self.assertIn("❯ Demo", rendered)
        self.assertIn("/var/www/html/demo · email", rendered)
        self.assertIn("←/Esc back", rendered)

    def test_menu_long_list_windows_around_cursor(self):
        options = [(f"p{i}", f"Project {i}") for i in range(40)]
        menu = Menu("Projects", options, default_index=25)
        rendered = "\n".join(menu.render(70, 16, color=False))
        self.assertIn("Project 25", rendered)
        self.assertIn("↑ more above", rendered)
        self.assertIn("↓ more below", rendered)
        self.assertNotIn("Project 0", rendered)
        self.assertNotIn("Project 39", rendered)

    def test_text_view_scrolls_and_clamps(self):
        view = TextView("Runs", "\n".join(f"line {i}" for i in range(100)))
        view.handle_key("down")
        self.assertEqual(view.offset, 1)
        view.handle_key("pageup")
        self.assertEqual(view.offset, 0)
        view.handle_key("pagedown")
        self.assertEqual(view.offset, 10)
        view.handle_key("end")
        rendered = "\n".join(view.render(70, 16, color=False))
        self.assertIn("line 99", rendered)
        self.assertIn("←/Esc back", rendered)
        view.handle_key("left")
        self.assertTrue(view.done)

    def test_message_any_key_closes_but_q_quits(self):
        view = TextView("Done", "Saved.", any_key=True)
        view.handle_key("unknown")
        self.assertTrue(view.done)

        view = TextView("Done", "Saved.", any_key=True)
        view.handle_key("quit")
        self.assertTrue(view.quit)

    def test_extended_keys_parse(self):
        self.assertEqual(parse_key_bytes(b"\x1b[5~"), "pageup")
        self.assertEqual(parse_key_bytes(b"\x1b[6~"), "pagedown")
        self.assertEqual(parse_key_bytes(b"\x1b[H"), "home")
        self.assertEqual(parse_key_bytes(b"\x1b[F"), "end")


class TestZipCreation(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.project_path = self.root / "site"
        (self.project_path / "media" / "img").mkdir(parents=True)
        (self.project_path / "media" / "a.jpg").write_bytes(b"\xff\xd8fake-jpeg")
        (self.project_path / "media" / "img" / "b.png").write_bytes(b"\x89PNGfake")
        (self.project_path / "robots.txt").write_text("User-agent: *")
        self.backups_root = self.root / "backups"
        self.project = {
            "name": "Demo Site", "slug": "demo-site",
            "path": str(self.project_path), "folders": ["media"],
            "database_name": "demo_db",
        }

    def tearDown(self):
        self.td.cleanup()

    def test_create_zip_contents_and_manifest(self):
        dump = self.root / "database.sql"
        dump.write_text("-- fake dump\nCREATE TABLE t (id INT);\n")
        zip_path = self.backups_root / "demo-site" / "demo-site_2026-01-01_020000.zip"
        manifest = create_zip(self.project, dump, zip_path, self.backups_root,
                              datetime(2026, 1, 1, 2, 0, 0), "test-host")
        self.assertTrue(zip_path.exists())
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            self.assertIn("media/a.jpg", names)
            self.assertIn("media/img/b.png", names)
            self.assertIn("database.sql", names)
            self.assertIn("manifest.json", names)
            m = json.loads(zf.read("manifest.json"))
        self.assertEqual(m["project"], "Demo Site")
        self.assertEqual(m["database"], "demo_db")
        self.assertEqual(manifest["folders"][0]["file_count"], 2)

    def test_estimate_sizes(self):
        est = estimate_project(self.project, self.backups_root)
        self.assertGreater(est["total_bytes"], 0)
        self.assertEqual(est["warnings"], [])


class TestRunOrchestration(unittest.TestCase):
    """run_project_backup with injected mailer/drive + no DB (record failures
    are warnings, backup itself must still succeed) and no project database."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.project_path = self.root / "site"
        (self.project_path / "media").mkdir(parents=True)
        (self.project_path / "media" / "a.jpg").write_bytes(b"jpegdata" * 100)
        self.settings = Settings(
            backups_root=self.root / "backups",
            db_password="unused-in-this-test",
            server_label="test-server",
        )
        self.project = {
            "id": None, "name": "Demo", "slug": "demo",
            "path": str(self.project_path), "folders": ["media"],
            "database_name": None, "delivery_mode": "both",
            "email_to": "owner@example.com", "drive_folder_name": "Demo",
            "split_size_mb": 20, "keep_last_n": 3,
        }

    def tearDown(self):
        self.td.cleanup()

    def test_dry_run_does_not_create_zip(self):
        result = run_project_backup(self.settings, self.project, dry_run=True)
        self.assertEqual(result["status"], "dry-run")
        self.assertGreater(result["estimate"]["total_bytes"], 0)
        zips = list((self.root / "backups").rglob("*.zip")) if (self.root / "backups").exists() else []
        self.assertEqual(zips, [])

    def test_full_run_with_fake_delivery(self):
        sent = {}

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            sent["to"] = to_addrs
            sent["subject"] = subject
            sent["body"] = body
            sent["html"] = kwargs.get("html_body")
            sent["attachments"] = [Path(p).name for p in (attachment_paths or [])]

        def fake_drive(zip_path):
            return {"id": "drive-123", "webViewLink": "https://drive.example/file/123", "folder_id": "fld1"}

        result = run_project_backup(
            self.settings, self.project,
            mailer_fn=fake_mailer, drive_fn=fake_drive,
        )
        self.assertEqual(result["status"], "success", result.get("error_message"))
        self.assertTrue(Path(result["zip_path"]).exists())
        self.assertEqual(result["drive_file_id"], "drive-123")
        self.assertTrue(result["email_sent"])
        self.assertEqual(sent["to"], ["owner@example.com"])
        self.assertTrue(sent["attachments"][0].endswith(".zip"))
        self.assertIn("Google Drive:", sent["body"])
        self.assertIsNotNone(sent["html"])
        self.assertIn("Google Drive", sent["html"])

    def test_drive_only_sends_success_notification(self):
        calls = []

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            calls.append({"to": to_addrs, "subject": subject, "body": body,
                          "html": kwargs.get("html_body"),
                          "attachments": attachment_paths})

        def fake_drive(zip_path):
            return {"id": "drive-9", "webViewLink": "https://drive.example/f/9"}

        project = dict(self.project, delivery_mode="drive", email_to="ops@example.com")
        result = run_project_backup(self.settings, project,
                                    mailer_fn=fake_mailer, drive_fn=fake_drive)
        self.assertEqual(result["status"], "success", result.get("error_message"))
        self.assertEqual(len(calls), 1)
        self.assertIn("[success]", calls[0]["subject"])
        self.assertIn("https://drive.example/f/9", calls[0]["body"])
        self.assertIsNotNone(calls[0]["html"])
        self.assertIsNone(calls[0]["attachments"])  # notification, not the backup email
        self.assertTrue(any("notification email sent" in n
                            for n in result["delivery_notes"]))

    def test_drive_only_failure_sends_failure_notification(self):
        calls = []

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            calls.append({"subject": subject, "body": body})

        def failing_drive(zip_path):
            raise RuntimeError("503 backend error")

        project = dict(self.project, delivery_mode="drive", email_to="ops@example.com")
        result = run_project_backup(self.settings, project,
                                    mailer_fn=fake_mailer, drive_fn=failing_drive)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(calls), 1)
        self.assertIn("[failed]", calls[0]["subject"])
        self.assertIn("503 backend error", calls[0]["body"])

    def test_both_mode_has_no_extra_drive_notification(self):
        calls = []

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            calls.append({"subject": subject,
                          "attachments": [Path(p).name for p in (attachment_paths or [])]})

        def fake_drive(zip_path):
            return {"id": "drive-9", "webViewLink": "https://drive.example/f/9"}

        result = run_project_backup(self.settings, self.project,  # delivery_mode 'both'
                                    mailer_fn=fake_mailer, drive_fn=fake_drive)
        self.assertEqual(result["status"], "success", result.get("error_message"))
        self.assertEqual(len(calls), 1)  # only the backup report email
        self.assertTrue(calls[0]["attachments"][0].endswith(".zip"))

    def test_emails_are_recorded_with_status_and_error(self):
        import beaverstash.backup as backup_mod

        logged, finished = {}, []
        orig_log = backup_mod.meta_db.log_email
        orig_finish = backup_mod.meta_db.finish_email_log

        def fake_log(settings, **fields):
            logged.update(fields)
            return 7

        def fake_finish(settings, log_id, status, error_message=None):
            finished.append((log_id, status, error_message))

        backup_mod.meta_db.log_email = fake_log
        backup_mod.meta_db.finish_email_log = fake_finish
        try:
            def good_mailer(*a, **k):
                pass

            def fake_drive(zip_path):
                return {"id": "drive-9", "webViewLink": "https://drive.example/f/9"}

            project = dict(self.project, delivery_mode="drive", email_to="ops@example.com")
            run_project_backup(self.settings, project,
                               mailer_fn=good_mailer, drive_fn=fake_drive)
            self.assertEqual(logged["kind"], "drive_notification")
            self.assertEqual(logged["project_name"], "Demo")
            self.assertIn("Google Drive", logged["subject"])
            self.assertIn("https://drive.example/f/9", logged["body"])
            self.assertIn("html_body", logged)
            self.assertEqual(finished[-1], (7, "success", None))

            def bad_mailer(*a, **k):
                raise RuntimeError("smtp down")

            finished.clear()
            result = run_project_backup(self.settings, project,
                                        mailer_fn=bad_mailer, drive_fn=fake_drive)
            self.assertEqual(finished[-1][1], "failed")
            self.assertIn("smtp down", finished[-1][2])
            self.assertTrue(any("notification email failed" in w
                                for w in result["warnings"]))
        finally:
            backup_mod.meta_db.log_email = orig_log
            backup_mod.meta_db.finish_email_log = orig_finish

    def _big_split_project(self):
        # ~2.5 MB of incompressible data with a 1 MB split threshold -> 3 parts
        (self.project_path / "media" / "big.bin").write_bytes(os.urandom(2_500_000))
        project = dict(self.project, delivery_mode="email", split_size_mb=1)
        return project

    def test_split_backup_sends_one_email_per_part(self):
        calls = []

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            # capture name+size now — split parts live in a temp dir deleted after sending
            calls.append({
                "subject": subject, "body": body,
                "message_id": kwargs.get("message_id"),
                "in_reply_to": kwargs.get("in_reply_to"),
                "references": kwargs.get("references") or [],
                "attachments": [(Path(p).name, Path(p).stat().st_size)
                                for p in (attachment_paths or [])],
            })

        result = run_project_backup(
            self.settings, self._big_split_project(), mailer_fn=fake_mailer,
        )
        self.assertEqual(result["status"], "success", result.get("error_message"))
        self.assertGreaterEqual(len(calls), 2)
        # exactly ONE attachment per email — never all parts in one message
        for call in calls:
            self.assertEqual(len(call["attachments"]), 1)
            att_name, att_size = call["attachments"][0]
            self.assertLessEqual(att_size, 1024 * 1024)
            self.assertTrue(att_name.endswith(tuple("1234567890")))
        for i, call in enumerate(calls, 1):
            self.assertIn(f"part {i} of {len(calls)}", call["body"])
        # threading: one conversation — part 1 is the root, later parts reply to it
        root_id = calls[0]["message_id"]
        self.assertTrue(root_id.startswith("<beaverstash-"))
        self.assertIsNone(calls[0]["in_reply_to"])
        self.assertFalse(calls[0]["subject"].startswith("Re:"))
        self.assertIn(f"{len(calls)} parts", calls[0]["subject"])
        for call in calls[1:]:
            self.assertTrue(call["subject"].startswith("Re: "))
            self.assertEqual(call["subject"], "Re: " + calls[0]["subject"])
            self.assertEqual(call["references"][0], root_id)
            self.assertIsNotNone(call["in_reply_to"])
        self.assertEqual(calls[1]["in_reply_to"], root_id)
        self.assertEqual(calls[2]["in_reply_to"], calls[1]["message_id"])
        self.assertIn(calls[1]["message_id"], calls[2]["references"])
        # reassembly instructions list every part
        self.assertIn(".002", calls[0]["body"])
        self.assertTrue(result["email_sent"])
        self.assertTrue(Path(result["zip_path"]).exists())  # full zip kept locally

    def test_split_backup_continues_after_one_part_fails(self):
        calls = {"n": 0}

        def flaky_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            calls["n"] += 1
            # part 2 fails on EVERY attempt (first pass + in-run retry round)
            if attachment_paths and Path(attachment_paths[0]).name.endswith(".002"):
                raise RuntimeError("552 simulated Gmail size error")

        result = run_project_backup(
            self.settings, self._big_split_project(), mailer_fn=flaky_mailer,
        )
        self.assertEqual(result["status"], "partial")
        # 3 parts first pass + 1 retry of part 2 only = 4 calls; parts 1 & 3 sent once
        self.assertEqual(calls["n"], 4)
        self.assertIn("Email part 2/", result["error_message"])
        self.assertFalse(result["email_sent"])
        self.assertEqual(result["email_parts_sent"], [1, 3])
        self.assertEqual(result["email_parts_failed"], [2])
        self.assertEqual(result["delivery_state"]["email"]["sent"], [1, 3])

    def test_retry_delivery_sends_only_failed_part_and_skips_drive(self):
        from beaverstash.backup import retry_delivery

        zip_path = self.root / "backups" / "demo" / "demo_2026-01-01_020000.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.write_bytes(os.urandom(2_500_000))
        part_names = [f"demo_2026-01-01_020000.zip.00{i}" for i in (1, 2, 3)]
        run = {
            "id": 42, "started_at": "2026-01-01T02:00:00",
            "zip_path": str(zip_path), "db_dump_size_bytes": 123,
            "drive_file_id": "drive-1", "drive_file_url": "https://drive.example/x",
            "email_sent": 0,
            "delivery_state": {
                "email": {
                    "mode": "split", "chunk_bytes": 1024 * 1024,
                    "sent": [1, 3], "failed": [2], "attempts": 2,
                    "thread_id": "<root@x>", "part_names": part_names,
                    "part_message_ids": {"1": "<root@x>", "3": "<p3@x>"},
                },
                "drive": {"complete": True, "attempted": True, "attempts": 1,
                          "file_id": "drive-1", "url": "https://drive.example/x"},
            },
        }
        project = dict(self.project, delivery_mode="both", split_size_mb=20)
        calls = []

        def good_mailer(settings, to_addrs, subject, body, attachment_paths=None, **kwargs):
            calls.append({"subject": subject,
                          "attachments": [Path(p).name for p in (attachment_paths or [])], **kwargs})

        drive_calls = {"n": 0}

        def drive_fn(p):
            drive_calls["n"] += 1
            raise AssertionError("Drive must be skipped — already complete")

        result = retry_delivery(self.settings, project, run,
                                mailer_fn=good_mailer, drive_fn=drive_fn)
        self.assertEqual(result["status"], "success", result.get("error_message"))
        self.assertEqual(drive_calls["n"], 0)
        self.assertEqual(len(calls), 1)  # ONLY the failed part was re-sent
        self.assertTrue(calls[0]["attachments"][0].endswith(".002"))
        # threaded into the ORIGINAL conversation
        self.assertEqual(calls[0]["references"][0], "<root@x>")
        self.assertEqual(calls[0]["in_reply_to"], "<root@x>")
        self.assertTrue(calls[0]["subject"].startswith("Re: "))
        self.assertEqual(result["email_parts_sent"], [1, 2, 3])
        self.assertEqual(result["delivery_state"]["email"]["failed"], [])


class TestMailerHelpers(unittest.TestCase):
    def test_parse_recipients(self):
        self.assertEqual(parse_recipients("a@x.com, b@y.com;c@z.com"),
                         ["a@x.com", "b@y.com", "c@z.com"])
        self.assertEqual(parse_recipients(None), [])
        self.assertEqual(parse_recipients("not-an-email"), [])

    def test_body_includes_split_instructions(self):
        settings = Settings(server_label="srv1")
        body = build_backup_body({
            "project_name": "Demo", "status": "success",
            "started_at": "2026-01-01T02:00:00", "finished_at": "2026-01-01T02:01:00",
            "project_path": "/var/www/html/demo", "folders": ["media"],
            "database_name": "demo_db", "zip_path": "/backups/demo/demo_2026-01-01_020000.zip",
            "zip_size_bytes": 30_000_000, "split_parts": ["demo_2026-01-01_020000.zip.001", "demo_2026-01-01_020000.zip.002"],
            "drive_file_url": "https://drive.example/x",
        }, settings)
        self.assertIn("cat demo_2026-01-01_020000.zip.001", body)
        self.assertIn("https://drive.example/x", body)

    def test_html_report_escapes_and_structures(self):
        from beaverstash.mailer import build_backup_html

        settings = Settings(server_label="srv1")
        doc = build_backup_html({
            "project_name": "<script>alert(1)</script>", "status": "partial",
            "started_at": "2026-01-01T02:00:00", "finished_at": "2026-01-01T02:01:30",
            "project_path": "/var/www/html/demo", "folders": ["media"],
            "database_name": "demo_db", "db_dump_size_bytes": 2048,
            "zip_path": "/backups/demo/demo_2026-01-01_020000.zip",
            "zip_size_bytes": 30_000_000,
            "split_parts": ["demo_2026-01-01_020000.zip.001", "demo_2026-01-01_020000.zip.002"],
            "drive_file_url": "https://drive.example/x",
            "email_parts_total": 2, "email_parts_sent": [1], "email_parts_failed": [2],
            "_part_index": 2, "_part_total": 2,
            "warnings": ["careful <b>now</b>"],
        }, settings)
        self.assertNotIn("<script>alert(1)</script>", doc)
        self.assertIn("&lt;script&gt;", doc)
        self.assertIn("Part 2 of 2", doc)
        self.assertIn("1m 30s", doc)  # duration
        self.assertIn('href="https://drive.example/x"', doc)
        self.assertIn("cat demo_2026-01-01_020000.zip.001", doc)
        self.assertIn("&lt;b&gt;now&lt;/b&gt;", doc)

    def test_drive_notification_success_and_failure(self):
        from beaverstash.mailer import build_drive_notification

        settings = Settings(server_label="srv1")
        result = {
            "project_name": "Demo <Shop>", "status": "success",
            "finished_at": "2026-01-01T02:01:00",
            "zip_path": "/backups/demo/demo_2026-01-01_020000.zip",
            "zip_size_bytes": 5 * 1024 * 1024,
            "drive_file_url": "https://drive.example/f/1",
            "delivery_notes": ["Uploaded to Google Drive."],
            "delivery_state": {"drive": {"complete": True, "attempts": 1}},
        }
        subject, body, doc = build_drive_notification(result, settings, True)
        self.assertIn("[success]", subject)
        self.assertIn("Demo <Shop>", subject)
        self.assertIn("https://drive.example/f/1", body)
        self.assertIn("Drive link", body)
        self.assertIn("&lt;Shop&gt;", doc)          # escaped
        self.assertNotIn("<Shop>", doc)
        self.assertIn('href="https://drive.example/f/1"', doc)
        self.assertIn("Open in Google Drive", doc)

        failed = {**result, "status": "partial",
                  "error_message": "Drive upload failed: 503 backend error"}
        subject, body, doc = build_drive_notification(failed, settings, False)
        self.assertIn("[failed]", subject)
        self.assertIn("503 backend error", body)
        self.assertIn("503 backend error", doc)
        self.assertIn("Upload error", doc)
        self.assertNotIn("Open in Google Drive", doc)

    def test_send_email_threading_headers_and_mime(self):
        import beaverstash.mailer as mailer_mod

        captured = {}

        class FakeSMTP:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self):
                pass

            def login(self, u, p):
                captured["login"] = (u, p)

            def send_message(self, msg):
                captured["msg"] = msg

        settings = Settings(gmail_address="me@gmail.com", gmail_app_password="apppw")
        original = mailer_mod.smtplib.SMTP
        mailer_mod.smtplib.SMTP = FakeSMTP
        try:
            with tempfile.TemporaryDirectory() as td:
                att = Path(td) / "part.002"
                att.write_bytes(b"hello")
                mailer_mod.send_email(
                    settings, ["owner@example.com"], "Re: [success] Beaverstash backup: Demo (x, 2 parts)",
                    "plain body", attachment_paths=[att], html_body="<p>html body</p>",
                    message_id="<p2@x>", in_reply_to="<p1@x>", references=["<p1@x>"],
                )
        finally:
            mailer_mod.smtplib.SMTP = original
        msg = captured["msg"]
        self.assertEqual(msg["Message-ID"], "<p2@x>")
        self.assertEqual(msg["In-Reply-To"], "<p1@x>")
        self.assertEqual(msg["References"], "<p1@x>")
        types = {part.get_content_type() for part in msg.walk()}
        self.assertIn("text/plain", types)
        self.assertIn("text/html", types)
        self.assertIn("application/octet-stream", types)


class _FakeMigrationCursor:
    """Minimal cursor double for the migration runner (no MySQL needed)."""

    def __init__(self, state: set[int], columns=("delivery_state",), miss_table=False):
        self.state = state
        self.columns = set(columns)
        self.miss_table = miss_table
        self.statements: list[tuple[str, tuple | None]] = []
        self._rows: list = []
        self._row = None

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        text = " ".join(sql.split()).lower()
        if "select version from schema_migrations" in text:
            if self.miss_table:
                self.miss_table = False
                import pymysql

                raise pymysql.err.ProgrammingError(1146, "table missing")
            self._rows = [{"version": v} for v in sorted(self.state)]
        elif "select get_lock" in text:
            self._row = {"ok": 1}
        elif "select release_lock" in text:
            self._row = None
        elif "select column_name from information_schema.columns" in text:
            self._rows = [{"COLUMN_NAME": c} for c in self.columns]
        elif "select version, name from schema_migrations" in text:
            self._rows = [{"version": v, "name": f"m{v}"} for v in sorted(self.state)]
        elif "insert into schema_migrations" in text:
            self.state.add(int(params[0]))
            self._row = None
        else:  # CREATE TABLE / ALTER / other
            self._rows = []
            self._row = None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeMigrationConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        pass


class TestMigrations(unittest.TestCase):
    def test_versions_are_ordered_and_unique(self):
        from beaverstash.migrations import MIGRATIONS

        versions = [m.version for m in MIGRATIONS]
        self.assertEqual(versions, list(range(1, len(versions) + 1)))
        self.assertTrue(all(m.name.strip() for m in MIGRATIONS))

    def test_baseline_creates_all_tables(self):
        from beaverstash.migrations import MIGRATIONS

        cur = _FakeMigrationCursor(set())
        MIGRATIONS[0].apply(cur, Settings(db_name="beaverstash"))
        sql = " ".join(s.lower() for s, _ in cur.statements)
        for table in ("projects", "project_folders", "backup_runs", "email_log"):
            self.assertIn(f"create table if not exists {table}", sql)

    def test_legacy_delivery_state_is_added_only_when_missing(self):
        from beaverstash.migrations import MIGRATIONS

        migration = next(m for m in MIGRATIONS if m.version == 2)
        cur = _FakeMigrationCursor(set(), columns=("id", "status"))
        migration.apply(cur, Settings(db_name="beaverstash"))
        self.assertTrue(any("add column delivery_state" in s.lower()
                            for s, _ in cur.statements))

        cur = _FakeMigrationCursor(set(), columns=("id", "delivery_state"))
        migration.apply(cur, Settings(db_name="beaverstash"))
        self.assertFalse(any("add column" in s.lower() for s, _ in cur.statements))

    def test_runner_applies_once_then_fast_paths(self):
        import beaverstash.db as db

        state: set[int] = set()
        cur = _FakeMigrationCursor(state, miss_table=True)
        conn = _FakeMigrationConn(cur)
        original = db.connect
        db.connect = lambda settings, **kwargs: conn
        try:
            applied = db.migrate(Settings(db_password="x", db_name="beaverstash"))
            self.assertEqual([v for v, _ in applied], [1, 2])
            self.assertEqual(state, {1, 2})
            self.assertTrue(any("create table if not exists schema_migrations" in s.lower()
                                for s, _ in cur.statements))

            locks_before = sum(1 for s, _ in cur.statements if "get_lock" in s.lower())
            self.assertEqual(db.migrate(Settings(db_password="x", db_name="beaverstash")), [])
            locks_after = sum(1 for s, _ in cur.statements if "get_lock" in s.lower())
            self.assertEqual(locks_after, locks_before)  # fast path took no lock
        finally:
            db.connect = original

    def test_status_reports_current_and_pending(self):
        import beaverstash.db as db

        cur = _FakeMigrationCursor({1})
        conn = _FakeMigrationConn(cur)
        original = db.connect
        db.connect = lambda settings, **kwargs: conn
        try:
            status = db.migration_status(Settings(db_password="x", db_name="beaverstash"))
        finally:
            db.connect = original
        self.assertTrue(status["initialized"])
        self.assertEqual(status["current"], 1)
        self.assertEqual(status["latest"], 2)
        self.assertEqual([v for v, _ in status["pending"]], [2])


class TestDriveHelpers(unittest.TestCase):
    def test_chunked_upload_retries_transient_errors(self):
        from beaverstash.drive import _drive_chunked_upload

        class FakeRequest:
            def __init__(self):
                self.calls = 0

            def next_chunk(self):
                self.calls += 1
                if self.calls < 3:
                    raise RuntimeError("503 Service Unavailable")
                return None, {"id": "done"}

        req = FakeRequest()
        response = _drive_chunked_upload(req, Path("x.zip"), max_retries=5, backoff=0.01)
        self.assertEqual(response, {"id": "done"})
        self.assertEqual(req.calls, 3)  # same session, resumed after hiccups

    def test_upload_backup_skips_existing_same_size(self):
        from beaverstash.drive import upload_backup

        class Req:
            def __init__(self, data):
                self.data = data

            def execute(self):
                return self.data

        class FakeFiles:
            def __init__(self, test):
                self.test = test
                self.create_calls = []

            def list(self, q=None, **kw):
                self.test.last_q = q or ""
                if "vnd.google-apps.folder" in self.test.last_q:
                    if "Beaverstash Backups" in self.test.last_q:
                        return Req({"files": [{"id": "root1"}]})
                    return Req({"files": [{"id": "projfold"}]})
                # find_existing_file query
                return Req({"files": [{"id": "existing1", "size": "12345",
                                        "webViewLink": "https://drive.example/existing"}]})

            def create(self, body=None, **kw):
                self.create_calls.append(body)
                if body and body.get("mimeType") == "application/vnd.google-apps.folder":
                    return Req({"id": "created-folder"})
                return Req({"id": "created-file", "webViewLink": "https://drive.example/new"})

            def get(self, fileId=None, **kw):
                return Req({"webViewLink": "https://drive.example/existing"})

        class FakeService:
            def __init__(self, test):
                self._files = FakeFiles(test)

            def files(self):
                return self._files

        settings = Settings()
        service = FakeService(self)
        with tempfile.TemporaryDirectory() as td:
            zip_path = Path(td) / "demo_2026-01-01_020000.zip"
            zip_path.write_bytes(b"x" * 12345)
            result = upload_backup(settings, zip_path, "Demo", service=service)
        self.assertTrue(result["skipped_existing"])
        self.assertEqual(result["id"], "existing1")
        # only folder ensures may create; no new FILE upload happened
        file_creates = [b for b in service._files.create_calls
                        if not (b or {}).get("mimeType")]
        self.assertEqual(file_creates, [])


if __name__ == "__main__":
    unittest.main()
