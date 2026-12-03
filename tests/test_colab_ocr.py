"""Local OCR/image matching and state-transition tests without a Google account."""

import asyncio
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from PIL import Image, ImageDraw, ImageFont

from zepuppeteer.models import NeedsAttention, SignInRequired
from zepuppeteer.tasks.colab_human.screen import Box, ButtonImages, Frame, ROOT, ScreenshotReader, Word, unique
from zepuppeteer.tasks.colab_human.ocr import ColabOCR


class ImageFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.image = Image.new('RGB', (800, 600), 'white')
        draw = ImageDraw.Draw(self.image)
        draw.rectangle((60, 160, 120, 210), fill='#e2e7ff', outline='#152969', width=3)
        draw.polygon([(80, 172), (80, 197), (104, 184)], fill='#152969')
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf', 24)
        draw.text((175, 170), '#config', font=font, fill='black')
        draw.text((175, 310), '#training-1', font=font, fill='black')
        draw.text((175, 450), '#training-10', font=font, fill='black')
        self.path = self.root / 'screen.png'
        self.image.save(self.path)
        self.image.crop((60, 160, 121, 211)).save(self.root / 'cell_run.png')
        self.frame = Frame(self.path, self.image.size, [])


class MatchingTests(ImageFixture, unittest.TestCase):
    def test_default_reference_images_live_in_the_human_src_directory(self):
        ctx = SimpleNamespace(browser=SimpleNamespace(), artifact_dir=self.root,
                              profile=SimpleNamespace(manifest_path=self.root / 'profile.toml'))
        with patch('zepuppeteer.tasks.colab_human.ocr.ScreenshotReader'):
            controller = ColabOCR(ctx, {}, 'verify')
        self.assertEqual(controller.images.directory, ROOT / 'zepuppeteer/tasks/colab_human/src')
        self.assertTrue(controller.images.directory.is_dir())

    def test_supplied_crop_finds_exact_screen_coordinates(self):
        matches = ButtonImages(self.root).find(self.frame, 'cell_run')
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].center, (90, 185))
        self.assertEqual(ButtonImages(self.root).find(self.frame, 'cell_run', Box(200, 0, 400, 600)), [])

    def test_repeated_buttons_are_ambiguous_until_scoped_to_a_cell(self):
        self.image.paste(self.image.crop((60, 160, 121, 211)), (60, 300))
        self.image.save(self.path)
        images = ButtonImages(self.root)
        with self.assertRaisesRegex(NeedsAttention, 'found 2'):
            unique(images.find(self.frame, 'cell_run'), 'Run button')
        self.assertEqual(len(images.find(self.frame, 'cell_run', Box(0, 140, 170, 100))), 1)

    def test_flat_crops_are_rejected_instead_of_matching_everywhere(self):
        Image.new('RGB', (20, 20), 'red').save(self.root / 'flat.png')
        with self.assertRaisesRegex(NeedsAttention, 'distinctive'):
            ButtonImages(self.root).find(self.frame, 'flat')

    def test_ocr_marker_matching_is_exact_and_does_not_confuse_training_1_with_10(self):
        words = [Word('#training-1', Box(100, 100, 120, 20), 99, (1, 1, 1)),
                 Word('#training-10', Box(100, 200, 130, 20), 99, (2, 1, 1))]
        frame = Frame(self.path, (800, 600), words)
        self.assertEqual([box.top for box in frame.markers('#training-1')], [100])
        self.assertEqual(frame.find_text('#training-1')[0].top, 100)

    def test_hovered_run_icon_does_not_hide_or_shift_the_source_marker(self):
        marker = Box(224, 394, 58, 14)
        before = Frame(self.path, (1600, 1000), [Word('#config', marker, 99, (1, 1, 1))])
        after = Frame(self.path, (1600, 1000), [
            Word('©', Box(189, 392, 18, 18), 99, (1, 1, 1)),
            Word('#config', marker, 99, (1, 1, 1))])
        self.assertEqual(before.markers('#config'), [marker])
        self.assertEqual(after.markers('#config'), [marker])

    def test_gutter_handling_does_not_accept_a_marker_after_source_code_or_extra_text(self):
        for prefix in ('value', 'print(1)', '#note'):
            frame = Frame(self.path, (800, 600), [
                Word(prefix, Box(180, 200, 60, 20), 99, (1, 1, 1)),
                Word('#config', Box(270, 200, 100, 20), 99, (1, 1, 1))])
            self.assertEqual(frame.markers('#config'), [])
        frame = Frame(self.path, (800, 600), [
            Word('©', Box(150, 200, 20, 20), 99, (1, 1, 1)),
            Word('#config', Box(180, 200, 90, 20), 99, (1, 1, 1)),
            Word('extra', Box(280, 200, 60, 20), 99, (1, 1, 1))])
        self.assertEqual(frame.markers('#config'), [])

    def test_status_tag_identifies_the_training_source_header(self):
        frame = Frame(self.path, (800, 600), [
            Word('#training-5', Box(180, 200, 110, 20), 99, (1, 1, 1)),
            Word('::status', Box(290, 200, 80, 20), 99, (1, 1, 1)),
            Word('status', Box(180, 300, 80, 20), 99, (2, 1, 1)),
            Word('print("::status")', Box(180, 400, 180, 20), 99, (3, 1, 1))])
        self.assertEqual(frame.markers('::status'), [Box(180, 200, 190, 20)])


class HoverSourceTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def locate(self, change=None):
        marker = Box(175, 170, 100, 28)
        before = Frame(self.path, self.image.size, [Word('#config', marker, 99, (1, 1, 1))])
        after_image = self.image.copy()
        # A newly visible gutter control can make OCR omit the source marker.
        draw = ImageDraw.Draw(after_image)
        draw.ellipse((130, 168, 155, 193), fill='black')
        if change:
            change(draw)
        after_path = self.root / 'hover.png'
        after_image.save(after_path)
        after = Frame(after_path, after_image.size, [])
        controller = object.__new__(ColabOCR)
        controller.frame = before
        controller.find_cell = AsyncMock(return_value=marker)
        controller.act = AsyncMock()
        async def look():
            controller.frame = after
            return after
        controller.look = look
        return await controller.locate_cell_controls('#config'), controller, after

    async def test_hover_recovers_ocr_omission_only_from_identical_source_pixels(self):
        marker, controller, frame = await self.locate()
        self.assertEqual(marker, Box(175, 170, 100, 28))
        self.assertIs(controller.frame, frame)
        self.assertEqual(controller.act.await_args.args[0]['action'], 'move')

    async def test_changed_marker_or_trailing_source_prevents_clicks(self):
        for x in (180, 400):
            with self.subTest(x=x), self.assertRaisesRegex(NeedsAttention, 'no Run control was clicked'):
                await self.locate(lambda draw: draw.rectangle((x, 175, x + 10, 185), fill='black'))

    async def test_missing_screenshot_never_confirms_an_unchanged_line(self):
        frame = Frame(self.root / 'missing.png', self.image.size, [])
        self.assertFalse(frame.source_line_unchanged(self.frame, Box(175, 170, 100, 28)))

    @unittest.skipUnless(all((ROOT / 'zepuppeteer/tasks/colab_human/src' / name).exists()
                             for name in ('cell_run.png', 'cell_complete.png')),
                         'Requires user-provided Colab reference images')
    async def test_recorded_cleanup_hover_failure_reaches_fresh_completion(self):
        # Cropped from the failed run: hovering exposed Run and made OCR omit
        # #cleanup, although the source line itself had not changed.
        fixtures = Path(__file__).parent / 'fixtures/colab_human'
        marker = Box(88, 15, 66, 14)
        before = Frame(fixtures / 'cleanup-before-hover.png', (800, 60),
                       [Word('#cleanup', marker, 86, (1, 1, 1))])
        after = Frame(fixtures / 'cleanup-after-hover.png', (800, 60), [])
        visible = Frame(after.path, after.size, before.words)
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace(act=AsyncMock())
        controller.settings = {'notebook_url': 'https://colab.research.google.com/drive/test'}
        controller.images = ButtonImages(ROOT / 'zepuppeteer/tasks/colab_human/src')
        controller.reader = SimpleNamespace(directory=self.root,
            capture=AsyncMock(side_effect=[after, visible, visible]))
        controller.frame = before
        controller.find_cell = AsyncMock(return_value=marker)
        # Completion transitions are covered separately; use the real recorded
        # pixels and supplied Run crop for marker recovery and the actual click.
        controller.counter = Mock(side_effect=['8', '8', '9'])
        controller.cell_state = Mock(side_effect=['running', 'complete'])
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            result = await controller.run_cell('#cleanup', wait_for_completion=True)
        self.assertEqual(result, 'completed')
        self.assertEqual(controller.browser._ocr_cleanup_completed, controller.settings['notebook_url'])
        self.assertEqual(controller.browser.act.await_args_list, [
            call({'action': 'move', 'x': 121, 'y': 22}),
            call({'action': 'click', 'x': 64, 'y': 21})])
        controller.find_cell.assert_awaited_once_with('#cleanup')


