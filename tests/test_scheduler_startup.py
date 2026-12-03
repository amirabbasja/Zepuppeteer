"""Scheduler startup must report existing pauses before preparing browsers."""

from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.cli import parser, run
from zepuppeteer.models import Profile
from zepuppeteer.session_scheduler import ScheduleStore


@asynccontextmanager
async def no_bot(*args, **kwargs):
    yield


class SchedulerStartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "state.sqlite"
        self.profiles = [Profile(name, self.root / name / "camoufox") for name in ("one", "two", "outside")]
        self.workflow = self.root / "session.toml"
        self.workflow.write_text('name="session"\n[[steps]]\nid="hold"\ntask="vpnCheck"\nwait_until_stop=true\n')
        self.cli = io.StringIO()
        self.enterContext(redirect_stderr(self.cli))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch("zepuppeteer.cli.discover_profiles", return_value=self.profiles))
        self.browser = self.enterContext(patch("zepuppeteer.cli._browser_session", AsyncMock(return_value=(None, "/browser"))))
        self.enterContext(patch("zepuppeteer.profile_desktop.desktop_dependencies"))
        self.enterContext(patch("zepuppeteer.profile_desktop.assign_desktop"))
        self.enterContext(patch("zepuppeteer.telegram.bot.telegram_scheduler_bot", no_bot))
        self.session = self.enterContext(patch("zepuppeteer.session_scheduler.run_scheduler", AsyncMock(return_value=0)))
        self.auto = self.enterContext(patch("zepuppeteer.auto_scheduler.run_auto_scheduler", AsyncMock(return_value=0)))
        self.send = self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))

    def args(self, command, *options):
        if command == "auto_scheduler":
            task = {"workflow": str(self.workflow), "daily_minutes": [10, 10],
                    "start_time": "00:00", "stop_time": "24:00"}
        else:
            task = {"task": "vpnCheck", "type": "interval", "every_minutes": 60}
        path = self.root / f"{command}.json"
        path.write_text(json.dumps({
            "telegram_updates": {"task_errors": False, "task_start": False, "Task_finish": False},
            "schemes": {"daily": {"tasks": {"first": task, "second": task}}},
            "profiles": {"one": {"scheme": "daily"}, "two": {"scheme": "daily"}},
        }))
        return parser().parse_args([command, "--schedule", str(path), "--state-db", str(self.database),
                                   "--once", "--no-install", *options])

    def pause(self):
        with ScheduleStore(self.database) as state, state.connection:
            state.pause_profile("one", "VPN connection failed.", "vpn")
            state.connection.execute("INSERT INTO profile_sign_in_pauses VALUES (?, ?)", ("two", "Sign in to Google."))
            state.pause_profile("outside", "Outside this scheduler.")

    async def test_both_schedulers_and_legacy_alias_warn_once_per_profile_and_preserve_pauses(self):
        self.pause()
        for command in ("session_scheduler", "auto_scheduler", "schedule"):
            with self.subTest(command=command):
                self.send.reset_mock()
                self.cli.seek(0)
                self.cli.truncate()
                await run(self.args(command))
                self.send.assert_awaited_once()
                message = self.send.call_args.args[1]
                scheduler = "session_scheduler" if command == "schedule" else command
                self.assertIn(f"WARNING: {scheduler}", message)
                self.assertIn("2 paused profile(s)", message)
                self.assertEqual(message.count("Profile: one\n"), 1)
                self.assertEqual(message.count("Profile: two\n"), 1)
                self.assertIn("VPN connection failed.", message)
                self.assertIn("Sign in to Google.", message)
                self.assertNotIn("outside", message)
                self.assertIn("./zep resume-profile PROFILE", message)
                self.assertEqual(self.cli.getvalue(), message + "\n")
                with ScheduleStore(self.database) as state:
                    self.assertEqual(state.sign_in_reason("one"), "VPN connection failed.")
                    self.assertEqual(state.sign_in_reason("two"), "Sign in to Google.")
                    self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
        self.assertEqual(self.session.await_count, 2)
        self.assertEqual(self.auto.await_count, 1)

    async def test_profile_filter_excludes_paused_profiles_that_will_not_run(self):
        with ScheduleStore(self.database) as state:
            state.pause_profile("two", "VPN failed.")
        for command in ("session_scheduler", "auto_scheduler"):
            await run(self.args(command, "--profile", "one"))
        self.send.assert_not_awaited()
        self.assertEqual(self.cli.getvalue(), "")

    async def test_healthy_schedulers_send_no_startup_warning(self):
        for command in ("session_scheduler", "auto_scheduler"):
            await run(self.args(command))
        self.send.assert_not_awaited()
        self.assertEqual(self.cli.getvalue(), "")

    async def test_warning_repeats_on_each_restart_and_precedes_browser_setup(self):
        self.pause()
        for command in ("session_scheduler", "auto_scheduler"):
            args = self.args(command)
            for _ in range(2):
                self.send.reset_mock()
                self.cli.seek(0)
                self.cli.truncate()
                self.browser.side_effect = RuntimeError("No desktop available")
                with self.assertRaisesRegex(RuntimeError, "No desktop"):
                    await run(args)
                self.assertIn("VPN connection failed.", self.cli.getvalue())
                self.send.assert_awaited_once()

    async def test_dry_runs_send_nothing_and_do_not_change_the_database(self):
        self.pause()
        before = self.database.read_bytes()
        for command in ("session_scheduler", "auto_scheduler"):
            await run(self.args(command, "--dry-run"))
        self.assertEqual(self.database.read_bytes(), before)
        self.send.assert_not_awaited()
        self.browser.assert_not_awaited()
        self.session.assert_not_awaited()
        self.auto.assert_not_awaited()

    async def test_telegram_delivery_failure_does_not_stop_scheduler(self):
        self.pause()
        self.send.return_value = False
        for command in ("session_scheduler", "auto_scheduler"):
            await run(self.args(command))
        self.assertIn("VPN connection failed.", self.cli.getvalue())
        self.assertEqual(self.session.await_count, 1)
        self.assertEqual(self.auto.await_count, 1)
