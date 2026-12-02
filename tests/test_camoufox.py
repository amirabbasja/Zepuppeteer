"""Driver selection, persistent logins, and Firefox VPN behavior."""

import asyncio
from contextlib import asynccontextmanager, nullcontext, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from zepuppeteer.camoufox_browser import find_camoufox, install_camoufox, launch_context, prepare_profile, profile_options
from zepuppeteer.cli import main
from zepuppeteer.models import Profile
from zepuppeteer.profiles import discover_profiles
from zepuppeteer.tasks.camoufox_profile import camoufox_profile, launch_manual_profile


class CamoufoxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.account = self.root / 'profiles/account'
        self.account.mkdir(parents=True)
        self.manifest = self.account / 'profile.toml'
        self.manifest.write_text('[profile]\nbrave_browser_displayName="Old Brave account"\n'
                                 '[profile.platforms.colab]\nlogin_username="account@example.test"\n')

    def test_driver_discovery_does_not_resolve_or_modify_brave_data(self):
        with patch('zepuppeteer.profiles._named_brave_profile', side_effect=AssertionError('Brave lookup')):
            profile, = discover_profiles(self.root / 'profiles', browser='camoufox')
        self.assertEqual(profile.user_data_dir, self.account / 'camoufox')
        self.assertIsNone(profile.profile_directory)
        self.assertIsNone(profile.browser_display_name)
        self.assertEqual(profile.manifest_path, self.manifest)
        self.assertEqual(list(self.account.iterdir()), [self.manifest])

    def test_driver_rejects_symlinked_storage_and_chromium_data(self):
        (self.account / 'camoufox').symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlinked'):
            discover_profiles(self.root / 'profiles', browser='camoufox')
        (self.account / 'camoufox').unlink()
        (self.account / 'Default').mkdir()
        with self.assertRaisesRegex(ValueError, 'separate Firefox'):
            prepare_profile(Profile('account', self.account))

    def test_binary_discovery_does_not_fetch_or_update_selection(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch('camoufox.multiversion.list_installed', return_value=[]), \
                patch('camoufox.multiversion.save_config') as save, \
                patch('camoufox.pkgman.CamoufoxFetcher') as fetch:
            self.assertIsNone(find_camoufox())
        fetch.assert_not_called()
        save.assert_not_called()

    def test_missing_python_package_explains_environment_fix_without_attempting_fetch(self):
        with patch('zepuppeteer.camoufox_browser.importlib.util.find_spec', return_value=None), \
                patch('zepuppeteer.camoufox_browser.subprocess.run') as fetch:
            with self.assertRaises(RuntimeError) as error:
                install_camoufox()
        message = str(error.exception)
        self.assertIn(sys.executable, message)
        self.assertIn('source .venv/bin/activate', message)
        self.assertIn('-m pip install -e .', message)
        fetch.assert_not_called()

    def test_installed_python_package_fetches_browser_using_same_interpreter(self):
        with patch('zepuppeteer.camoufox_browser.importlib.util.find_spec', return_value=object()), \
                patch('zepuppeteer.camoufox_browser.subprocess.run') as fetch:
            install_camoufox()
        fetch.assert_called_once_with([sys.executable, '-m', 'camoufox', 'fetch'], check=True)

    def test_binary_discovery_respects_package_pin_without_writing_selection(self):
        binary = self.root / 'camoufox-bin'
        binary.touch(mode=0o700)
        installed = SimpleNamespace(path=self.root, repo_name='official',
            version=SimpleNamespace(version='150', build='beta'), relative_path='browsers/official/150-beta')
        with patch.dict(os.environ, {}, clear=True), \
                patch('camoufox.multiversion.list_installed', return_value=[installed]), \
                patch('camoufox.multiversion.load_config', return_value={}), \
                patch('camoufox.browser_pin.effective_pin', return_value=object()), \
                patch('camoufox.browser_pin.matches', return_value=True), \
                patch('camoufox.pkgman.launch_path', return_value=str(binary)) as launch_path, \
                patch('camoufox.multiversion.save_config') as save:
            self.assertEqual(find_camoufox(), str(binary))
        launch_path.assert_called_once_with(self.root)
        save.assert_not_called()

    def test_every_driver_workflow_preview_selects_camoufox_without_brave(self):
        for workflow in ('colab_driver', 'colab_driver_runtime_keep_alive',
                         'colab_driver_stop_runtime', 'colab_driver_session'):
            output = io.StringIO()
            with self.subTest(workflow=workflow), \
                    patch('zepuppeteer.cli.find_camoufox', return_value=None), \
                    patch('zepuppeteer.cli.find_brave', side_effect=AssertionError('Brave lookup')), \
                    patch('zepuppeteer.cli.install_camoufox') as fetch, redirect_stdout(output):
                args = ['run', '--workflow', workflow, '--profiles-dir', str(self.root / 'profiles'), '--dry-run']
                if workflow.endswith('_session'):
                    args += ['--stop-time', '23:59']
                main(args)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan['browser'], 'camoufox')
            self.assertEqual(plan['profiles'][0]['user_data_dir'], str(self.account / 'camoufox'))
            fetch.assert_not_called()
            self.assertFalse((self.account / 'camoufox').exists())

    def test_mixed_schedule_shares_camoufox_data_but_keeps_separate_automation_modes(self):
        schedule = self.root / 'schedule.json'
        schedule.write_text(json.dumps({
            'schemes': {'mixed': {'tasks': {
                'driver': {'task': 'colab_driver.start_runtime', 'type': 'interval', 'every_hours': 6},
                'human': {'task': 'colab_human.start_runtime', 'type': 'interval', 'every_hours': 6},
            }}}, 'profiles': {'account': {'scheme': 'mixed'}},
        }))
        output = io.StringIO()
        with patch('zepuppeteer.cli.find_camoufox', return_value='/camoufox') as driver, \
                patch('zepuppeteer.cli.find_brave', side_effect=AssertionError('No Brave lookup')), \
                patch('zepuppeteer.profiles._named_brave_profile', side_effect=AssertionError('No Brave profile')), \
                redirect_stdout(output):
            main(['schedule', '--profiles-dir', str(self.root / 'profiles'), '--schedule', str(schedule),
                  '--executable', '/camoufox', '--dry-run'])
        plan = json.loads(output.getvalue())
        self.assertEqual(plan['executable'], '/camoufox')
        self.assertEqual(plan['browser'], 'camoufox')
        self.assertEqual(plan['automation'], 'mixed')
        paths = {job['automation']: job['user_data_dir'] for job in plan['scheduled_tasks']}
        self.assertEqual(paths, {'driver': str(self.account / 'camoufox'), 'desktop': str(self.account / 'camoufox')})
        driver.assert_called_once_with('/camoufox')


class CamoufoxLaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("zepuppeteer.browser_safety.verify_browser_route", AsyncMock()))
        self.enterContext(patch("zepuppeteer.tasks.camoufox_profile.profile_desktop", side_effect=lambda *a, **k: nullcontext()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = Profile('account', self.root / 'camoufox')
        self.firefox = SimpleNamespace(launch_persistent_context=AsyncMock(return_value=object()))
        self.playwright = SimpleNamespace(firefox=self.firefox, chromium=Mock())
        self.options = self.enterContext(patch('zepuppeteer.camoufox_browser._options', side_effect=lambda **kw: kw))

    async def test_launch_uses_camoufox_config_and_visible_firefox(self):
        result = await launch_context(self.playwright, '/camoufox', self.profile)
        self.assertIs(result, self.firefox.launch_persistent_context.return_value)
        kwargs = self.firefox.launch_persistent_context.call_args.kwargs
        self.assertIs(kwargs['headless'], False)
        self.assertTrue(kwargs['main_world_eval'])
        self.assertEqual(kwargs['executable_path'], '/camoufox')
        self.assertEqual(kwargs['user_data_dir'], str(self.profile.user_data_dir))
        self.assertNotIn('chromium_sandbox', kwargs)
        self.assertFalse(kwargs['firefox_user_prefs']['browser.sessionstore.resume_from_crash'])
        self.playwright.chromium.assert_not_called()

    async def test_v2ray_uses_firefox_socks_and_real_binary_for_config(self):
        await launch_context(self.playwright, '/real/camoufox', self.profile,
            routed_executable='/private/wrapper', route=SimpleNamespace(protocol='v2ray'))
        self.assertEqual(self.options.call_args.kwargs['executable_path'], '/real/camoufox')
        kwargs = self.firefox.launch_persistent_context.call_args.kwargs
        self.assertEqual(kwargs['executable_path'], '/private/wrapper')
        self.assertEqual(kwargs['proxy'], {'server': 'socks5://127.0.0.1:1080'})
        prefs = kwargs['firefox_user_prefs']
        self.assertTrue(prefs['network.proxy.socks_remote_dns'])
        self.assertFalse(prefs['media.peerconnection.enabled'])
        self.assertFalse(prefs['network.http.http3.enable'])
        self.assertTrue(prefs['network.proxy.allow_hijacking_localhost'])
        self.assertEqual(prefs['network.proxy.no_proxies_on'], '')
        self.assertNotIn('args', kwargs)

    async def test_wireguard_uses_namespace_without_socks_proxy(self):
        await launch_context(self.playwright, '/real/camoufox', self.profile,
            routed_executable='/private/wrapper', route=SimpleNamespace(protocol='wireguard'))
        kwargs = self.firefox.launch_persistent_context.call_args.kwargs
        self.assertNotIn('proxy', kwargs)
        self.assertFalse(kwargs['firefox_user_prefs']['media.peerconnection.enabled'])

    async def test_profile_creation_preserves_config_and_brave_sessions(self):
        account = self.root / 'account'
        (account / 'src/Default').mkdir(parents=True)
        saved = account / 'src/Default/Preferences'
        saved.write_text('{"saved":true}')
        manifest = account / 'profile.toml'
        manifest.write_text('[profile]\nbrave_browser_displayName="Saved Brave"\n')
        before = manifest.read_bytes()
        with patch('zepuppeteer.tasks.camoufox_profile.find_camoufox', return_value='/camoufox'), \
                patch('zepuppeteer.tasks.camoufox_profile.validate_desktop'), \
                patch('zepuppeteer.tasks.camoufox_profile.launch_manual_profile', AsyncMock()) as run, \
                redirect_stdout(io.StringIO()):
            result = await camoufox_profile('account', profiles_dir=self.root, create=True)
        self.assertTrue(result.success, result.error)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(saved.read_text(), '{"saved":true}')
        self.assertEqual(run.call_args.args[0].user_data_dir, account / 'camoufox')
        self.assertEqual(run.call_args.args[1], '/camoufox')
        self.assertTrue((account / 'camoufox').is_dir())
        self.assertEqual(json.loads((account / '.desktop.json').read_text())["display"],
                         result.outputs["desktop_display"])

    async def test_manual_login_uses_native_process_and_waits_before_vpn_cleanup(self):
        events = []
        @asynccontextmanager
        async def network(*args, **kwargs):
            events.append('vpn-open')
            yield '/vpn-wrapper', SimpleNamespace(protocol='wireguard')
            events.append('vpn-close')
        async def wait():
            events.append('browser-exited')
            return 0
        process = SimpleNamespace(wait=AsyncMock(side_effect=wait))
        with patch('zepuppeteer.tasks.camoufox_profile.profile_network', network), \
                patch('zepuppeteer.tasks.camoufox_profile.asyncio.create_subprocess_exec',
                      AsyncMock(return_value=process)) as spawn:
            await launch_manual_profile(self.profile, '/real/camoufox')
        self.assertEqual(events, ['vpn-open', 'browser-exited', 'vpn-close'])
        self.assertEqual(spawn.call_args.args,
            ('/vpn-wrapper', '-no-remote', '-new-instance', '-profile', str(self.profile.user_data_dir)))
        self.assertTrue(spawn.call_args.kwargs['stdout'].closed)
        self.assertEqual(spawn.call_args.kwargs['stdout'], spawn.call_args.kwargs['stderr'])
        self.assertTrue(spawn.call_args.kwargs['stderr'].closed)
        options = self.options.call_args.kwargs
        self.assertEqual(options['executable_path'], '/real/camoufox')
        self.assertIs(options['headless'], False)
        self.assertNotIn('main_world_eval', options)
        self.assertEqual(options['firefox_user_prefs']['network.cookie.cookieBehavior'], 0)
        self.assertTrue(options['firefox_user_prefs']['dom.serviceWorkers.enabled'])
        self.assertFalse(options['firefox_user_prefs']['media.peerconnection.enabled'])
        self.firefox.launch_persistent_context.assert_not_called()

    async def test_native_v2ray_applies_socks_to_firefox_without_a_driver(self):
        options = await profile_options('/camoufox', self.profile,
                                        route=SimpleNamespace(protocol='v2ray'), manual=True)
        self.assertNotIn('proxy', options)
        prefs = options['firefox_user_prefs']
        self.assertEqual(prefs['network.proxy.type'], 1)
        self.assertEqual(prefs['network.proxy.socks'], '127.0.0.1')
        self.assertEqual(prefs['network.proxy.socks_port'], 1080)
        self.assertEqual(prefs['network.proxy.socks_version'], 5)
        self.assertTrue(prefs['network.proxy.socks_remote_dns'])
        self.assertEqual(prefs['network.trr.mode'], 5)

    async def test_native_cancellation_stops_browser_before_vpn_cleanup(self):
        events = []
        @asynccontextmanager
        async def network(*args, **kwargs):
            try:
                yield '/camoufox', None
            finally:
                events.append('vpn-close')
        process = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.CancelledError))
        async def stop(stopped):
            self.assertIs(stopped, process)
            events.append('browser-stopped')
        with patch('zepuppeteer.tasks.camoufox_profile.profile_network', network), \
                patch('zepuppeteer.tasks.camoufox_profile.asyncio.create_subprocess_exec',
                      AsyncMock(return_value=process)), \
                patch('zepuppeteer.tasks.camoufox_profile._stop', side_effect=stop), \
                self.assertRaises(asyncio.CancelledError):
            await launch_manual_profile(self.profile, '/camoufox')
        self.assertEqual(events, ['browser-stopped', 'vpn-close'])

    async def test_profile_creation_preview_does_not_create_files(self):
        with patch('zepuppeteer.tasks.camoufox_profile.find_camoufox', return_value=None), \
                patch('zepuppeteer.tasks.camoufox_profile.install_camoufox') as fetch, \
                redirect_stdout(io.StringIO()):
            result = await camoufox_profile('new', profiles_dir=self.root, create=True, dry_run=True)
        self.assertTrue(result.success, result.error)
        self.assertFalse((self.root / 'new').exists())
        fetch.assert_not_called()