@unittest.skipUnless(all((ROOT / 'zepuppeteer/tasks/colab_human/src' / name).exists()
                        for name in ('cell_run.png', 'cell_error.png')),
                     'Requires user-provided Run button images')
class RunControlTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def test_red_run_control_can_be_clicked_without_rejecting_the_old_error(self):
        image = Image.new('RGB', (800, 600), 'white')
        for name in ('cell_run', 'cell_error'):
            source = ROOT / 'zepuppeteer/tasks/colab_human/src' / (name + '.png')
            shutil.copyfile(source, self.root / (name + '.png'))
        with Image.open(self.root / 'cell_error.png') as reference:
            image.paste(reference.convert('RGB'), (180, 200))
            control = Box(180, 200, reference.width, reference.height)
        image.save(self.path)
        controller = object.__new__(ColabOCR)
        controller.images = ButtonImages(self.root)
        controller.act = AsyncMock()
        frame = Frame(self.path, image.size, [])
        selected = await controller.button('cell_run', Box(150, 180, 100, 100), frame,
                                           alternatives=('cell_error',))
        self.assertTrue(selected.inside(control))
        controller.act.assert_awaited_once()
        self.assertEqual(controller.act.await_args.args[1], 'cell_run')


@unittest.skipUnless((ROOT / 'zepuppeteer/tasks/colab_human/src/run_all.png').exists(),
                     'Requires user-provided Run all image')
class RunAllTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def test_startup_clicks_the_supplied_run_all_crop_once_without_visiting_cells(self):
        image = Image.new('RGB', (1600, 1000), 'white')
        with Image.open(ROOT / 'zepuppeteer/tasks/colab_human/src/run_all.png') as reference:
            reference.save(self.root / 'run_all.png')
            image.paste(reference.convert('RGB'), (323, 200))
            expected = {'action': 'click', 'x': 323 + reference.width // 2,
                        'y': 200 + reference.height // 2}
        image.save(self.path)
        frame = Frame(self.path, image.size, [])
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace(act=AsyncMock())
        controller.reader = SimpleNamespace(directory=self.root, capture=AsyncMock(return_value=frame))
        controller.images = ButtonImages(self.root)
        controller.frame = None
        controller.open_verified = AsyncMock()
        controller.find_cell = AsyncMock(side_effect=AssertionError('Startup must not visit cells'))
        controller.run_cell = AsyncMock(side_effect=AssertionError('Startup must not run cells individually'))
        controller.cell_state = Mock(side_effect=AssertionError('Startup must not inspect cells'))
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()) as sleep:
            result = await controller.stage('run-all')
        self.assertTrue(result['run_all_clicked'])
        controller.browser.act.assert_awaited_once_with(expected)
        self.assertEqual(sleep.await_args_list, [call(2), call(30)])
        controller.reader.capture.assert_awaited_once()
        controller.find_cell.assert_not_awaited()
        controller.run_cell.assert_not_awaited()
        controller.cell_state.assert_not_called()


@unittest.skipUnless(all((ROOT / 'zepuppeteer/tasks/colab_human/src' / name).exists()
                        for name in ('cell_details.png', 'cell_view_output.png')),
                     'Requires user-provided cell output controls')
class StatusOutputTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    def controller(self, output='epoch 5: training active'):
        marker = Box(224, 400, 180, 20)
        frames = []
        for name, x, y in (('cell_details', 1100, 380), ('cell_view_output', 1100, 500)):
            image = Image.new('RGB', (1600, 1000), 'white')
            with Image.open(ROOT / 'zepuppeteer/tasks/colab_human/src' / (name + '.png')) as reference:
                reference.save(self.root / (name + '.png'))
                image.paste(reference.convert('RGB'), (x, y))
                # A second generic ellipsis in the browser toolbar must be
                # excluded when choosing this cell's details menu.
                if name == 'cell_details':
                    image.paste(reference.convert('RGB'), (1500, 80))
            path = self.root / (name + '-screen.png')
            image.save(path)
            frames.append(Frame(path, image.size, [Word('#training-5::status', marker, 99, (1, 1, 1))]))
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace(act=AsyncMock(), clear_clipboard=AsyncMock(),
                                             read_clipboard=AsyncMock(return_value=output))
        controller.reader = SimpleNamespace(directory=self.root, capture=AsyncMock(side_effect=frames))
        controller.images = ButtonImages(self.root)
        controller.frame = frames[0]
        controller.find_cell = AsyncMock(return_value=marker)
        return controller

    async def test_status_is_copied_from_fullscreen_and_escape_restores_the_notebook(self):
        controller = self.controller()
        events = []
        controller.browser.clear_clipboard.side_effect = lambda: events.append('clear')
        controller.browser.read_clipboard.side_effect = lambda: events.append('read') or 'epoch 5: training active'
        controller.browser.act.side_effect = lambda action: events.append(action)
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()) as sleep:
            text = await controller.training_status()
        self.assertEqual(text, 'epoch 5: training active')
        controller.find_cell.assert_awaited_once_with('::status')
        actions = [event for event in events if isinstance(event, dict)]
        self.assertEqual(len([action for action in actions if action['action'] == 'click']), 3)
        self.assertEqual(events[-5:], ['clear', {'action': 'hotkey', 'keys': ['ctrl', 'a']},
                                      {'action': 'hotkey', 'keys': ['ctrl', 'c']}, 'read',
                                      {'action': 'hotkey', 'keys': ['esc']}])
        self.assertEqual(sleep.await_args_list.count(call(2)), 3)
        # Only the active cell and its open menu were captured, never the
        # fullscreen output after choosing View output fullscreen.
        self.assertEqual(controller.reader.capture.await_count, 2)
        path = Path(controller.browser._ocr_training_status_artifact)
        self.assertEqual(path.read_text(), text)

    async def test_copy_failure_and_empty_output_still_exit_fullscreen(self):
        for failure in (NeedsAttention('Copy failed'), ''):
            with self.subTest(failure=failure):
                controller = self.controller(output='')
                if isinstance(failure, Exception):
                    controller.browser.read_clipboard.side_effect = failure
                with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
                    with self.assertRaises(NeedsAttention):
                        await controller.training_status()
                self.assertEqual(controller.browser.act.await_args.args[0],
                                 {'action': 'hotkey', 'keys': ['esc']})
                self.assertFalse(hasattr(controller.browser, '_ocr_training_status_artifact'))


class ConnectingStatusTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace()
        controller.look = AsyncMock(return_value=Frame('screen.png', (1600, 1000), []))
        controller.runtime_state = Mock(return_value='connecting')
        controller.training_status = AsyncMock(side_effect=['epoch 1', 'epoch 2'])
        controller.button = AsyncMock()
        self.now = 0

        async def sleep(seconds):
            self.now += seconds

        self.enterContext(patch('zepuppeteer.tasks.colab_human.ocr.time.monotonic', side_effect=lambda: self.now))
        self.enterContext(patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', side_effect=sleep))
        return controller

    async def test_two_fresh_changing_copies_confirm_a_working_connecting_runtime(self):
        controller = self.controller()
        self.assertEqual(await controller.connected(timeout=10), 'connected')
        self.assertTrue(controller.browser._ocr_training_output_updating)
        self.assertEqual(controller.training_status.await_count, 2)
        controller.button.assert_not_awaited()

    async def test_unchanged_saved_output_cannot_confirm_a_connection(self):
        controller = self.controller()
        controller.training_status = AsyncMock(return_value='saved epoch 1')
        with self.assertRaisesRegex(NeedsAttention, 'timeout'):
            await controller.connected(timeout=5)
        self.assertFalse(controller.browser._ocr_training_output_updating)

    async def test_live_updates_are_preserved_if_the_toolbar_connects_during_the_second_copy(self):
        controller = self.controller()

        async def status():
            if controller.training_status.await_count == 2:
                controller.runtime_state.return_value = 'connected'
                return 'epoch 2'
            return 'epoch 1'

        controller.training_status.side_effect = status
        self.assertEqual(await controller.connected(timeout=10), 'connected')
        self.assertTrue(controller.browser._ocr_training_output_updating)

    async def test_explicit_disconnection_cannot_be_overridden_by_output(self):
        controller = self.controller()
        controller.runtime_state.return_value = 'disconnected'
        with self.assertRaisesRegex(NeedsAttention, 'disconnected'):
            await controller.connected()
        controller.training_status.assert_not_awaited()

    async def test_a_requested_new_connection_waits_for_toolbar_evidence(self):
        controller = self.controller()
        controller.runtime_state.side_effect = ['disconnected', 'connecting', 'connected']
        controller.image_matches = Mock(return_value=[])
        self.assertEqual(await controller.connected(allow_connect=True), 'connected')
        controller.training_status.assert_not_awaited()

    async def test_missing_output_does_not_block_a_toolbar_connection(self):
        controller = self.controller()
        controller.training_status = AsyncMock(side_effect=NeedsAttention('No status cell'))
        controller.runtime_state.side_effect = ['connecting', 'connected']
        self.assertEqual(await controller.connected(), 'connected')
        self.assertFalse(controller.browser._ocr_training_output_updating)


class ClickTimingTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def test_every_click_must_finish_its_two_second_wait_before_returning(self):
        controller = object.__new__(ColabOCR)
        controller.reader = SimpleNamespace(directory=self.root)
        controller.frame = None
        controller.browser = SimpleNamespace(act=AsyncMock())
        waiting, release = asyncio.Event(), asyncio.Event()

        async def wait(seconds):
            self.assertEqual(seconds, 2)
            waiting.set()
            await release.wait()

        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', side_effect=wait) as sleep:
            pending = asyncio.create_task(controller.act({'action': 'click', 'x': 230, 'y': 210}, 'focus cell'))
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                self.assertFalse(pending.done())
                controller.browser.act.assert_awaited_once()
            finally:
                release.set()
                await pending
            # Non-click actions do not add another click delay.
            await controller.act({'action': 'move', 'x': 230, 'y': 210}, 'hover cell')
            sleep.assert_awaited_once_with(2)


@unittest.skipUnless(all((ROOT / 'zepuppeteer/tasks/colab_human/src' / name).exists()
                        for name in ('runtime_menu.png', 'runtime_view_resources.png')),
                     'Requires user-provided Runtime menu reference images')
class ResourceMenuTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def test_resources_clicks_runtime_then_the_supplied_runtime_menu_item(self):
        frames, expected_clicks = [], []
        for name, x, y in (('runtime_menu', 323, 161), ('runtime_view_resources', 350, 400)):
            image = Image.new('RGB', (1600, 1000), 'white')
            with Image.open(ROOT / 'zepuppeteer/tasks/colab_human/src' / (name + '.png')) as reference:
                reference.save(self.root / (name + '.png'))
                image.paste(reference.convert('RGB'), (x, y))
                expected_clicks.append({'action': 'click', 'x': x + reference.width // 2,
                                        'y': y + reference.height // 2})
            path = self.root / (name + '-screen.png')
            image.save(path)
            frames.append(Frame(path, image.size, []))
        frames.append(Frame(frames[-1].path, frames[-1].size, [
            Word('This runtime may last up to 2 hours 30 minutes',
                 Box(1000, 500, 500, 20), 99, (1, 1, 1))]))
        controller = object.__new__(ColabOCR)
        controller.images = ButtonImages(self.root)
        controller.act = AsyncMock()
        controller.look = AsyncMock(side_effect=frames)
        # Old dropdown reference files are deliberately absent. Navigation must
        # use the supplied Runtime-menu images and observe the opened menu.
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            self.assertEqual(await controller.resources(), 9000)
        self.assertEqual([call.args[0] for call in controller.act.await_args_list], expected_clicks)
        self.assertEqual([call.args[1] for call in controller.act.await_args_list],
                         ['runtime_menu', 'runtime_view_resources'])
        self.assertEqual(controller.look.await_count, 3)


@unittest.skipUnless(shutil.which('tesseract') or (ROOT / 'data/ocr/usr/bin/tesseract').exists(), 'Requires local Tesseract')
class LocalOCRTests(ImageFixture, unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_ocr_kills_and_reaps_its_process(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def capture(path):
            self.image.save(path)
            return self.image.size
        async def communicate():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        process = SimpleNamespace(returncode=None, communicate=communicate,
                                  kill=Mock(), wait=AsyncMock())
        reader = ScreenshotReader(SimpleNamespace(capture=capture), self.root / 'cancelled')
        with patch('zepuppeteer.tasks.colab_human.screen.asyncio.create_subprocess_exec',
                   AsyncMock(return_value=process)):
            task = asyncio.create_task(reader.capture())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        self.assertTrue(cancelled.is_set())

    async def test_real_ocr_reads_markers_from_local_pixels_without_an_api(self):
        draw = ImageDraw.Draw(self.image)
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf', 24)
        draw.text((175, 530), '#training-5::status', font=font, fill='black')
        async def capture(path):
            self.image.save(path)
            return self.image.size
        browser = SimpleNamespace(capture=capture)
        with patch('urllib.request.urlopen', side_effect=AssertionError('No external API permitted')):
            frame = await ScreenshotReader(browser, self.root / 'output').capture()
        self.assertEqual(len(frame.markers('#config')), 1, frame.text)
        self.assertEqual(len(frame.markers('#training-1')), 1, frame.text)
        self.assertEqual(len(frame.markers('#training-10')), 1, frame.text)
        self.assertEqual(len(frame.markers('::status')), 1, frame.text)
        self.assertTrue(frame.path.with_suffix('.json').exists())


class StateTests(unittest.IsolatedAsyncioTestCase):
    async def test_notebook_verification_does_not_open_or_match_an_account(self):
        controller = self.controller()
        controller.settings['notebook_name'] = 'Test'
        frame = Frame('frame.png', (800, 600), [Word('Test', Box(100, 100, 80, 20), 99, (1, 1, 1))])
        controller.look = AsyncMock(return_value=frame)
        controller.act = AsyncMock()
        controller.key = AsyncMock()
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            await controller.open_verified()
        controller.button.assert_not_awaited()
        self.assertEqual(controller.browser._ocr_verified_notebook,
                         (controller.settings['notebook_url'], 'Test'))

    async def test_only_a_sign_in_control_pauses_the_profile(self):
        controller = object.__new__(ColabOCR)
        for text, y, expected in (("Sign in", 40, SignInRequired), ("Notes about sign in", 400, None),
                                  ("Request access", 200, NeedsAttention)):
            words = [Word(word, Box(i * 65, y, 60, 20), 99, (1, 1, 1)) for i, word in enumerate(text.split())]
            frame = Frame("frame.png", (800, 600), words)
            controller.reader = SimpleNamespace(capture=AsyncMock(return_value=frame))
            with self.subTest(text=text):
                if expected is None:
                    self.assertIs(await controller.look(), frame)
                else:
                    with self.assertRaises(NeedsAttention) as raised:
                        await controller.look()
                    self.assertIs(type(raised.exception), expected)

    def controller(self):
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace()
        controller.settings = {'notebook_url': 'https://colab.research.google.com/drive/test'}
        controller.images = SimpleNamespace(available=lambda name: True, find=Mock(return_value=[]))
        controller.frame = SimpleNamespace()
        box = Box(180, 200, 100, 20)
        controller.find_cell = AsyncMock(return_value=box)
        controller.locate_cell_controls = AsyncMock(return_value=box)
        controller.button = AsyncMock()
        controller.gutter = Mock(return_value=Box(30, 180, 170, 100))
        controller.counter = Mock(return_value=None)
        controller.look = AsyncMock(return_value=SimpleNamespace(markers=lambda marker: [box]))
        return controller

    async def test_cleanup_requires_a_fresh_execution_transition(self):
        controller = self.controller()
        controller.image_matches = Mock(return_value=[Box(30, 180, 20, 20)])
        controller.cell_state = Mock(side_effect=['running', 'complete'])
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            result = await controller.run_cell('#cleanup', wait_for_completion=True)
        self.assertEqual(result, 'completed')
        self.assertEqual(controller.browser._ocr_cleanup_completed, controller.settings['notebook_url'])
        controller.button.assert_awaited_once()

    async def test_old_completion_indicator_is_not_accepted_as_new_execution(self):
        controller = self.controller()
        controller.image_matches = Mock(return_value=[Box(30, 180, 20, 20)])
        controller.cell_state = Mock(return_value='complete')
        with patch('zepuppeteer.tasks.colab_human.ocr.time.monotonic', side_effect=[0, 301]):
            with self.assertRaisesRegex(NeedsAttention, 'Fresh execution'):
                await controller.run_cell('#cleanup', wait_for_completion=True)
        self.assertFalse(hasattr(controller.browser, '_ocr_cleanup_completed'))

    async def test_run_is_clicked_before_any_cell_state_is_checked(self):
        controller = self.controller()
        def state(*args):
            controller.button.assert_awaited_once()
            return 'running'
        controller.cell_state = Mock(side_effect=state)
        self.assertEqual(await controller.run_cell('#training-1', wait_for_completion=False), 'running')

    async def test_failure_cancels_later_execution(self):
        controller = self.controller()
        controller.cell_state = Mock(return_value='error')
        with self.assertRaisesRegex(NeedsAttention, 'execution error'):
            await controller.run_cell('#config', wait_for_completion=True)
        controller.button.assert_awaited_once()

    async def test_running_crop_is_not_required_to_start_a_cell(self):
        controller = self.controller()
        controller.images.available = lambda name: name != 'cell_running'
        controller.cell_state = Mock(return_value='running')
        result = await controller.run_cell('#training-1', wait_for_completion=False)
        self.assertEqual(result, 'running')

    async def test_startup_verification_does_not_visit_or_inspect_cells(self):
        controller = self.controller()
        controller.open_verified = AsyncMock()
        controller.connected = AsyncMock()
        controller.resources = AsyncMock(return_value=3600)
        controller.cell_state = Mock(side_effect=AssertionError('No pre-start cell inspection'))
        result = await controller.stage('verify', markers=['#training-1', '#training-4'])
        self.assertEqual(result['remaining_seconds'], 3600)
        self.assertNotIn('idle', result)
        controller.find_cell.assert_not_awaited()
        controller.locate_cell_controls.assert_not_awaited()
        controller.cell_state.assert_not_called()

    async def test_disconnect_confirms_the_observed_dialog_then_waits_for_reconnect(self):
        controller = self.controller()
        controller.browser._ocr_cleanup_completed = controller.settings['notebook_url']
        controller.open_verified = AsyncMock()
        disconnected = object()
        controller.images = SimpleNamespace(available=lambda name: True)
        dialog_frame = SimpleNamespace(size=(1200, 800))
        controller.images.find = lambda frame, name, region=None: [Box(300, 300, 354, 35)] if frame is dialog_frame and name == 'disconnect_message' else []
        controller.look = AsyncMock(side_effect=[dialog_frame, disconnected, disconnected])
        # Even when the underlying toolbar says Reconnect, a visible confirmation
        # dialog must be handled before reporting disconnection.
        controller.runtime_state = Mock(return_value='disconnected')
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            result = await controller.stage('disconnect')
        self.assertTrue(result['runtime_stopped'])
        self.assertEqual([call.args[0] for call in controller.button.await_args_list],
                         ['runtime_menu', 'disconnect', 'disconnect_yes'])
        self.assertEqual(controller.look.await_count, 3)

    async def test_disconnect_never_clicks_yes_without_its_dialog_heading(self):
        controller = self.controller()
        controller.browser._ocr_cleanup_completed = controller.settings['notebook_url']
        controller.open_verified = AsyncMock()
        controller.images = SimpleNamespace(available=lambda name: True, find=lambda *args: [])
        controller.runtime_state = Mock(return_value='connected')
        with patch('zepuppeteer.tasks.colab_human.ocr.time.monotonic', side_effect=[0, 61]):
            with self.assertRaisesRegex(NeedsAttention, 'disconnection'):
                await controller.stage('disconnect')
        self.assertEqual([call.args[0] for call in controller.button.await_args_list], ['runtime_menu', 'disconnect'])

    def keep_alive_controller(self):
        controller = self.controller()
        controller.settings['notebook_name'] = 'Test'
        controller.open_verified = AsyncMock()
        controller.connected = AsyncMock()
        controller.resources = AsyncMock()
        controller.act = AsyncMock()
        controller.key = AsyncMock()
        controller.frame = Frame('frame.png', (1000, 800), [
            Word('Test', Box(100, 100, 80, 20), 99, (1, 1, 1)),
            Word('#config', Box(180, 200, 100, 20), 99, (2, 1, 1))])
        controller.look = AsyncMock(return_value=controller.frame)
        return controller

    async def test_save_keep_alive_only_clicks_file_and_save(self):
        controller = self.keep_alive_controller()
        controller.images = SimpleNamespace(available=lambda name: True,
                                            find=lambda *args: [Box(100, 100, 80, 20)])
        result = await controller.stage('keep-alive-0001', task_number=1)
        self.assertTrue(result['action_completed'])
        self.assertEqual([call.args[0] for call in controller.button.await_args_list], ['file_menu', 'save'])
        controller.connected.assert_awaited_once_with(allow_connect=False, timeout=60)
        controller.resources.assert_not_awaited()

    async def test_second_keep_alive_scrolls_and_clicks_source_without_running_cells(self):
        controller = self.keep_alive_controller()
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            result = await controller.stage('keep-alive-0002', task_number=2)
        self.assertTrue(result['action_completed'])
        actions = [call.args[0] for call in controller.act.await_args_list]
        self.assertEqual([action['amount'] for action in actions if action['action'] == 'scroll'], [-3, -3, 3, 3])
        self.assertEqual([action for action in actions if action['action'] == 'click'],
                         [{'action': 'click', 'x': 230, 'y': 210}])
        controller.button.assert_not_awaited()
        controller.resources.assert_not_awaited()

    async def test_disconnection_requires_verified_cleanup_in_this_session(self):
        controller = self.controller()
        controller.open_verified = AsyncMock()
        with self.assertRaisesRegex(NeedsAttention, 'requires verified cleanup'):
            await controller.stage('disconnect')
        controller.button.assert_not_awaited()

    async def test_scroll_search_reobserves_after_each_small_movement(self):
        controller = self.controller()
        box = Box(180, 200, 100, 20)
        missing = SimpleNamespace(markers=lambda marker: [], size=(800, 600), text='top')
        found = SimpleNamespace(markers=lambda marker: [box], size=(800, 600), text='#training-1')
        controller.look = AsyncMock(side_effect=[missing, missing, missing, found])
        controller.act = AsyncMock()
        controller.key = AsyncMock()
        with patch('zepuppeteer.tasks.colab_human.ocr.asyncio.sleep', AsyncMock()):
            result = await ColabOCR.find_cell(controller, '#training-1')
        self.assertEqual(result, box)
        scrolls = [call.args[0] for call in controller.act.await_args_list if call.args[0]['action'] == 'scroll']
        self.assertEqual(len(scrolls), 2)
        self.assertTrue(all(abs(action['amount']) <= 3 for action in scrolls))
        self.assertEqual(controller.look.await_count, 4)


@unittest.skipUnless(all((ROOT / 'zepuppeteer/tasks/colab_human/src' / name).exists()
                        for name in ('connected.png', 'reconnect.png', 'connecting.png', 'cell_complete.png')),
                     'Requires user-provided Colab reference images')
class SuppliedStateImageTests(ImageFixture, unittest.TestCase):
    def controller(self):
        controller = object.__new__(ColabOCR)
        controller.browser = SimpleNamespace()
        controller.images = ButtonImages(ROOT / 'zepuppeteer/tasks/colab_human/src')
        return controller

    def screen(self, *names):
        image = Image.new('RGB', (1600, 1000), 'white')
        for index, name in enumerate(names):
            with Image.open(ROOT / 'zepuppeteer/tasks/colab_human/src' / (name + '.png')) as reference:
                image.paste(reference.convert('RGB'), (1200 + index * 110, 180))
        image.save(self.path)
        return Frame(self.path, image.size, [])

    def test_connected_checkmark_is_scoped_to_the_runtime_toolbar(self):
        controller = self.controller()
        self.assertEqual(controller.runtime_state(self.screen('connected')), 'connected')
        image = Image.new('RGB', (1600, 1000), 'white')
        with Image.open(ROOT / 'zepuppeteer/tasks/colab_human/src/cell_complete.png') as reference:
            image.paste(reference.convert('RGB'), (150, 500))
        image.save(self.path)
        self.assertEqual(controller.runtime_state(Frame(self.path, image.size, [])), 'unknown')

    def test_reconnect_and_connecting_override_a_stale_green_checkmark(self):
        controller = self.controller()
        self.assertEqual(controller.runtime_state(self.screen('connected', 'reconnect')), 'disconnected')
        self.assertEqual(controller.runtime_state(self.screen('connected', 'connecting')), 'connecting')

    def test_running_can_be_read_from_a_gutter_star_without_a_template(self):
        controller = self.controller()
        controller.images = SimpleNamespace(available=lambda name: False)
        marker = Box(300, 500, 130, 20)
        frame = Frame(self.path, (1600, 1000), [
            Word('[*]', Box(200, 500, 24, 20), 99, (1, 1, 1)),
            Word('#training-1', marker, 99, (1, 1, 1))])
        self.assertEqual(controller.cell_state(frame, marker), 'running')

    def test_executing_footer_only_identifies_the_cell_started_in_this_session(self):
        controller = self.controller()
        controller.images = SimpleNamespace(available=lambda name: False)
        controller.browser._ocr_active_marker = '#training-1'
        active = Box(300, 500, 130, 20)
        other = Box(300, 300, 100, 20)
        frame = Frame(self.path, (1600, 1000), [
            Word('#config', other, 99, (1, 1, 1)),
            Word('#training-1', active, 99, (2, 1, 1)),
            Word('Executing', Box(200, 970, 100, 20), 99, (3, 1, 1))])
        self.assertEqual(controller.cell_state(frame, active), 'running')
        self.assertEqual(controller.cell_state(frame, other), 'unknown')
