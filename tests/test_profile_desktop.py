import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.models import NeedsAttention, Profile
from zepuppeteer.profile_desktop import assign_desktop, assigned_display, desktop_dependencies, profile_desktop, _identity, _recover


class DesktopAssignmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def profile(self, name):
        return Profile(name, self.root / name / "camoufox", manifest_path=self.root / name / "profile.toml")

    def test_assignment_is_persistent_unique_and_does_not_start_a_desktop(self):
        one, two = self.profile("one"), self.profile("two")
        with patch.dict(os.environ, {"DISPLAY": ":100"}), patch("subprocess.Popen") as spawn:
            self.assertIsNone(assigned_display(one))
            self.assertFalse((self.root / "one").exists())
            first = assign_desktop(one)
            self.assertNotEqual(first, ":100")
            self.assertEqual(assign_desktop(one), first)
            self.assertNotEqual(assign_desktop(two), first)
            self.assertEqual(assigned_display(one), first)
            spawn.assert_not_called()
        self.assertFalse((self.root / "one/camoufox").exists())

    def test_simultaneous_allocations_do_not_assign_the_same_display(self):
        profiles = [self.profile(str(number)) for number in range(8)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            displays = list(executor.map(assign_desktop, profiles))
        self.assertEqual(len(set(displays)), len(profiles))

    def test_symlinked_or_invalid_assignment_is_rejected(self):
        profile = self.profile("one")
        assign_desktop(profile)
        path = self.root / "one/.desktop.json"
        for value in (None, "localhost:1", ":0", ":50000", "bad"):
            path.write_text(json.dumps({"display": value}))
            with self.subTest(value=value), self.assertRaises(ValueError):
                assigned_display(profile)
        path.unlink()
        target = self.root / "target.json"
        target.write_text('{"display": ":200"}')
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            assign_desktop(profile)

    def test_dependencies_fail_with_actionable_install_command(self):
        with patch("zepuppeteer.profile_desktop._desktop_tool", return_value=None), \
                patch.dict(os.environ, {"ZEPUPPETEER_WINDOW_MANAGER": ""}):
            with self.assertRaisesRegex(NeedsAttention, "tigervnc-standalone-server openbox xauth x11-utils"):
                desktop_dependencies()


class DesktopLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = Profile("one", self.root / "one/camoufox", manifest_path=self.root / "one/profile.toml")
        self.events = []
        self.enterContext(patch.dict(os.environ, {"DISPLAY": ":1", "XAUTHORITY": "/main/auth",
                                                "DBUS_SESSION_BUS_ADDRESS": "main-bus"}))
        self.enterContext(patch("zepuppeteer.profile_desktop.desktop_dependencies", return_value=("/Xvnc", ["/wm"])))
        self.enterContext(patch("zepuppeteer.profile_desktop._ready", AsyncMock()))
        self.enterContext(patch("zepuppeteer.profile_desktop._identity", return_value=None))
        self.commands = []

        async def spawn(*args, **options):
            self.commands.append((args, options))
            name = args[0]
            process = SimpleNamespace(pid=999999, returncode=0 if name == "xauth" else None)

            def terminate():
                self.events.append(f"stop:{name}")
                process.returncode = 0

            process.terminate = terminate
            process.wait = AsyncMock(return_value=0)
            self.events.append(f"start:{name}")
            return process

        self.enterContext(patch("zepuppeteer.profile_desktop._spawn", side_effect=spawn))

    async def test_desktop_is_started_on_demand_and_stopped_after_work(self):
        display = assign_desktop(self.profile)
        self.assertEqual(self.commands, [])
        async with profile_desktop(self.profile):
            self.assertEqual(os.environ["DISPLAY"], display)
            self.assertNotEqual(os.environ["XAUTHORITY"], "/main/auth")
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", os.environ)
            self.events.append("browser-and-vpn-closed")
            authority = Path(os.environ["XAUTHORITY"])
            self.assertEqual(authority.stat().st_mode & 0o777, 0o600)
        self.assertEqual(os.environ["DISPLAY"], ":1")
        self.assertEqual(os.environ["XAUTHORITY"], "/main/auth")
        self.assertEqual(os.environ["DBUS_SESSION_BUS_ADDRESS"], "main-bus")
        self.assertEqual(self.events[-3:], ["browser-and-vpn-closed", "stop:/wm", "stop:/Xvnc"])
        self.assertFalse(authority.exists())
        self.assertFalse((self.root / "one/.desktop-session.json").exists())
        command = self.commands[1][0]
        self.assertEqual(command[command.index("-rfbport") + 1], "-1")
        self.assertIn("-rfbunixpath", command)
        self.assertNotIn(":1", command)

    async def test_failed_start_and_cancelled_work_both_release_resources(self):
        with patch("zepuppeteer.profile_desktop._ready", AsyncMock(side_effect=NeedsAttention("failed"))):
            with self.assertRaisesRegex(NeedsAttention, "failed"):
                async with profile_desktop(self.profile):
                    self.fail("Desktop startup should fail")
        self.assertIn("stop:/Xvnc", self.events)
        self.assertEqual(os.environ["DISPLAY"], ":1")
        with self.assertRaises(asyncio.CancelledError):
            async with profile_desktop(self.profile):
                raise asyncio.CancelledError
        self.assertEqual(os.environ["DISPLAY"], ":1")
        # Reopening verifies the lifetime lock was released on both paths.
        async with profile_desktop(self.profile):
            pass

    async def test_main_display_is_never_managed(self):
        display = assign_desktop(self.profile)
        with patch.dict(os.environ, {"DISPLAY": display}), self.assertRaisesRegex(NeedsAttention, "main display"):
            async with profile_desktop(self.profile):
                self.fail("Must not reuse the main desktop")
        self.assertEqual(self.commands, [])

    async def test_same_profile_cannot_be_opened_twice(self):
        original_main = os.environ["DISPLAY"]
        async with profile_desktop(self.profile):
            # Another worker would still inherit the scheduler's main display.
            with patch.dict(os.environ, {"DISPLAY": original_main}), self.assertRaisesRegex(NeedsAttention, "already open"):
                async with profile_desktop(self.profile):
                    self.fail("Must not share an active desktop")

    async def test_manual_viewer_uses_main_display_and_closes_with_profile(self):
        with patch("zepuppeteer.profile_desktop.shutil.which", return_value="/viewer"):
            async with profile_desktop(self.profile, view=True):
                command, options = self.commands[-1]
                self.assertEqual(command[0], "/viewer")
                self.assertEqual(options["env"]["DISPLAY"], ":1")
                self.assertNotEqual(os.environ["DISPLAY"], ":1")
                self.assertIn("-AcceptClipboard=1", command)
                self.assertIn("-SendClipboard=1", command)
        self.assertEqual(self.events[-3:], ["stop:/viewer", "stop:/wm", "stop:/Xvnc"])


class DesktopRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_stops_only_the_recorded_process_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            process = await asyncio.create_subprocess_exec("sleep", "30")
            try:
                identity = _identity(process.pid)
                self.assertIsNotNone(identity)
                path = folder / ".desktop-session.json"
                path.write_text(json.dumps({"display": ":200", "processes": [{**identity, "started": "wrong"}]}))
                await _recover(folder, ":200")
                self.assertIsNone(process.returncode)
                path.write_text(json.dumps({"display": ":200", "processes": [identity]}))
                await _recover(folder, ":200")
                await asyncio.wait_for(process.wait(), 2)
                self.assertFalse(path.exists())
            finally:
                if process.returncode is None:
                    process.terminate()
                await process.wait()
