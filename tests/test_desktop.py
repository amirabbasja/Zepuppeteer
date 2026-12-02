"""Native browser ownership and local screenshot smoke coverage."""

import asyncio
import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from zepuppeteer.camoufox_browser import find_camoufox
from zepuppeteer.desktop import DesktopBrowser, DesktopScreen, owned_process
from zepuppeteer.models import NeedsAttention, Profile


class DesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch('zepuppeteer.desktop.profile_options',
            AsyncMock(return_value={'env': {'TEST_NATIVE': 'yes'}, 'args': []})))

    def test_browser_remains_owned_when_vpn_helper_changes_its_process_group(self):
        status = {'/proc/300/stat': '300 (brave) S 200 300 100',
                  '/proc/200/stat': '200 (vpn helper) S 100 200 100'}
        with patch('zepuppeteer.desktop.os.getpgid', return_value=300), \
                patch.object(Path, 'read_text', autospec=True, side_effect=lambda path: status[str(path)]):
            self.assertTrue(owned_process(300, 100))

    async def test_no_display_fails_without_launching_a_browser(self):
        with patch.dict(os.environ, {}, clear=True), patch('zepuppeteer.desktop.asyncio.create_subprocess_exec', AsyncMock()) as launch:
            with self.assertRaisesRegex(NeedsAttention, 'X11'):
                await DesktopBrowser.open('/camoufox', Profile('test', Path('/tmp/test-desktop-profile')))
        launch.assert_not_awaited()

    async def test_owned_browser_closes_before_desktop_lock_is_released(self):
        process = SimpleNamespace(pid=123456, wait=AsyncMock(return_value=0))
        screen, lock = Mock(), Mock()
        with patch('zepuppeteer.desktop.os.killpg') as kill:
            await DesktopBrowser(process, screen, lock).close()
        kill.assert_called_once()
        process.wait.assert_awaited_once()
        screen.close.assert_called_once()
        lock.close.assert_called_once()

    async def test_focus_is_verified_before_keyboard_input(self):
        screen = SimpleNamespace(activate=Mock(side_effect=NeedsAttention('Wrong active window')), act=Mock())
        browser = DesktopBrowser(SimpleNamespace(pid=123456, returncode=None), screen, Mock())
        with self.assertRaisesRegex(NeedsAttention, 'Wrong active window'):
            await browser.act({'action': 'hotkey', 'keys': ['ctrl', 'l']})
        screen.act.assert_not_called()

    async def test_focus_is_verified_before_clipboard_access(self):
        screen = SimpleNamespace(activate=Mock(side_effect=NeedsAttention('Wrong active window')),
                                 clear_clipboard=Mock(), read_clipboard=Mock())
        browser = DesktopBrowser(SimpleNamespace(pid=123456, returncode=None), screen, Mock())
        for operation in (browser.clear_clipboard, browser.read_clipboard):
            with self.assertRaisesRegex(NeedsAttention, 'Wrong active window'):
                await operation()
        screen.clear_clipboard.assert_not_called()
        screen.read_clipboard.assert_not_called()

    async def test_deliberate_hover_is_preserved_until_the_next_action(self):
        screen = SimpleNamespace(activate=Mock(), act=Mock(), capture=Mock(return_value=(800, 600)))
        browser = DesktopBrowser(SimpleNamespace(pid=123456, returncode=None), screen, Mock())
        await browser.act({'action': 'move', 'x': 200, 'y': 200})
        await browser.capture('hover.png')
        screen.capture.assert_called_with('hover.png', preserve_hover=True)
        await browser.act({'action': 'hotkey', 'keys': ['esc']})
        await browser.capture('status.png')
        screen.capture.assert_called_with('status.png', preserve_hover=False)

    async def test_native_command_has_no_browser_automation_connection(self):
        process = SimpleNamespace(pid=123456, returncode=None, wait=AsyncMock(return_value=0))
        screen = Mock()
        with patch('zepuppeteer.desktop.DesktopScreen', return_value=screen), \
                patch('zepuppeteer.desktop.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as launch, \
                patch('zepuppeteer.desktop.os.killpg'):
            browser = await DesktopBrowser.open('/camoufox', Profile('test', Path('/tmp/test-desktop-profile')),
                                                 routed_executable='/vpn-wrapper')
            await browser.close()
        command = launch.call_args.args
        self.assertEqual(command[0], '/vpn-wrapper')
        self.assertIn('-profile', command)
        self.assertFalse(any('remote-debugging' in item or 'juggler' in item or 'headless' in item for item in command))
        self.assertEqual(launch.call_args.kwargs['env'], {'TEST_NATIVE': 'yes'})
        self.assertTrue(launch.call_args.kwargs['start_new_session'])


@unittest.skipUnless(importlib.util.find_spec('Xlib'), 'Requires the human-mode python-xlib dependency')
class ClipboardTests(unittest.TestCase):
    def screen(self):
        screen = object.__new__(DesktopScreen)
        screen.display = Mock()
        atoms = {'CLIPBOARD': 1, 'UTF8_STRING': 2, 'INCR': 3, 'ZEPUPPETEER_CLIPBOARD': 4}
        screen.display.intern_atom.side_effect = atoms.__getitem__
        window = Mock()
        screen.display.screen.return_value.root.create_window.return_value = window
        screen.display.get_selection_owner.return_value = object()
        return screen, window

    def events(self, screen, events):
        screen.display.pending_events.side_effect = lambda: len(events)
        screen.display.next_event.side_effect = lambda: events.pop(0)

    def test_native_selection_returns_utf8_text(self):
        from Xlib import X
        screen, window = self.screen()
        self.events(screen, [SimpleNamespace(type=X.SelectionNotify, requestor=window, property=4)])
        window.get_full_property.return_value = SimpleNamespace(property_type=2, value='epoch 2 ✓'.encode())
        self.assertEqual(screen.read_clipboard(), 'epoch 2 ✓')
        window.destroy.assert_called_once()

    def test_large_incremental_selection_reassembles_utf8_across_chunks(self):
        from Xlib import X
        screen, window = self.screen()
        data = 'epoch 2 ✓'.encode()
        self.events(screen, [SimpleNamespace(type=X.SelectionNotify, requestor=window, property=4),
            *[SimpleNamespace(type=X.PropertyNotify, window=window, atom=4, state=X.PropertyNewValue)
              for _ in range(3)]])
        window.get_full_property.side_effect = [SimpleNamespace(property_type=3, value=[len(data)]),
            SimpleNamespace(value=data[:-1]), SimpleNamespace(value=data[-1:]), SimpleNamespace(value=b'')]
        self.assertEqual(screen.read_clipboard(), data.decode())
        self.assertEqual(window.delete_property.call_count, 4)

    def test_failed_copy_cannot_read_the_empty_selection_or_previous_clipboard(self):
        screen, empty = self.screen()
        receiver = Mock()
        screen.display.screen.return_value.root.create_window.side_effect = [empty, receiver]
        screen.clear_clipboard()
        screen.display.get_selection_owner.return_value = empty
        self.events(screen, [])
        with patch('zepuppeteer.desktop.time.monotonic', side_effect=[0, 0, 0, 6]), \
                patch('zepuppeteer.desktop.select.select'):
            with self.assertRaisesRegex(NeedsAttention, 'fresh clipboard'):
                screen.read_clipboard()
        receiver.convert_selection.assert_not_called()
        empty.destroy.assert_called_once()
        receiver.destroy.assert_called_once()


@unittest.skipUnless(os.environ.get('DISPLAY') and find_camoufox() and importlib.util.find_spec('pyautogui'),
                     'Requires native Camoufox, desktop extra, and an X11 display')
class DesktopBrowserSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_camoufox_can_navigate_and_capture_pixels_without_a_driver(self):
        from PIL import Image
        with tempfile.TemporaryDirectory(prefix='zepuppeteer-native-smoke-') as directory:
            root = Path(directory)
            fixture = root / 'fixture.html'
            fixture.write_text('<title>Native desktop fixture</title>'
                '<style>#saved{display:none}#saved:target{display:block}</style>'
                '<body style="background:rgb(10,200,30)"><pre style="background:white;color:black;'
                'font:24px monospace;padding:24px;width:500px">#config\n\n#training-1\n\n#cleanup</pre>'
                '<a href="#saved" style="display:inline-block;background:white;color:black;'
                'padding:20px;font:24px monospace;border:4px solid navy">Save</a>'
                '<h2 id="saved" style="background:rgb(240,20,180);color:black;font:28px monospace;padding:8px">Saved</h2></body>')
            browser = await DesktopBrowser.open(find_camoufox(), Profile('native-test', root / 'browser'))
            try:
                await browser.act({'action': 'hotkey', 'keys': ['ctrl', 'l']})
                await browser.act({'action': 'type', 'text': fixture.as_uri()})
                await browser.act({'action': 'hotkey', 'keys': ['enter']})
                screenshot = root / 'desktop.png'
                for _ in range(30):
                    await asyncio.sleep(0.2)
                    width, height = await browser.capture(screenshot)
                    with Image.open(screenshot) as image:
                        green = sum(1 for pixel in image.convert('RGB').resize((80, 60)).getdata()
                                    if pixel[0] < 30 and pixel[1] > 170 and pixel[2] < 60)
                    if green > 500:
                        break
                self.assertGreater(width, 0)
                self.assertGreater(height, 0)
                if green <= 500:
                    import shutil
                    shutil.copy2(screenshot, '/tmp/zepuppeteer-native-last.png')
                self.assertGreater(green, 500, 'The native browser did not visibly load the static local fixture.')
                from zepuppeteer.tasks.colab_human.screen import ScreenshotReader, ButtonImages, ROOT, unique
                if (ROOT / 'data/ocr/usr/bin/tesseract').exists():
                    reader = ScreenshotReader(browser, root / 'ocr')
                    frame = await reader.capture()
                    import shutil
                    shutil.copy2(frame.path, '/tmp/zepuppeteer-native-ocr.png')
                    self.assertEqual(len(frame.markers('#config')), 1, frame.text)
                    # Prepare a reference crop from this fixture's distinctive
                    # navy outline, like the button crops supplied by the user.
                    # Button text itself does not need to be readable by OCR.
                    import cv2
                    import numpy as np
                    with Image.open(frame.path) as image:
                        pixels = np.asarray(image.convert('RGB'))
                        mask = ((pixels[:, :, 0] < 10) & (pixels[:, :, 1] < 10) &
                                (pixels[:, :, 2] > 110) & (pixels[:, :, 2] < 150)).astype('uint8') * 255
                        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                        boxes = [cv2.boundingRect(contour) for contour in contours]
                        boxes = [(x, y, w, h) for x, y, w, h in boxes if y > 150 and w > 60 and h > 40]
                        self.assertEqual(len(boxes), 1)
                        x, y, w, h = boxes[0]
                        image.crop((x - 4, y - 4, x + w + 4, y + h + 4)).save(root / 'save.png')
                    button = unique(ButtonImages(root).find(frame, 'save'), 'Save image')
                    await browser.act({'action': 'click', 'x': button.center[0], 'y': button.center[1]})
                    for _ in range(10):
                        await asyncio.sleep(0.2)
                        await browser.capture(screenshot)
                        with Image.open(screenshot) as image:
                            saved_pixels = sum(1 for pixel in image.convert('RGB').resize((80, 60)).getdata()
                                               if pixel[0] > 210 and pixel[1] < 60 and 150 < pixel[2] < 210)
                        if saved_pixels > 25:
                            break
                    if saved_pixels <= 25:
                        shutil.copy2(screenshot, '/tmp/zepuppeteer-native-after-click.png')
                    # CSS :target reveals this panel only after the link is
                    # activated. Verify the rendered result directly; Firefox
                    # need not expose its file URL in the unfocused address bar.
                    self.assertGreater(saved_pixels, 25, 'The matched native click did not reveal Saved.')
                await browser.clear_clipboard()
                await browser.act({'action': 'hotkey', 'keys': ['ctrl', 'a']})
                await browser.act({'action': 'hotkey', 'keys': ['ctrl', 'c']})
                copied = await browser.read_clipboard()
                self.assertIn('#training-1', copied)
                self.assertIn('#cleanup', copied)
                await browser.act({'action': 'hotkey', 'keys': ['esc']})
            finally:
                await browser.close()
