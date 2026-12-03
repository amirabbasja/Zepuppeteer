"""Explicit Colab UI rules using local OCR, supplied button crops, and OS input."""

import asyncio
import json
from pathlib import Path
import re
import time

from ...models import NeedsAttention, SignInRequired
from .screen import Box, ButtonImages, ScreenshotReader, unique


class ColabOCR:
    def __init__(self, ctx, settings, stage):
        self.ctx, self.browser, self.settings = ctx, ctx.browser, settings
        self.reader = ScreenshotReader(ctx.browser, ctx.artifact_dir / stage)
        directory = Path(settings.get('ocr_templates_dir', str(Path(__file__).resolve().parent / 'src'))).expanduser()
        if not directory.is_absolute():
            directory = ctx.profile.manifest_path.parent / directory
        self.images = ButtonImages(directory, threshold=settings.get('ocr_image_threshold', 0.94),
                                   scales=settings.get('ocr_image_scales', [1.0]))
        self.frame = None

    async def look(self):
        self.frame = await self.reader.capture()
        for label in ('Sign in', 'Request access', 'Verify you are human', 'Access denied'):
            if self.frame.contains(label):
                message = f'Colab shows {label!r}; complete it manually in this profile.'
                if label == 'Sign in':
                    width, height = self.frame.size
                    account_area = Box(width * 2 // 3, 0, width - width * 2 // 3, min(220, height // 3))
                    login_heading = any(line.strip().casefold() == 'sign in' for line in self.frame.text.splitlines())
                    if login_heading or self.frame.contains(label, account_area) or self.frame.contains('Use your Google Account'):
                        raise SignInRequired(message)
                    continue
                raise NeedsAttention(message)
        return self.frame

    async def act(self, action, target=''):
        with (self.reader.directory / 'actions.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'screenshot': self.frame.path.name if self.frame else None,
                                     'target': target, **action}) + '\n')
        await self.browser.act(action)
        # All human-mode clicks, including direct source-focus clicks, settle
        # here before any subsequent search, screenshot, or input is requested.
        if action['action'] == 'click':
            await asyncio.sleep(2)

    async def key(self, *keys):
        await self.act({'action': 'hotkey', 'keys': list(keys)})
        await asyncio.sleep(0.2)

    async def button(self, name, region=None, frame=None, *, alternatives=()):
        frame = frame or await self.look()
        matches = []
        for reference in (name, *alternatives):
            if reference != name and not self.images.available(reference):
                continue
            for box in self.images.find(frame, reference, region):
                if not any(abs(box.center[0] - previous.center[0]) < max(box.width, previous.width) // 2
                           and abs(box.center[1] - previous.center[1]) < max(box.height, previous.height) // 2
                           for previous in matches):
                    matches.append(box)
        box = unique(matches, name)
        await self.act({'action': 'click', 'x': box.center[0], 'y': box.center[1]}, name)
        return box

    async def open_verified(self):
        identity = (self.settings['notebook_url'], self.settings['notebook_name'])
        if getattr(self.browser, '_ocr_verified_notebook', None) != identity:
            await self.key('ctrl', 'l')
            await self.act({'action': 'type', 'text': self.settings['notebook_url']}, 'notebook URL')
            await self.key('enter')
            # Colab can show a temporary Connect control while loading an
            # operational runtime. Wait before any screenshot or inference.
            await asyncio.sleep(30)
            deadline = time.monotonic() + 60
            while True:
                frame = await self.look()
                if frame.contains(self.settings['notebook_name']):
                    break
                if time.monotonic() >= deadline:
                    raise NeedsAttention('OCR could not verify the configured notebook title.')
                await asyncio.sleep(0.5)
            # look() checks the visible login controls. Human mode does not open
            # the account menu or compare the signed-in email with metadata.
            self.browser._ocr_verified_notebook = identity
        frame = await self.look()
        if not frame.contains(self.settings['notebook_name']):
            raise NeedsAttention('The configured notebook title is no longer visible; no action was taken.')

    def toolbar(self, frame):
        return Box(0, 0, frame.size[0], min(320, round(frame.size[1] * 0.4)))

    def connection_region(self, frame):
        width, height = frame.size
        return Box(width // 2, 0, width - width // 2, min(300, round(height * 0.4)))

    def image_matches(self, frame, name, region=None):
        return self.images.find(frame, name, region) if self.images.available(name) else []

    def runtime_state(self, frame):
        region = self.connection_region(frame)
        # Explicit disconnected/connecting controls override any stale checkmark.
        if (frame.contains('Connecting', region) or frame.contains('Reconnecting', region)
                or self.image_matches(frame, 'connecting', region)):
            return 'connecting'
        if (frame.contains('Connect', region) or frame.contains('Reconnect', region)
                or self.image_matches(frame, 'connect', region) or self.image_matches(frame, 'reconnect', region)):
            return 'disconnected'
        if frame.contains('RAM', region) and frame.contains('Disk', region):
            return 'connected'
        if any(self.image_matches(frame, name, region) for name in ('connected', 'runtime_connected')):
            return 'connected'
        return 'unknown'

    async def connected(self, *, allow_connect=False, timeout=600):
        frame = await self.look()
        state = self.runtime_state(frame)
        self.browser._ocr_training_output_updating = False
        # A fresh Connect request must wait for the toolbar. For an existing
        # session stuck at Connecting, live ::status output is another signal.
        check_status = state == 'connecting'
        if state == 'disconnected':
            if not allow_connect:
                raise NeedsAttention('Colab is disconnected; auto_connect or supervised reconnection is required.')
            region = self.connection_region(frame)
            name = 'reconnect' if self.image_matches(frame, 'reconnect', region) else 'connect'
            await self.button(name, region, frame)
        elif state not in ('connected', 'connecting'):
            raise NeedsAttention('Cannot verify the runtime state from connected.png or the visible RAM/Disk labels.')
        deadline = time.monotonic() + timeout
        previous_output = None
        next_status_check = 0
        status_error = ''
        while state != 'connected':
            if time.monotonic() >= deadline:
                detail = f' Status output: {status_error}' if status_error else ''
                raise NeedsAttention('The runtime connection could not be verified before the timeout.' + detail)
            if check_status and state == 'connecting' and time.monotonic() >= next_status_check:
                try:
                    output = await self.training_status()
                except SignInRequired:
                    raise
                except NeedsAttention as error:
                    status_error = str(error)
                    previous_output = None
                else:
                    status_error = ''
                    frame = await self.look()
                    state = self.runtime_state(frame)
                    if state in ('connected', 'connecting') and previous_output is not None and output != previous_output:
                        self.browser._ocr_training_output_updating = True
                        return 'connected'
                    if state == 'connected':
                        return 'connected'
                    previous_output = output if state == 'connecting' else None
                next_status_check = time.monotonic() + 2
            await asyncio.sleep(0.5)
            frame = await self.look()
            state = self.runtime_state(frame)
        return 'connected'

    async def training_status(self):
        """Copy the ::status output fullscreen through native keyboard/clipboard."""
        for name in ('clear_clipboard', 'read_clipboard'):
            if not callable(getattr(self.browser, name, None)):
                raise NeedsAttention('Training status requires native OS clipboard support.')
        location = await self.find_cell('::status')
        await self.act({'action': 'click', 'x': location.center[0], 'y': location.center[1]},
                       'activate ::status cell')
        try:
            frame = await self.look()
            location = unique(frame.markers('::status'), 'active ::status cell')
            left = max(0, location.left - 160)
            controls = Box(left, max(0, location.top - 70), frame.size[0] - left, location.height + 100)
            await self.button('cell_details', controls, frame)
            await self.button('cell_view_output')
            # Do not capture or OCR the fullscreen output. Clear the old
            # selection first, then let normal Ctrl+A/C produce fresh text.
            await self.browser.clear_clipboard()
            await self.key('ctrl', 'a')
            await self.key('ctrl', 'c')
            output = await self.browser.read_clipboard()
            if not isinstance(output, str) or not output.strip():
                raise NeedsAttention('The ::status output copied no text.')
            self._status_sample = getattr(self, '_status_sample', 0) + 1
            path = self.reader.directory / f'training-status-{self._status_sample:04d}.txt'
            path.write_text(output, encoding='utf-8')
            self.browser._ocr_training_status_artifact = str(path)
            return output
        finally:
            await self.key('esc')

    async def resources(self):
        frame = await self.look()
        await self.button('runtime_menu', self.toolbar(frame), frame)
        await self.button('runtime_view_resources')
        deadline = time.monotonic() + 120
        while True:
            frame = await self.look()
            text = re.sub(r'\s+', ' ', frame.text)
            match = re.search(r'this runtime may last(?: up to)?\s+(.{1,160})', text, re.I)
            if match:
                duration = re.match(r'((?:\d+(?:\.\d+)?\s*(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)\s*(?:,|and)?\s*)+)', match[1], re.I)
                if duration:
                    seconds = 0.0
                    for value, unit in re.findall(r'(\d+(?:\.\d+)?)\s*(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)', duration[1], re.I):
                        factor = 86400 if unit.lower().startswith('day') else 3600 if unit.lower().startswith(('hour', 'hr')) else 60 if unit.lower().startswith(('min',)) else 1
                        seconds += float(value) * factor
                    if seconds > 0:
                        return seconds
                    raise NeedsAttention('Colab reports no remaining runtime duration.')
            if time.monotonic() >= deadline:
                raise NeedsAttention('OCR could not read a positive runtime duration from View resources.')
            await asyncio.sleep(0.5)

    async def find_cell(self, marker):
        frame = await self.look()
        matches = frame.markers(marker)
        if not matches:
            # Use the visible Find interface exactly as a person would. Escape
            # closes it before OCR so the search text cannot be mistaken for a cell.
            await self.key('ctrl', 'f')
            await self.act({'action': 'type', 'text': marker}, 'cell marker search')
            await self.key('enter')
            await self.key('esc')
            await asyncio.sleep(0.3)
            frame = await self.look()
            matches = frame.markers(marker)
        if matches:
            return unique(matches, marker)
        # Find may not expose a virtualized/collapsed cell. Scan with small wheel
        # movements and a new screenshot each time, rather than a guessed distance.
        for direction in (3, -3):
            unchanged = 0
            previous = None
            for _ in range(40):
                await self.act({'action': 'scroll', 'x': frame.size[0] // 2,
                                'y': frame.size[1] * 3 // 4, 'amount': direction}, marker)
                await asyncio.sleep(0.2)
                frame = await self.look()
                matches = frame.markers(marker)
                if matches:
                    return unique(matches, marker)
                unchanged = unchanged + 1 if frame.text == previous else 0
                previous = frame.text
                if unchanged >= 2:
                    break
        raise NeedsAttention(f'OCR could not identify {marker} uniquely. Expand its section or inspect the screenshots.')

    def gutter(self, marker):
        return Box(max(0, marker.left - 160), max(0, marker.top - 35),
                   min(marker.left + 15, 175), marker.height + 85)

    async def locate_cell_controls(self, marker):
        location = await self.find_cell(marker)
        source_frame = self.frame
        # Hover over observed source text, then locate its controls visually.
        # No click is sent to a guessed gutter location.
        await self.act({'action': 'move', 'x': location.center[0], 'y': location.center[1]}, marker)
        frame = await self.look()
        matches = frame.markers(marker)
        if not matches:
            if frame.source_line_unchanged(source_frame, location):
                return location
            raise NeedsAttention(f'Could not re-identify {marker} after hovering its source; no Run control was clicked.')
        return unique(matches, marker)

    def execution_active(self, frame):
        width, height = frame.size
        footer = Box(0, max(0, height - 100), width, min(100, height))
        return frame.contains('Executing', footer) or frame.contains('Running', footer)

    def cell_state(self, frame, marker):
        region = self.gutter(marker)
        for state in ('error', 'queued', 'complete', 'running'):
            name = 'cell_' + state
            if self.images.available(name):
                matches = self.images.find(frame, name, region)
                if matches:
                    unique(matches, name)
                    return state
        text = ''.join(word.text for word in frame.words if word.box.inside(region))
        if re.search(r'\[\s*\*\s*\]', text):
            return 'running'
        active = getattr(self.browser, '_ocr_active_marker', None)
        if active and self.execution_active(frame):
            if any(abs(box.top - marker.top) < marker.height and abs(box.left - marker.left) < 20
                   for box in frame.markers(active)):
                return 'running'
        matches = self.image_matches(frame, 'cell_run', region)
        if matches:
            unique(matches, 'cell_run')
            return 'idle'
        return 'unknown'

    def counter(self, frame, marker):
        region = self.gutter(marker)
        text = ''.join(word.text for word in frame.words if word.box.inside(region))
        values = re.findall(r'\[\s*(\d+)\s*\]', text)
        return values[0] if len(values) == 1 else None

    async def run_cell(self, marker, *, wait_for_completion):
        location = await self.locate_cell_controls(marker)
        for name in ('cell_run', 'cell_complete'):
            if not self.images.available(name):
                raise NeedsAttention(f'Provide {self.images.directory / (name + ".png")} to verify cell execution.')
        before_frame = self.frame
        region = self.gutter(location)
        # A red play button is still a Run control. Do not inspect or reject the
        # cell's previous execution state before issuing the requested run.
        await self.button('cell_run', region=region, frame=before_frame, alternatives=('cell_error',))
        self.browser._ocr_active_marker = marker
        # Use the already captured baseline only after Run has been clicked, to
        # distinguish a fresh completion from an unchanged old checkmark.
        previous_counter = self.counter(before_frame, location)
        previously_complete = bool(self.image_matches(before_frame, 'cell_complete', region))
        observed_active = False
        deadline = time.monotonic() + 300
        while True:
            frame = await self.look()
            matches = frame.markers(marker)
            if not matches:
                location = await self.find_cell(marker)
                frame = self.frame
            else:
                location = unique(matches, marker)
            state = self.cell_state(frame, location)
            if state == 'error':
                raise NeedsAttention(f'{marker} shows an execution error; later actions were not requested.')
            if state in ('running', 'queued'):
                observed_active = True
            if state == 'running' and not wait_for_completion:
                return 'running'
            counter = self.counter(frame, location)
            fresh = observed_active or not previously_complete or (counter is not None and counter != previous_counter)
            if state == 'complete' and fresh:
                self.browser._ocr_active_marker = None
                if marker == '#cleanup':
                    self.browser._ocr_cleanup_completed = self.settings['notebook_url']
                return 'completed'
            if time.monotonic() >= deadline:
                raise NeedsAttention(f'Fresh execution of {marker} could not be verified before the timeout.')
            await asyncio.sleep(0.4)

    async def stage(self, stage, *, markers=(), wait_for_completion=False, task_number=None):
        await self.open_verified()
        if stage == 'verify':
            await self.connected(allow_connect=self.settings.get('auto_connect', False))
            seconds = await self.resources()
            result = {'notebook_verified': True, 'runtime_status': 'connected', 'remaining_seconds': seconds}
            if getattr(self.browser, '_ocr_training_output_updating', False):
                result.update(training_output_updating=True,
                              training_status_artifact=self.browser._ocr_training_status_artifact)
            return result
        if stage == 'training-status':
            output = await self.training_status()
            return {'training_output': output, 'training_status_artifact': self.browser._ocr_training_status_artifact}
        if stage == 'run-all':
            frame = await self.look()
            await self.button('run_all', self.toolbar(frame), frame)
            self.browser._ocr_active_marker = None
            self.browser._ocr_cleanup_completed = None
            # Keep the native window open while Colab starts the queued cells.
            await asyncio.sleep(30)
            return {'run_all_clicked': True}
        if stage == 'config' or stage == 'cleanup' or stage.startswith('training-'):
            marker = '#' + stage
            state = await self.run_cell(marker, wait_for_completion=wait_for_completion)
            return {'marker': marker, 'completed': state == 'completed', 'execution_state': state}
        if stage == 'interrupt':
            frame = await self.look()
            if self.runtime_state(frame) == 'disconnected':
                if not self.ctx.resuming:
                    return {'runtime_status': 'disconnected', 'already_disconnected': True}
                await self.connected(allow_connect=True)
            await self.button('runtime_menu')
            await self.button('interrupt')
            deadline = time.monotonic() + 60
            while self.execution_active(await self.look()):
                if time.monotonic() >= deadline:
                    raise NeedsAttention('OCR could not verify that execution stopped; cleanup was not requested.')
                await asyncio.sleep(0.5)
            return {'runtime_status': 'connected', 'interrupted': True, 'idle': True}
        if stage == 'disconnect':
            if getattr(self.browser, '_ocr_cleanup_completed', None) != self.settings['notebook_url']:
                raise NeedsAttention('Runtime deletion requires verified cleanup in this native session.')
            await self.button('runtime_menu')
            await self.button('disconnect')
            deadline = time.monotonic() + 60
            confirmed = False
            disconnected_frames = 0
            while True:
                frame = await self.look()
                headings = self.image_matches(frame, 'disconnect_message')
                if not headings:
                    headings = self.image_matches(frame, 'disocnnect_message')
                if headings and not confirmed:
                    heading = unique(headings, 'disconnect dialog')
                    # Limit Yes to the dialog below its observed heading.
                    dialog = Box(max(0, heading.left - 60), max(0, heading.top - 20),
                                 heading.width + 200, min(450, frame.size[1] - heading.top + 20))
                    await self.button('disconnect_yes', dialog, frame)
                    confirmed = True
                    disconnected_frames = 0
                elif not headings and self.runtime_state(frame) == 'disconnected':
                    disconnected_frames += 1
                    if disconnected_frames >= 2:
                        break
                else:
                    disconnected_frames = 0
                if time.monotonic() >= deadline:
                    raise NeedsAttention('OCR could not verify runtime disconnection after cleanup.')
                await asyncio.sleep(0.5)
            return {'runtime_status': 'disconnected', 'runtime_stopped': True}
        if stage.startswith('keep-alive-'):
            await self.connected(allow_connect=False, timeout=60)
            if task_number == 1:
                await self.button('file_menu')
                await self.button('save')
                deadline = time.monotonic() + 30
                while True:
                    frame = await self.look()
                    if frame.contains('All changes saved') or frame.contains('All changes saved in Drive'):
                        break
                    if self.images.available('saved') and self.images.find(frame, 'saved'):
                        break
                    if time.monotonic() >= deadline:
                        raise NeedsAttention('OCR could not verify the notebook save completed; provide saved.png if needed.')
                    await asyncio.sleep(0.5)
            elif task_number == 2:
                frame = await self.look()
                for amount in (-3, -3, 3, 3):
                    await self.act({'action': 'scroll', 'x': frame.size[0] // 2,
                                    'y': frame.size[1] * 2 // 3, 'amount': amount}, 'browse notebook')
                    await asyncio.sleep(0.2)
                    frame = await self.look()
                location = await self.find_cell('#config')
                await self.act({'action': 'click', 'x': location.center[0],
                                'y': location.center[1]}, 'focus #config source without running it')
                await self.key('esc')
                frame = await self.look()
                if not frame.markers('#config') or not frame.contains(self.settings['notebook_name']):
                    raise NeedsAttention('Cannot verify the notebook after scrolling and focusing its cell.')
            else:
                raise ValueError('A non-editing keep-alive action must be 1 or 2.')
            result = {'runtime_status': 'connected', 'action_completed': True, 'task_number': task_number}
            if getattr(self.browser, '_ocr_training_output_updating', False):
                result.update(training_output_updating=True,
                              training_status_artifact=self.browser._ocr_training_status_artifact)
            return result
        raise ValueError(f'Unknown OCR stage: {stage}')
