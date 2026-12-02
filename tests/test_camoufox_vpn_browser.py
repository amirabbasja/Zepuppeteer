"""Launch visible Camoufox through the descriptor-closing VPN transport bridge."""

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from zepuppeteer.camoufox_browser import find_camoufox


CAMOUFOX = find_camoufox()
CHILD = r'''
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from playwright.async_api import async_playwright
from zepuppeteer.camoufox_browser import launch_context
from zepuppeteer.models import Profile
from zepuppeteer.vpn_browser import vpn_executable

async def main():
    binary, directory = sys.argv[1:]
    root = Path(directory)
    prefix = root / 'close inherited descriptors'
    prefix.write_text(f'#!{sys.executable}\nimport os,sys\nos.closerange(3,256)\nos.execv(sys.argv[1],sys.argv[1:])\n')
    prefix.chmod(0o700)
    # Exercise the same descriptor closure as sudo, without requiring root or
    # making network changes. All browser content is a local fixture.
    route = SimpleNamespace(prefix=[str(prefix)], namespace_path=Path('/proc/self/ns/net'),
                            browser_args=['--chromium-only-route-flag'], protocol='wireguard')
    async with async_playwright() as playwright:
        with vpn_executable(binary, route, browser_args=[]) as wrapper:
            wrapper_directory = Path(wrapper).parent
            context = await launch_context(playwright, binary, Profile('fixture', root / 'camoufox'),
                                           routed_executable=wrapper, route=route)
            try:
                page = context.pages[0]
                await page.set_content("""
                    <form onsubmit="event.preventDefault(); document.querySelector('output').textContent = this.elements.message.value">
                      <input name="message" aria-label="Message">
                      <button>Send</button>
                      <output></output>
                    </form>
                """)
                await page.get_by_label('Message').fill('Camoufox pipe connected')
                await page.get_by_role('button', name='Send').click()
                assert await page.locator('output').inner_text() == 'Camoufox pipe connected'
            finally:
                await context.close()
        assert not wrapper_directory.exists(), 'VPN bridge files were not cleaned up'
asyncio.run(main())
'''


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() != 0 and CAMOUFOX
                     and importlib.util.find_spec('playwright')
                     and (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')),
                     'Requires Linux, a non-root desktop, Camoufox, and Playwright')
class CamoufoxVPNBrowserTests(unittest.TestCase):
    def test_visible_camoufox_connects_through_descriptor_closing_prefix(self):
        with tempfile.TemporaryDirectory(prefix='zepuppeteer-camoufox-vpn-test-') as temporary:
            process = subprocess.run([sys.executable, '-c', CHILD, CAMOUFOX, temporary],
                                     text=True, capture_output=True, timeout=120)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
