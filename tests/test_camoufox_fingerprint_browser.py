"""Measure a returning profile in separate, visible Camoufox processes."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from zepuppeteer.camoufox_browser import find_camoufox
from zepuppeteer.camoufox_fingerprint import FINGERPRINT_FILE


CAMOUFOX = find_camoufox()
CHILD = r'''
import asyncio
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch
from playwright.async_api import async_playwright
import zepuppeteer.camoufox_browser as driver
from zepuppeteer.models import Profile

async def main():
    binary, directory, output = sys.argv[1:]
    captured = {}
    original = driver._options
    def options(**kwargs):
        result = original(**kwargs)
        assert result['headless'] is False
        chunks = {key: value for key, value in result['env'].items() if key.startswith('CAMOU_CONFIG_')}
        captured['config'] = json.loads(''.join(chunks[key] for key in sorted(chunks, key=lambda key: int(key.rsplit('_', 1)[1]))))
        return result
    async with async_playwright() as playwright:
        with patch('playwright.sync_api.sync_playwright',
                   side_effect=AssertionError('Launch options must not open a GPU-probe browser')), \
                patch.object(driver, '_options', side_effect=options):
            browser = await driver.launch_context(playwright, binary, Profile('identity', Path(directory)))
        try:
            async def respond(route):
                await route.fulfill(content_type='text/html', body='<title>Local fingerprint fixture</title>')
            await browser.route('**/*', respond)
            page = await browser.new_page()
            await page.goto('https://identity.example.test/')
            captured['observed'] = await page.evaluate("""mw:async () => {
                await document.fonts.ready;
                const canvas = document.createElement('canvas');
                canvas.width = 240; canvas.height = 60;
                const drawing = canvas.getContext('2d');
                drawing.fillStyle = '#4a6f89'; drawing.fillRect(0, 0, 240, 60);
                drawing.fillStyle = '#f0e8dc'; drawing.font = '18px sans-serif';
                drawing.fillText('Persistent driver identity', 3, 28);
                const bytes = drawing.getImageData(0, 0, 240, 60).data;
                const digest = await crypto.subtle.digest('SHA-256', bytes);
                const webgl = document.createElement('canvas').getContext('webgl');
                const debug = webgl?.getExtension('WEBGL_debug_renderer_info');
                return {
                    userAgent: navigator.userAgent, platform: navigator.platform,
                    oscpu: navigator.oscpu, cores: navigator.hardwareConcurrency,
                    language: navigator.language, languages: [...navigator.languages],
                    touchPoints: navigator.maxTouchPoints,
                    screen: [screen.width, screen.height, screen.availWidth, screen.availHeight,
                             screen.colorDepth, screen.pixelDepth],
                    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                    webgl: debug ? [webgl.getParameter(debug.UNMASKED_VENDOR_WEBGL),
                                     webgl.getParameter(debug.UNMASKED_RENDERER_WEBGL)] : null,
                    canvasPixels: [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, '0')).join('')
                };
            }""")
            captured['saved_cookie'] = any(cookie['name'] == 'identity-session' and cookie['value'] == 'kept'
                                          for cookie in await browser.cookies())
            await browser.add_cookies([{'name': 'identity-session', 'value': 'kept',
                'url': 'https://identity.example.test/', 'expires': time.time() + 3600}])
        finally:
            await browser.close()
    Path(output).write_text(json.dumps(captured), encoding='utf-8')
asyncio.run(main())
'''


@unittest.skipUnless(CAMOUFOX and importlib.util.find_spec('playwright')
                     and (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')),
                     'Requires Camoufox, Playwright, and a desktop display')
class FingerprintBrowserTests(unittest.TestCase):
    def test_identity_and_cookies_survive_browser_and_python_restarts(self):
        with tempfile.TemporaryDirectory(prefix='zepuppeteer-stable-identity-') as temporary:
            root = Path(temporary)
            profile = root / 'account/camoufox'
            reports = []
            for number in range(2):
                output = root / f'launch-{number}.json'
                process = subprocess.run([sys.executable, '-c', CHILD, CAMOUFOX, str(profile), str(output)],
                                         text=True, capture_output=True, timeout=180)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                reports.append(json.loads(output.read_text()))
                if number == 0:
                    saved = (profile / FINGERPRINT_FILE).read_bytes()
                else:
                    self.assertEqual((profile / FINGERPRINT_FILE).read_bytes(), saved)
            self.assertEqual(reports[0]['config'], reports[1]['config'])
            self.assertEqual(reports[0]['observed'], reports[1]['observed'])
            self.assertFalse(reports[0]['saved_cookie'])
            self.assertTrue(reports[1]['saved_cookie'])
