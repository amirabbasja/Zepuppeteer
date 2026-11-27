import asyncio
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.brave import find_brave, launch_options
from zepuppeteer.cli import main
from zepuppeteer.config import read_toml
from zepuppeteer.profile_transfer import atomic_write
from zepuppeteer.profiles import discover_profiles
from zepuppeteer.tasks.createProfile import createProfile


MODULE = "zepuppeteer.tasks.createProfile"
BRAVE = find_brave()


class CreateProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-create-profile-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "profiles"

    async def test_dry_run_does_not_create_files_or_start_browser(self):
        output = io.StringIO()
        with patch(f"{MODULE}.find_brave", return_value=None), \
                patch(f"{MODULE}.install_brave") as installer, \
                patch(f"{MODULE}.run_profiles") as runner, contextlib.redirect_stdout(output):
            result = await createProfile("account with spaces", profiles_dir=self.root, dry_run=True)
        self.assertFalse(self.root.exists())
        self.assertEqual(json.loads(output.getvalue())["manifest_path"],
                         str(self.root / "account with spaces/profile.toml"))
        self.assertEqual(result.outputs["profile"], "account with spaces")
        installer.assert_not_called()
        runner.assert_not_called()

    async def test_invalid_names_cannot_escape_or_hide_from_discovery(self):
        for name in ("", " ", ".", "..", ".hidden", "../outside", "/absolute", "a/b", "a\\b", "a\x00b"):
            with self.subTest(name=name):
                await assert_task_failure(self, createProfile(name, profiles_dir=self.root, dry_run=True), 'single directory name')
        self.assertFalse(self.root.exists())

    async def test_existing_configuration_can_be_previewed_without_changes(self):
        folder = self.root / "existing"
        folder.mkdir(parents=True)
        manifest = folder / "profile.toml"
        original = b'enabled=false\n# Keep existing account settings\n'
        manifest.write_bytes(original)
        with contextlib.redirect_stdout(io.StringIO()):
            result = await createProfile("existing", profiles_dir=self.root, dry_run=True)
        self.assertEqual(result.outputs["user_data_dir"], str(folder / "src"))
        self.assertEqual(manifest.read_bytes(), original)
        self.assertEqual(list(folder.iterdir()), [manifest])

    async def test_symlinked_and_non_directory_profile_paths_are_rejected(self):
        folder = self.root / "existing"
        folder.mkdir(parents=True)
        (self.root / "linked").symlink_to(folder, target_is_directory=True)
        (self.root / "dangling").symlink_to(self.root / "missing", target_is_directory=True)
        for name in ("linked", "dangling"):
            with self.subTest(name=name):
                await assert_task_failure(self, createProfile(name, profiles_dir=self.root, dry_run=True), 'symlinked')
        (self.root / "file").write_text("keep")
        await assert_task_failure(self, createProfile('file', profiles_dir=self.root, dry_run=True), 'Not a profile directory')
        (folder / "src").symlink_to(self.root / "missing", target_is_directory=True)
        await assert_task_failure(self, createProfile('existing', profiles_dir=self.root, dry_run=True), 'symlinked')
        (folder / "src").unlink()
        (folder / "profile.toml").symlink_to(self.root / "file")
        await assert_task_failure(self, createProfile('existing', profiles_dir=self.root, dry_run=True), 'symlinked')

    async def test_native_brave_root_is_rejected_before_creation(self):
        self.root.mkdir()
        (self.root / "Local State").write_text("{}")
        await assert_task_failure(self, createProfile('new', profiles_dir=self.root, dry_run=True), 'managed profiles directory')
        self.assertFalse((self.root / "new").exists())

    async def test_missing_display_or_browser_does_not_create_profile(self):
        with patch(f'{MODULE}.find_brave', return_value='/brave'), patch(f'{MODULE}.os.getuid', return_value=1000, create=True), patch.dict(os.environ, {}, clear=True):
            await assert_task_failure(self, createProfile('new', profiles_dir=self.root), 'desktop display')
        with patch(f'{MODULE}.find_brave', return_value=None), patch(f'{MODULE}.os.getuid', return_value=1000, create=True), patch.dict(os.environ, {'DISPLAY': ':0'}):
            await assert_task_failure(self, createProfile('new', profiles_dir=self.root, no_install=True), 'Brave is not installed')
        self.assertFalse(self.root.exists())

    @contextlib.asynccontextmanager
    async def session(self, *, launch_error=None):
        self.closed = asyncio.Event()
        self.opened = asyncio.Event()
        handlers = {}

        async def setup(**_):
            self.opened.set()

        async def close():
            self.closed.set()

        self.browser = SimpleNamespace(on=lambda event, callback: handlers.update({event: callback}),
                                       close=AsyncMock(side_effect=close),
                                       add_init_script=AsyncMock(side_effect=setup), pages=[],
                                       browser=SimpleNamespace(is_connected=Mock(return_value=True)))
        launch = AsyncMock(return_value=self.browser, side_effect=launch_error)
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

        @contextlib.asynccontextmanager
        async def factory():
            yield playwright

        with patch("playwright.async_api.async_playwright", factory), \
                patch(f"{MODULE}.find_brave", return_value="/brave"), \
                patch(f"{MODULE}.os.getuid", return_value=1000, create=True), \
                patch.dict(os.environ, {"DISPLAY": ":0"}), contextlib.redirect_stdout(io.StringIO()):
            yield handlers, launch

    async def test_creates_discoverable_profile_and_waits_for_browser_close(self):
        async with self.session() as (handlers, launch):
            task = asyncio.create_task(createProfile("account-3", profiles_dir=self.root))
            try:
                await asyncio.wait_for(self.opened.wait(), timeout=3)
                self.assertFalse(task.done())
                profile, = discover_profiles(self.root)
                self.assertEqual(profile.name, "account-3")
                self.assertEqual(profile.user_data_dir, self.root / "account-3/src")
                self.assertEqual(read_toml(profile.manifest_path), {"enabled": True, "tags": [], "settings": {}})
                self.assertTrue(profile.user_data_dir.is_dir())
                self.assertFalse(launch.call_args.kwargs["headless"])
                self.assertEqual(launch.call_args.kwargs["user_data_dir"], str(profile.user_data_dir))
                handlers["close"]()
                result = await asyncio.wait_for(task, timeout=3)
                self.assertEqual(result.outputs["manifest_path"], str(profile.manifest_path))
                self.browser.close.assert_awaited_once()
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def finish_setup(self, name):
        async with self.session() as (handlers, launch):
            task = asyncio.create_task(createProfile(name, profiles_dir=self.root))
            try:
                await asyncio.wait_for(self.opened.wait(), timeout=3)
                handlers["close"]()
                result = await asyncio.wait_for(task, timeout=3)
                return result, launch.call_args.kwargs
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def test_initializes_existing_account_and_preserves_all_configuration(self):
        folder = self.root / "acc-5"
        folder.mkdir(parents=True)
        manifest = folder / "profile.toml"
        original = (b'# Account entered before browser setup\nenabled = false\ntags = ["test"]\n'
                    b'[settings]\ntimezone = "Asia/Tehran"\n'
                    b'[profile.platforms.colab]\nlogin_username = "private@example.test"\n')
        manifest.write_bytes(original)
        # Setup for one account must not try to resolve other unfinished accounts.
        other = self.root / "unfinished"
        other.mkdir()
        (other / "profile.toml").write_text('[profile]\nbrave_browser_displayName="Missing"\n')
        result, options = await self.finish_setup("acc-5")
        self.assertEqual(manifest.read_bytes(), original)
        self.assertTrue((folder / "src").is_dir())
        self.assertEqual(options["user_data_dir"], str(folder / "src"))
        self.assertEqual(result.outputs["manifest_path"], str(manifest))

    async def test_reopens_existing_browser_data_without_replacing_it(self):
        folder = self.root / "acc-5"
        browser = folder / "src/Profile 2"
        browser.mkdir(parents=True)
        cookies = browser / "Cookies"
        cookies.write_bytes(b"existing saved session")
        manifest = folder / "profile.toml"
        original = b'profile_directory="Profile 2"\n[settings]\nvalue="keep"\n'
        manifest.write_bytes(original)
        for _ in range(2):
            _, options = await self.finish_setup("acc-5")
            self.assertEqual(options["user_data_dir"], str(folder / "src"))
            self.assertIn("--profile-directory=Profile 2", options["args"])
            self.assertEqual(cookies.read_bytes(), b"existing saved session")
            self.assertEqual(manifest.read_bytes(), original)

    async def test_empty_account_folder_uses_managed_src(self):
        folder = self.root / "acc-5"
        folder.mkdir(parents=True)
        _, options = await self.finish_setup("acc-5")
        self.assertTrue((folder / "profile.toml").is_file())
        self.assertEqual(options["user_data_dir"], str(folder / "src"))
        self.assertEqual(discover_profiles(self.root)[0].user_data_dir, folder / "src")

    async def test_invalid_configuration_is_rejected_before_any_setup(self):
        folder = self.root / "acc-5"
        folder.mkdir(parents=True)
        manifest = folder / "profile.toml"
        for contents in ('enabled="false"', '[profile]\nbrave_browser_displayName=""', 'broken=['):
            manifest.write_text(contents)
            with self.subTest(contents=contents), patch(f"{MODULE}.find_brave") as finder:
                await assert_task_failure(self, createProfile('acc-5', profiles_dir=self.root))
                finder.assert_not_called()
                self.assertEqual(manifest.read_text(), contents)
                self.assertFalse((folder / "src").exists())

    def named_account(self):
        folder = self.root / "acc-5"
        folder.mkdir(parents=True)
        (folder / "profile.toml").write_text('[profile]\nbrave_browser_displayName="AI-acc5"\n')
        home = self.root.parent / "home"
        return folder, home, home / ".config/BraveSoftware/Brave-Browser"

    async def test_named_profile_dry_run_does_not_create_browser_data(self):
        folder, home, brave = self.named_account()
        output = io.StringIO()
        with patch("zepuppeteer.profiles.Path.home", return_value=home), \
                contextlib.redirect_stdout(output):
            result = await createProfile("acc-5", profiles_dir=self.root, dry_run=True)
        self.assertEqual(result.outputs["user_data_dir"], str(brave))
        self.assertEqual(result.outputs["profile_directory"], "Default")
        self.assertEqual(result.outputs["browser_display_name"], "AI-acc5")
        self.assertFalse(home.exists())
        self.assertFalse((folder / "src").exists())

    async def test_creates_named_profile_and_reuses_it_on_subsequent_setup(self):
        folder, home, brave = self.named_account()
        manifest = folder / "profile.toml"
        original = manifest.read_bytes()
        with patch("zepuppeteer.profiles.Path.home", return_value=home):
            _, options = await self.finish_setup("acc-5")
            self.assertEqual(options["user_data_dir"], str(brave))
            self.assertIn("--profile-directory=Default", options["args"])
            profile, = discover_profiles(self.root)
            self.assertEqual(profile.browser_display_name, "AI-acc5")
            self.assertEqual(profile.profile_directory, "Default")
            cookies = brave / "Default/Cookies"
            cookies.write_bytes(b"saved login")
            await self.finish_setup("acc-5")
            self.assertEqual(cookies.read_bytes(), b"saved login")
        state = json.loads((brave / "Local State").read_text())
        self.assertEqual(state["profile"]["info_cache"]["Default"]["name"], "AI-acc5")
        self.assertEqual(json.loads((brave / "Default/Preferences").read_text())["profile"]["name"], "AI-acc5")
        self.assertEqual(manifest.read_bytes(), original)
        self.assertFalse((folder / "src").exists())

    async def test_named_setup_recovers_shutdown_locks_before_registration_or_reopening(self):
        folder, home, brave = self.named_account()
        (brave / "Default").mkdir(parents=True)
        cookies = brave / "Default/Cookies"
        cookies.write_bytes(b"personal session")
        state = {"profile": {"info_cache": {"Default": {"name": "Personal"}}}}
        (brave / "Local State").write_text(json.dumps(state))
        original_manifest = (folder / "profile.toml").read_bytes()
        targets = {"SingletonLock": "previous-studio-60202",
                   "SingletonSocket": str(home / "missing-tmp/SingletonSocket"),
                   "SingletonCookie": "123456789"}
        with patch("zepuppeteer.profiles.Path.home", return_value=home), \
                patch("zepuppeteer.profile_transfer.socket.gethostname", return_value="current-studio"), \
                patch("zepuppeteer.profile_transfer._no_local_browser", return_value=True):
            for already_registered in (False, True):
                with self.subTest(already_registered=already_registered):
                    for name, target in targets.items():
                        (brave / name).symlink_to(target)
                    original_state = (brave / "Local State").read_bytes()
                    with contextlib.redirect_stdout(io.StringIO()):
                        await createProfile("acc-5", profiles_dir=self.root, dry_run=True)
                    for name, target in targets.items():
                        self.assertEqual(os.readlink(brave / name), target)
                    self.assertEqual((brave / "Local State").read_bytes(), original_state)

                    _, options = await self.finish_setup("acc-5")
                    self.assertEqual(options["user_data_dir"], str(brave))
                    self.assertIn("--profile-directory=Profile 1", options["args"])
                    for name in targets:
                        self.assertFalse((brave / name).is_symlink())
                    if already_registered:
                        self.assertEqual((brave / "Local State").read_bytes(), original_state)
        backups = list(brave.glob("SingletonLocks.backup-*"))
        self.assertEqual(len(backups), 2)
        for backup in backups:
            for name, target in targets.items():
                self.assertEqual(os.readlink(backup / name), target)
        self.assertEqual(cookies.read_bytes(), b"personal session")
        self.assertEqual((folder / "profile.toml").read_bytes(), original_manifest)
        self.assertFalse((folder / "src").exists())

    async def test_named_setup_preserves_other_profiles_and_avoids_directory_collisions(self):
        folder, home, brave = self.named_account()
        (brave / "Default").mkdir(parents=True)
        cookies = brave / "Default/Cookies"
        cookies.write_bytes(b"personal session")
        (brave / "Profile 2").mkdir()
        state = {"profile": {"info_cache": {"Default": {"name": "Personal"},
                                            "Profile 1": {"name": "Other"}},
                             "last_used": "Default"}, "other_settings": {"keep": True}}
        (brave / "Local State").write_text(json.dumps(state))
        with patch("zepuppeteer.profiles.Path.home", return_value=home):
            _, options = await self.finish_setup("acc-5")
            self.assertIn("--profile-directory=Profile 3", options["args"])
            self.assertEqual(discover_profiles(self.root)[0].profile_directory, "Profile 3")
        updated = json.loads((brave / "Local State").read_text())
        new_entry = updated["profile"]["info_cache"].pop("Profile 3")
        self.assertEqual(new_entry["name"], "AI-acc5")
        self.assertEqual(updated, state)
        self.assertEqual(cookies.read_bytes(), b"personal session")
        self.assertFalse((folder / "src").exists())

    async def test_named_setup_rejects_open_browser_without_registering_profile(self):
        _, home, brave = self.named_account()
        with patch("zepuppeteer.profiles.Path.home", return_value=home):
            async with self.session():
                with patch(f'{MODULE}.ensure_closed', side_effect=RuntimeError('Brave is running')):
                    await assert_task_failure(self, createProfile('acc-5', profiles_dir=self.root), 'Brave is running')
        self.assertFalse(brave.exists())

    async def test_failed_named_registration_preserves_state_and_can_be_retried(self):
        _, home, brave = self.named_account()
        (brave / "Default").mkdir(parents=True)
        state_path = brave / "Local State"
        original = b'{"profile":{"info_cache":{"Default":{"name":"Personal"}}},"keep":true}'
        state_path.write_bytes(original)

        def fail_registration(path, data):
            if path == state_path:
                raise OSError("Cannot save browser metadata")
            atomic_write(path, data)

        with patch("zepuppeteer.profiles.Path.home", return_value=home):
            async with self.session():
                with patch(f'{MODULE}.atomic_write', side_effect=fail_registration):
                    await assert_task_failure(self, createProfile('acc-5', profiles_dir=self.root), 'Cannot save browser metadata')
            self.assertEqual(state_path.read_bytes(), original)
            self.assertFalse((brave / "Profile 1").exists())
            _, options = await self.finish_setup("acc-5")
            self.assertIn("--profile-directory=Profile 1", options["args"])

    async def test_named_setup_rejects_duplicate_names_and_symlinked_state(self):
        _, home, brave = self.named_account()
        brave.mkdir(parents=True)
        state_path = brave / "Local State"
        original = json.dumps({"profile": {"info_cache": {"Default": {"name": "AI-acc5"},
                                                        "Profile 1": {"name": "AI-acc5"}}}})
        state_path.write_text(original)
        with patch("zepuppeteer.profiles.Path.home", return_value=home):
            await assert_task_failure(self, createProfile('acc-5', profiles_dir=self.root, dry_run=True), 'Multiple Brave profiles')
            self.assertEqual(state_path.read_text(), original)
            state_path.rename(brave / "saved-state")
            state_path.symlink_to(brave / "saved-state")
            await assert_task_failure(self, createProfile('acc-5', profiles_dir=self.root, dry_run=True), 'symlinked')
            self.assertEqual((brave / "saved-state").read_text(), original)

    async def test_cancellation_closes_browser_and_keeps_created_profile(self):
        async with self.session():
            task = asyncio.create_task(createProfile("new", profiles_dir=self.root))
            await asyncio.wait_for(self.opened.wait(), timeout=3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.browser.close.assert_awaited_once()
        self.assertTrue((self.root / "new/profile.toml").is_file())
        self.assertTrue((self.root / "new/src").is_dir())

    async def test_launch_failure_keeps_profile_for_recovery(self):
        async with self.session(launch_error=RuntimeError("Browser failed")):
            await assert_task_failure(self, createProfile('new', profiles_dir=self.root), 'Browser failed')
        self.assertEqual(discover_profiles(self.root)[0].name, "new")
        await self.finish_setup("new")


class CreateProfileCliTests(unittest.TestCase):
    def test_command_dispatches_without_discovering_existing_profiles(self):
        for command in ("createProfile", "create-profile"):
            with self.subTest(command=command), patch(f"{MODULE}.createProfile", new_callable=AsyncMock) as task, \
                    patch("zepuppeteer.cli.discover_profiles", side_effect=AssertionError("No discovery needed")):
                main([command, "account-3", "--profiles-dir", "/tmp/new-profiles", "--dry-run", "--no-install"])
                task.assert_awaited_once_with("account-3", profiles_dir="/tmp/new-profiles", executable=None,
                                             dry_run=True, no_install=True)


@unittest.skipUnless(BRAVE and importlib.util.find_spec("playwright"), "Requires Brave and Playwright")
class CreateProfileBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_cookie_and_local_storage_survive_setup_and_workflow_reopen(self):
        await self.check_saved_session()

    async def test_existing_account_retains_configuration_and_browser_session(self):
        await self.check_saved_session('enabled=false\n[profile.platforms.colab]\nlogin_username="account@example.test"\n')

    async def test_named_profile_retains_display_name_and_browser_session(self):
        await self.check_saved_session('[profile]\nbrave_browser_displayName="AI-acc5"\n')

    async def test_named_profile_recovers_shutdown_locks_and_retains_browser_session(self):
        await self.check_saved_session('[profile]\nbrave_browser_displayName="AI-acc5"\n',
                                       recover_after_shutdown=True)

    async def check_saved_session(self, metadata=None, *, recover_after_shutdown=False):
        from playwright.async_api import async_playwright

        with tempfile.TemporaryDirectory(prefix="zepuppeteer-create-browser-") as temporary:
            root = Path(temporary) / "profiles"
            manifest = root / "new/profile.toml"
            if metadata is not None:
                manifest.parent.mkdir(parents=True)
                manifest.write_text(metadata)
            async with async_playwright() as playwright:
                async def respond(route):
                    await route.fulfill(body="<title>Local login fixture</title>", content_type="text/html")

                setup_sessions = 0

                async def login_session(_playwright, profiles, executable):
                    nonlocal setup_sessions
                    # Exercise the manual setup lifecycle with a disposable headless browser.
                    from zepuppeteer.runner import run_profiles

                    async def login(context, profile):
                        await context.route("**/*", respond)
                        page = await context.new_page()
                        await page.goto("https://login.example.test/")
                        if setup_sessions:
                            self.assertEqual(await page.evaluate("localStorage.getItem('account')"), "saved")
                            self.assertTrue(any(cookie["name"] == "login" and cookie["value"] == "saved"
                                                for cookie in await context.cookies("https://login.example.test/")))
                        await page.evaluate("localStorage.setItem('account', 'saved')")
                        await context.add_cookies([{"name": "login", "value": "saved",
                                                   "url": "https://login.example.test/",
                                                   "expires": time.time() + 3600}])
                        return {"success": True, "error": ""}

                    await run_profiles(_playwright, profiles, executable, task=login, headless=True)
                    setup_sessions += 1

                with patch(f"{MODULE}.run_profiles", side_effect=login_session), \
                        patch("zepuppeteer.profiles.Path.home", return_value=Path(temporary) / "home"), \
                        patch.dict(os.environ, {"DISPLAY": ":0"}), contextlib.redirect_stdout(io.StringIO()):
                    await createProfile("new", profiles_dir=root, executable=BRAVE, no_install=True)
                    profile, = discover_profiles(root)
                    if recover_after_shutdown:
                        (profile.user_data_dir / "SingletonLock").symlink_to("previous-studio-60202")
                        (profile.user_data_dir / "SingletonSocket").symlink_to(
                            Path(temporary) / "missing-tmp/SingletonSocket")
                        (profile.user_data_dir / "SingletonCookie").symlink_to("123456789")
                        await createProfile("new", profiles_dir=root, executable=BRAVE, no_install=True)
                        self.assertEqual(len(list(profile.user_data_dir.glob("SingletonLocks.backup-*"))), 1)
                if metadata is not None:
                    self.assertEqual(manifest.read_text(), metadata)
                if profile.browser_display_name:
                    self.assertEqual(profile.browser_display_name, "AI-acc5")
                    preferences = profile.user_data_dir / profile.profile_directory / "Preferences"
                    self.assertEqual(json.loads(preferences.read_text())["profile"]["name"], "AI-acc5")
                browser = await playwright.chromium.launch_persistent_context(**launch_options(BRAVE, profile, True))
                try:
                    cookies = await browser.cookies("https://login.example.test/")
                    self.assertTrue(any(cookie["name"] == "login" and cookie["value"] == "saved" for cookie in cookies))
                    await browser.route("**/*", respond)
                    page = await browser.new_page()
                    await page.goto("https://login.example.test/")
                    state = await browser.storage_state()
                    self.assertIn({"origin": "https://login.example.test",
                                   "localStorage": [{"name": "account", "value": "saved"}]}, state["origins"])
                finally:
                    await browser.close()
