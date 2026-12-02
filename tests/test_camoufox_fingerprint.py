"""A returning driver profile reuses its identity, including across processes."""

from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from zepuppeteer.camoufox_browser import _options
from zepuppeteer.camoufox_fingerprint import FINGERPRINT_FILE, load_fingerprint


MODULE = 'zepuppeteer.camoufox_fingerprint'
FINGERPRINT = {
    'navigator': {'userAgent': 'Mozilla/5.0 (X11; Linux x86_64; rv:158.0) Gecko/20100101 Firefox/158.0',
                  'hardwareConcurrency': 8, 'platform': 'Linux x86_64'},
    'screen': {'width': 1280, 'height': 800},
    'gpu': {'vendor': 'Intel', 'renderer': 'Intel(R) HD Graphics, or similar'},
}


class PersistentFingerprintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = self.root / 'account/camoufox'
        self.path = self.profile / FINGERPRINT_FILE

    def test_reopening_profile_reuses_identity_without_rewriting_it(self):
        self.profile.mkdir(parents=True)
        cookies = self.profile / 'cookies.sqlite'
        cookies.write_bytes(b'existing session')
        with patch(f'{MODULE}._generate', return_value=copy.deepcopy(FINGERPRINT)) as generate:
            first = load_fingerprint(self.profile, 'linux')
            saved, modified = self.path.read_bytes(), self.path.stat().st_mtime_ns
            second = load_fingerprint(self.profile, 'linux')
        generate.assert_called_once_with('linux')
        self.assertEqual(first, second)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(self.path.stat().st_mtime_ns, modified)
        self.assertEqual(cookies.read_bytes(), b'existing session')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_fresh_python_process_reads_the_same_identity(self):
        with patch(f'{MODULE}._generate', return_value=copy.deepcopy(FINGERPRINT)):
            fingerprint = load_fingerprint(self.profile, 'linux')
        expected = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
        code = ('import hashlib,json,sys; '
                'from zepuppeteer.camoufox_fingerprint import load_fingerprint; '
                'fp=load_fingerprint(sys.argv[1], "linux"); '
                'print(hashlib.sha256(json.dumps(fp,sort_keys=True).encode()).hexdigest())')
        process = subprocess.run([sys.executable, '-c', code, str(self.profile)],
                                 check=True, capture_output=True, text=True, timeout=15)
        self.assertEqual(process.stdout.strip(), expected)

    def test_accounts_generate_separate_identities(self):
        other = copy.deepcopy(FINGERPRINT)
        other['navigator']['hardwareConcurrency'] = 12
        with patch(f'{MODULE}._generate', side_effect=[copy.deepcopy(FINGERPRINT), other]) as generate:
            first = load_fingerprint(self.profile, 'linux')
            second = load_fingerprint(self.root / 'other/camoufox', 'linux')
        self.assertNotEqual(first, second)
        self.assertEqual(generate.call_count, 2)

    def test_simultaneous_first_opens_use_one_complete_identity(self):
        barrier = Barrier(2)
        def generate(_):
            barrier.wait(timeout=5)
            return {**copy.deepcopy(FINGERPRINT), 'candidate': uuid4().hex}
        with patch(f'{MODULE}._generate', side_effect=generate), ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(load_fingerprint, self.profile, 'linux') for _ in range(2)]
            identities = [future.result(timeout=10) for future in futures]
        self.assertEqual(identities[0], identities[1])
        self.assertEqual(json.loads(self.path.read_text())['fingerprint'], identities[0])
        self.assertEqual(list(self.profile.iterdir()), [self.path])

    def test_corrupt_or_incompatible_identity_is_never_rotated(self):
        self.profile.mkdir(parents=True)
        valid = {'version': 1, 'os': 'linux', 'fingerprint': FINGERPRINT}
        missing_screen = copy.deepcopy(valid)
        del missing_screen['fingerprint']['screen']
        for raw in ('{truncated', '[]', json.dumps({**valid, 'version': 99}),
                    json.dumps({**valid, 'version': True}), json.dumps({**valid, 'os': 'macos'}),
                    json.dumps({**valid, 'fingerprint': {}}), json.dumps(missing_screen),
                    json.dumps({**valid, 'unexpected': float('nan')})):
            with self.subTest(raw=raw), patch(f'{MODULE}._generate') as generate:
                self.path.write_text(raw)
                with self.assertRaisesRegex(ValueError, 'saved Camoufox fingerprint'):
                    load_fingerprint(self.profile, 'linux')
                self.assertEqual(self.path.read_text(), raw)
                generate.assert_not_called()

    def test_symlinked_identity_is_not_loaded_or_replaced(self):
        self.profile.mkdir(parents=True)
        target = self.root / 'elsewhere.json'
        target.write_text('private file')
        self.path.symlink_to(target)
        with patch(f'{MODULE}._generate') as generate, self.assertRaisesRegex(ValueError, 'symlinked'):
            load_fingerprint(self.profile, 'linux')
        self.assertEqual(target.read_text(), 'private file')
        generate.assert_not_called()

    def test_failed_publication_cleans_temporary_file_and_does_not_launch(self):
        with patch(f'{MODULE}._generate', return_value=copy.deepcopy(FINGERPRINT)), \
                patch(f'{MODULE}.os.link', side_effect=OSError('disk failure')), \
                patch('camoufox.utils.launch_options') as launch, \
                self.assertRaisesRegex(OSError, 'disk failure'):
            _options(user_data_dir=str(self.profile), os='linux', headless=False)
        self.assertEqual(list(self.profile.iterdir()), [])
        launch.assert_not_called()

    def test_launcher_reuses_saved_identity_but_refreshes_runtime_options(self):
        captures = []
        def options(**kwargs):
            captures.append(copy.deepcopy(kwargs))
            # A library may mutate its input; that must not change the saved file.
            kwargs['fingerprint']['navigator']['hardwareConcurrency'] = 999
            return kwargs
        with patch(f'{MODULE}._generate', return_value=copy.deepcopy(FINGERPRINT)) as generate, \
                patch('camoufox.utils.launch_options', side_effect=options):
            _options(user_data_dir=str(self.profile), os='linux', executable_path='/browser/v1', headless=False)
            saved = self.path.read_bytes()
            _options(user_data_dir=str(self.profile), os='linux', executable_path='/browser/v2', headless=False,
                     proxy={'server': 'socks5://127.0.0.1:1080'})
        generate.assert_called_once()
        self.assertEqual([call['fingerprint'] for call in captures], [FINGERPRINT, FINGERPRINT])
        self.assertEqual(captures[1]['executable_path'], '/browser/v2')
        self.assertEqual(captures[1]['proxy']['server'], 'socks5://127.0.0.1:1080')
        self.assertIs(captures[1]['headless'], False)
        self.assertEqual(self.path.read_bytes(), saved)
