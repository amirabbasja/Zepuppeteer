"""Camoufox removal deletes only the selected, closed browser profile."""

from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from zepuppeteer.cli import main
from zepuppeteer.tasks.removeProfile import removeProfile


MODULE = 'zepuppeteer.tasks.removeProfile'


class RemovalFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.folder = self.root / 'account with spaces'
        self.data = self.folder / 'camoufox'
        (self.data / 'storage/default').mkdir(parents=True)
        (self.data / 'cookies.sqlite').write_bytes(b'saved login')
        (self.data / 'fingerprint.json').write_text('{"saved":"identity"}')
        (self.data / '.parentlock').touch()
        (self.data / 'storage/default/local.sqlite').write_bytes(b'local storage')
        self.manifest = self.folder / 'profile.toml'
        self.manifest.write_text('enabled=true\n[profile]\nbrave_browser_displayName="Work"\n')
        (self.folder / 'src/Default').mkdir(parents=True)
        self.brave = self.folder / 'src/Default/Cookies'
        self.brave.write_bytes(b'brave login')
        self.other = self.root / 'other/camoufox'
        self.other.mkdir(parents=True)
        (self.other / 'cookies.sqlite').write_bytes(b'other account')
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob('*') if path.is_file()}


class RemoveProfileTests(RemovalFixture, unittest.IsolatedAsyncioTestCase):
    async def test_removes_selected_camoufox_data_and_keeps_shared_account_and_other_profiles(self):
        before_manifest = self.manifest.read_bytes()
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.outputs['removed'])
        self.assertFalse(self.data.exists())
        self.assertEqual(self.manifest.read_bytes(), before_manifest)
        self.assertEqual(self.brave.read_bytes(), b'brave login')
        self.assertEqual((self.other / 'cookies.sqlite').read_bytes(), b'other account')
        self.assertFalse(list(self.folder.glob('.camoufox-removing-*')))

    async def test_preview_does_not_create_locks_or_change_any_files(self):
        (self.data / '.parentlock').unlink()
        before = self.snapshot()
        with patch(f'{MODULE}._closed_profile', side_effect=AssertionError('Must not lock a preview')):
            result = await removeProfile(self.folder.name, profiles_dir=self.root, dry_run=True)
        self.assertTrue(result.success, result.error)
        self.assertFalse(result.outputs['removed'])
        self.assertTrue(result.outputs['would_remove'])
        self.assertEqual(json.loads(self.output.getvalue())['user_data_dir'], str(self.data))
        self.assertEqual(self.snapshot(), before)

    async def test_repeat_removal_is_a_successful_noop(self):
        await removeProfile(self.folder.name, profiles_dir=self.root)
        before = self.snapshot()
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.status, 'skipped')
        self.assertFalse(result.outputs['removed'])
        self.assertEqual(self.snapshot(), before)

    async def test_bad_names_missing_profiles_and_symlinked_targets_are_rejected(self):
        (self.root / 'linked').symlink_to(self.folder, target_is_directory=True)
        alias = self.root / 'alias'
        alias.mkdir()
        (alias / 'camoufox').symlink_to(self.data, target_is_directory=True)
        for name in ('', ' ', '.', '..', '.hidden', '../other', 'a/b', 'a\\b', 'a\0b',
                     'missing', 'linked', 'alias'):
            with self.subTest(name=name):
                result = await removeProfile(name, profiles_dir=self.root)
                self.assertFalse(result.success)
                self.assertTrue((self.data / 'cookies.sqlite').is_file())
        self.assertTrue((self.other / 'cookies.sqlite').is_file())

    async def test_symlinks_inside_data_do_not_delete_external_targets(self):
        protected = self.root / 'protected'
        protected.mkdir()
        (protected / 'keep').write_bytes(b'keep')
        (self.data / 'external').symlink_to(protected, target_is_directory=True)
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertEqual((protected / 'keep').read_bytes(), b'keep')

    async def test_invalid_metadata_or_fingerprint_does_not_prevent_explicit_removal(self):
        self.manifest.write_text('[not valid TOML')
        (self.data / 'fingerprint.json').write_text('{truncated')
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertFalse(self.data.exists())
        self.assertEqual(self.manifest.read_text(), '[not valid TOML')

    async def test_failed_deletion_restores_remaining_data_at_its_original_path(self):
        before = self.snapshot()
        with patch(f'{MODULE}.shutil.rmtree', side_effect=OSError('filesystem failure')):
            result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertFalse(result.success)
        self.assertIn('filesystem failure', result.error)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.folder.glob('.camoufox-removing-*')))

    async def test_cross_device_rename_falls_back_to_locked_in_place_removal(self):
        protected = self.root / 'protected'
        protected.mkdir()
        (protected / 'keep').write_bytes(b'keep')
        (self.data / 'external').symlink_to(protected, target_is_directory=True)
        lock = self.data / ("parent.lock" if os.name == 'nt' else '.parentlock')
        unlinked = []
        original_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.parent == self.data:
                self.assertTrue(lock.exists(), 'Profile lock was removed before its data')
                unlinked.append(path)
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, 'rename', side_effect=OSError(errno.EXDEV, 'Invalid cross-device link')), \
                patch.object(Path, 'unlink', unlink):
            result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.outputs['removed'])
        self.assertFalse(self.data.exists())
        self.assertEqual(unlinked[-1], lock)
        self.assertTrue(self.manifest.is_file())
        self.assertEqual(self.brave.read_bytes(), b'brave login')
        self.assertEqual((self.other / 'cookies.sqlite').read_bytes(), b'other account')
        self.assertEqual((protected / 'keep').read_bytes(), b'keep')

    async def test_other_rename_errors_do_not_delete_in_place(self):
        before = self.snapshot()
        with patch.object(Path, 'rename', side_effect=PermissionError(errno.EACCES, 'Permission denied')), \
                patch(f'{MODULE}.shutil.rmtree') as remove:
            result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertFalse(result.success)
        self.assertIn('Permission denied', result.error)
        self.assertEqual(self.snapshot(), before)
        remove.assert_not_called()

    async def test_in_place_failure_keeps_lock_and_preserves_other_profiles(self):
        lock = self.data / ("parent.lock" if os.name == 'nt' else '.parentlock')
        with patch.object(Path, 'rename', side_effect=OSError(errno.EXDEV, 'Invalid cross-device link')), \
                patch(f'{MODULE}.shutil.rmtree', side_effect=OSError(errno.EIO, 'Removal failed')):
            result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertFalse(result.success)
        self.assertIn('Removal failed', result.error)
        self.assertTrue(lock.is_file())
        self.assertTrue(self.data.is_dir())
        self.assertTrue(self.manifest.is_file())
        self.assertEqual(self.brave.read_bytes(), b'brave login')
        self.assertEqual((self.other / 'cookies.sqlite').read_bytes(), b'other account')

    @unittest.skipUnless(os.name == 'posix', 'Requires Firefox POSIX record locks')
    async def test_profile_locked_by_another_process_is_not_deleted(self):
        script = ('import fcntl,sys; '
                  'lock=open(sys.argv[1],"r+"); fcntl.lockf(lock,fcntl.LOCK_EX); '
                  'print("locked",flush=True); sys.stdin.read(1)')
        with subprocess.Popen([sys.executable, '-c', script, str(self.data / '.parentlock')],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            try:
                self.assertEqual(process.stdout.readline().strip(), 'locked')
                before = self.snapshot()
                with patch.object(Path, 'rename', side_effect=OSError(errno.EXDEV, 'Invalid cross-device link')) as rename:
                    result = await removeProfile(self.folder.name, profiles_dir=self.root)
                    rename.assert_not_called()
                self.assertFalse(result.success)
                self.assertIn('Close Camoufox', result.error)
                self.assertEqual(self.snapshot(), before)
                self.assertTrue(self.data.is_dir())
            finally:
                process.communicate('x', timeout=5)
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertTrue(result.success, result.error)
        self.assertFalse(self.data.exists())

    @unittest.skipUnless(os.name == 'posix', 'Requires POSIX lock links')
    async def test_unknown_lock_and_symlinked_lock_are_rejected(self):
        legacy = self.data / 'lock'
        legacy.symlink_to('remote-host:1234')
        before = self.snapshot()
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertFalse(result.success)
        self.assertIn('unrecognized profile lock', result.error)
        self.assertEqual(self.snapshot(), before)
        legacy.unlink()
        (self.data / '.parentlock').unlink()
        (self.data / '.parentlock').symlink_to(self.brave)
        result = await removeProfile(self.folder.name, profiles_dir=self.root)
        self.assertFalse(result.success)
        self.assertIn('symlinked profile lock', result.error)
        self.assertEqual(self.brave.read_bytes(), b'brave login')


class RemoveProfileCLITests(RemovalFixture, unittest.TestCase):
    def test_both_command_names_remove_without_browser_display_or_telegram(self):
        for command in ('removeProfile', 'remove-profile'):
            with self.subTest(command=command), patch.dict(os.environ, {}, clear=True), \
                    patch.dict(sys.modules, {'playwright': None, 'camoufox': None}), \
                    patch('zepuppeteer.cli.find_camoufox', side_effect=AssertionError('No browser lookup')), \
                    patch('zepuppeteer.cli.discover_profiles', side_effect=AssertionError('No account discovery')), \
                    patch('zepuppeteer.telegram_bot.telegram_app_bot', side_effect=AssertionError('No listener')):
                main([command, self.folder.name, '--profiles-dir', str(self.root), '--browser', 'camoufox'])
            self.assertFalse(self.data.exists())
            self.assertTrue(self.manifest.is_file())

    def test_removed_profile_disappears_from_camoufox_listing(self):
        def names():
            output = io.StringIO()
            with redirect_stdout(output):
                main(['profiles', '--profiles-dir', str(self.root), '--browser', 'camoufox', '--names'])
            return output.getvalue().splitlines()
        self.assertIn(self.folder.name, names())
        main(['removeProfile', self.folder.name, '--profiles-dir', str(self.root)])
        self.assertEqual(names(), ['other'])

    def test_preview_and_rejected_browser_do_not_delete_data(self):
        before = self.snapshot()
        main(['removeProfile', self.folder.name, '--profiles-dir', str(self.root), '--dry-run'])
        self.assertEqual(self.snapshot(), before)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(['removeProfile', self.folder.name, '--profiles-dir', str(self.root), '--browser', 'brave'])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.snapshot(), before)
