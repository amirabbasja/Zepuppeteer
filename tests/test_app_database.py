"""Installation and app commands must agree on one SQLite file across working directories."""

from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from zepuppeteer.cli import legacy_parser, main, parser
from zepuppeteer.state import default_state_db


class AppDatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "app"
        (self.checkout / "scripts").mkdir(parents=True)
        (self.checkout / "scripts/install_scheduler_service.py").touch()
        (self.checkout / "pyproject.toml").touch()
        self.enterContext(patch("zepuppeteer.state.__file__", str(self.checkout / "zepuppeteer/state.py")))
        self.addCleanup(os.chdir, Path.cwd())
        self.other = self.root / "elsewhere"
        self.other.mkdir()
        os.chdir(self.other)

    def test_install_and_reinstall_preserve_history_and_profile_state_across_directories(self):
        db = self.checkout / "data/runs.sqlite"
        with redirect_stdout(io.StringIO()) as output, patch(
                "zepuppeteer.cli._browser_session", side_effect=AssertionError("Unexpected browser setup")):
            main(["install"])
        self.assertIn(str(db), output.getvalue())
        with closing(sqlite3.connect(db)) as connection, connection:
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"runs", "profile_runs", "step_runs", "schedule_entries", "scheduled_runs",
                             "profile_sign_in_pauses", "sign_in_notices", "telegram_offsets", "telegram_requests",
                             "telegram_sessions", "telegram_schedule_definitions"}.issubset(tables))
            connection.execute("INSERT INTO runs VALUES ('old-run', 'training', 'success', 'start', 'end', 'files')")
            connection.execute("INSERT INTO profile_sign_in_pauses VALUES ('example', 'Sign in')")
        os.chdir(self.checkout)
        with redirect_stdout(io.StringIO()):
            main(["install"])
        os.chdir(self.other)
        with redirect_stdout(io.StringIO()) as history:
            main(["history"])
        self.assertEqual([r["id"] for r in json.loads(history.getvalue())], ["old-run"])
        with redirect_stdout(io.StringIO()) as recovery:
            main(["resume-profile", "example"])
        self.assertIn("resumed", recovery.getvalue())
        with closing(sqlite3.connect(db)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM profile_sign_in_pauses").fetchone()[0], 0)
        self.assertFalse((self.other / "data").exists())

    def test_install_sets_up_the_bot_after_initializing_the_database(self):
        with patch("zepuppeteer.telegram.cloudflare.install_cloudflare_bot") as install_bot, \
                redirect_stdout(io.StringIO()):
            main(["install", "--cloudflare-bot"])
        self.assertTrue((self.checkout / "data/runs.sqlite").is_file())
        install_bot.assert_called_once_with()

    def test_default_install_never_calls_cloudflare(self):
        with patch("zepuppeteer.telegram.cloudflare.install_cloudflare_bot") as install_bot, \
                redirect_stdout(io.StringIO()):
            main(["install"])
        install_bot.assert_not_called()

    def test_all_cli_defaults_use_the_installation_database(self):
        expected = self.checkout / "data/runs.sqlite"
        app = parser()
        for args in (["bot"], ["run", "--workflow", "colab_driver"], ["schedule"], ["history"],
                     ["resume-profile", "example"]):
            with self.subTest(args=args):
                self.assertEqual(app.parse_args(args).state_db, expected)
        self.assertEqual(legacy_parser().parse_args(["--profiles-dir", "profiles"]).state_db, expected)
        self.assertFalse(expected.exists())

    def test_packaged_install_uses_an_absolute_user_state_directory(self):
        with patch("zepuppeteer.state.__file__", str(self.root / "site-packages/zepuppeteer/state.py")), \
                patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "user-state")}):
            self.assertEqual(default_state_db(), self.root / "user-state/zepuppeteer/runs.sqlite")
            with patch.dict(os.environ, {"XDG_STATE_HOME": "relative"}), patch.object(Path, "home", return_value=self.root):
                self.assertEqual(default_state_db(), self.root / ".local/state/zepuppeteer/runs.sqlite")
