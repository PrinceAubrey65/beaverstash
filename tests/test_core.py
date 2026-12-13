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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beaverstash.backup import create_zip, estimate_project, run_project_backup
from beaverstash.config import Settings
from beaverstash.mailer import build_backup_body, parse_recipients
from beaverstash.picker import list_subdirs, validate_relative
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

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None):
            sent["to"] = to_addrs
            sent["subject"] = subject
            sent["body"] = body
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

    def _big_split_project(self):
        # ~2.5 MB of incompressible data with a 1 MB split threshold -> 3 parts
        (self.project_path / "media" / "big.bin").write_bytes(os.urandom(2_500_000))
        project = dict(self.project, delivery_mode="email", split_size_mb=1)
        return project

    def test_split_backup_sends_one_email_per_part(self):
        calls = []

        def fake_mailer(settings, to_addrs, subject, body, attachment_paths=None):
            # capture name+size now — split parts live in a temp dir deleted after sending
            calls.append({
                "subject": subject, "body": body,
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
            self.assertIn(f"part {i}/{len(calls)}", call["subject"])
            self.assertIn(f"part {i} of {len(calls)}", call["body"])
        # reassembly instructions list every part
        self.assertIn(".002", calls[0]["body"])
        self.assertTrue(result["email_sent"])
        self.assertTrue(Path(result["zip_path"]).exists())  # full zip kept locally

    def test_split_backup_continues_after_one_part_fails(self):
        calls = {"n": 0}

        def flaky_mailer(settings, to_addrs, subject, body, attachment_paths=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("552 simulated Gmail size error")

        result = run_project_backup(
            self.settings, self._big_split_project(), mailer_fn=flaky_mailer,
        )
        self.assertEqual(result["status"], "partial")
        self.assertGreaterEqual(calls["n"], 3)  # kept sending remaining parts
        self.assertIn("Email part 2/", result["error_message"])
        self.assertFalse(result["email_sent"])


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


if __name__ == "__main__":
    unittest.main()
