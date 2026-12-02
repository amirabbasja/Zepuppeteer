"""Visible Camoufox startup retains cookies without restoring previous tabs."""

import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest

from zepuppeteer.camoufox_browser import find_camoufox, launch_context
from zepuppeteer.models import Profile

CAMOUFOX = find_camoufox()


@unittest.skipUnless((os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
                     and CAMOUFOX and importlib.util.find_spec('playwright'),
                     'Requires Camoufox, Playwright, and a desktop display')
class BlankStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_tabs_are_not_restored_and_cookie_survives(self):
        from playwright.async_api import async_playwright

        with tempfile.TemporaryDirectory(prefix='zepuppeteer-startup-') as temporary:
            profile = Profile('startup-test', Path(temporary) / 'camoufox')
            async with async_playwright() as playwright:
                context = await launch_context(playwright, CAMOUFOX, profile)
                try:
                    await (await context.new_page()).goto('data:text/html,<title>Old tab</title>')
                    await context.add_cookies([{'name': 'saved-session', 'value': 'kept',
                        'url': 'https://startup.example.test', 'expires': time.time() + 3600}])
                finally:
                    await context.close()
                context = await launch_context(playwright, CAMOUFOX, profile)
                try:
                    self.assertFalse(any('Old%20tab' in page.url or 'Old tab' in page.url for page in context.pages))
                    self.assertTrue(any(cookie['name'] == 'saved-session' and cookie['value'] == 'kept'
                                        for cookie in await context.cookies()))
                finally:
                    await context.close()
