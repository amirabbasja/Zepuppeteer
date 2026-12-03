"""Local screenshot OCR and cropped-image matching; no remote inference or browser APIs."""

import asyncio
import csv
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import shutil

from ...models import NeedsAttention


ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Box:
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self):
        return self.left + self.width // 2, self.top + self.height // 2

    def inside(self, region):
        x, y = self.center
        return region.left <= x < region.left + region.width and region.top <= y < region.top + region.height


@dataclass(frozen=True)
class Word:
    text: str
    box: Box
    confidence: float
    line: tuple


def normalized(text):
    return re.sub(r'[^a-z0-9@.#-]', '', text.casefold().replace('–', '-').replace('—', '-'))


def combined(words):
    left = min(word.box.left for word in words)
    top = min(word.box.top for word in words)
    right = max(word.box.left + word.box.width for word in words)
    bottom = max(word.box.top + word.box.height for word in words)
    return Box(left, top, right - left, bottom - top)


class Frame:
    def __init__(self, path, size, words):
        self.path, self.size, self.words = Path(path), size, words
        groups = {}
        for word in words:
            groups.setdefault(word.line, []).append(word)
        self.lines = sorted((sorted(line, key=lambda word: word.box.left) for line in groups.values()),
                            key=lambda line: (line[0].box.top, line[0].box.left))
        self.text = '\n'.join(' '.join(word.text for word in line) for line in self.lines)

    def find_text(self, text, region=None):
        target = normalized(text)
        matches = []
        for line in self.lines:
            words = [word for word in line if region is None or word.box.inside(region)]
            for start in range(len(words)):
                for end in range(start + 1, len(words) + 1):
                    value = normalized(''.join(word.text for word in words[start:end]))
                    if value == target:
                        matches.append(combined(words[start:end]))
                    if len(value) > len(target):
                        break
        return matches

    def contains(self, text, region=None):
        return bool(self.find_text(text, region))

    def source_line_unchanged(self, previous, marker):
        """Verify an already-read source line against fresh pixels after hover."""
        if self.size != previous.size:
            return False
        from PIL import Image, ImageChops
        # Include the complete remainder of the line, so added source text is
        # not hidden by a crop limited to the marker. Exclude the gutter, whose
        # newly visible Run icon can lower Tesseract's confidence in the marker.
        region = (max(0, marker.left - 4), max(0, marker.top - 4),
                  self.size[0], min(self.size[1], marker.top + marker.height + 4))
        try:
            with Image.open(previous.path) as before, Image.open(self.path) as after:
                return ImageChops.difference(before.crop(region).convert('RGB'),
                                            after.crop(region).convert('RGB')).getbbox() is None
        except OSError:
            return False

    def markers(self, marker):
        matches = []
        for line in self.lines:
            source = list(line)
            # Hovering exposes gutter controls that OCR can read as characters
            # (for example, the circular Run button becomes ©). They are not
            # part of the cell's first source line. Only discard known gutter
            # symbols when visibly separated from the source, never source words.
            while source:
                first = source[0]
                if first.text.isdigit():
                    source.pop(0)
                    continue
                icons = {'©', '®', '▶', '►', '▷', '○', '◯', '●', '◉', '⏵', '⏹', '■', '□'}
                if (first.text in icons and len(source) > 1
                        and source[1].box.left - first.box.left - first.box.width >= max(4, source[1].box.height // 2)):
                    source.pop(0)
                    continue
                break
            if not source:
                continue
            text = ''.join(word.text for word in source).strip().replace('–', '-').replace('—', '-')
            # A gutter line number may precede the first source comment.
            text = re.sub(r'^\d+', '', text)
            # ::status is an explicit tag on a training cell's source header,
            # not an arbitrary occurrence of "status" in its saved output.
            if text == marker or (marker == '::status' and re.fullmatch(r'#training-[1-9]\d*::status', text)):
                matches.append(combined(source))
        return matches


class ScreenshotReader:
    def __init__(self, browser, directory):
        self.browser, self.directory, self.index = browser, Path(directory), 0
        self.directory.mkdir(parents=True, exist_ok=True)
        local = ROOT / 'data/ocr/usr/bin/tesseract'
        configured = os.environ.get('TESSERACT_CMD')
        self.command = (shutil.which(configured) or configured) if configured else (
            shutil.which('tesseract') or (str(local) if local.is_file() else None))
        if self.command is None:
            raise NeedsAttention('Install local OCR with: sudo apt-get install tesseract-ocr; or python scripts/install_ocr.py')
        self.environment = dict(os.environ)
        self.environment['OMP_THREAD_LIMIT'] = '1'
        executable = Path(self.command).resolve()
        installation = executable.parent.parent.parent if executable.parent.name == 'bin' and executable.parent.parent.name == 'usr' else None
        if installation is not None and (installation / 'usr/share/tesseract-ocr/5/tessdata').is_dir():
            libraries = list((installation / 'usr/lib').glob('*-linux-gnu'))
            self.environment['LD_LIBRARY_PATH'] = ':'.join(map(str, libraries)) + ':' + self.environment.get('LD_LIBRARY_PATH', '')
            self.environment['TESSDATA_PREFIX'] = str(installation / 'usr/share/tesseract-ocr/5/tessdata')

    async def capture(self):
        from PIL import Image, ImageOps
        path = self.directory / f'screen-{self.index:04d}.png'
        self.index += 1
        size = await self.browser.capture(path)
        processed = path.with_name(path.stem + '-ocr.png')
        with Image.open(path) as image:
            ImageOps.autocontrast(image.convert('L').resize((size[0] * 2, size[1] * 2))).save(processed)
        process = await asyncio.create_subprocess_exec(self.command, str(processed), 'stdout', '-l', 'eng', '--psm', '11', 'tsv',
            env=self.environment, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        output = asyncio.create_task(process.communicate())
        try:
            # Short waits keep subprocess exit notifications responsive while
            # both output pipes drain, including on the full Colab screenshots.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 20
            while not output.done():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError('Local OCR did not finish within 20 seconds.')
                await asyncio.wait({output}, timeout=min(1, remaining))
            stdout, stderr = output.result()
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        finally:
            output.cancel()
            await asyncio.gather(output, return_exceptions=True)
        if process.returncode:
            raise NeedsAttention('Local OCR failed: ' + stderr.decode(errors='replace')[-500:])
        words = []
        for row in csv.DictReader(io.StringIO(stdout.decode()), delimiter='\t'):
            text = (row.get('text') or '').strip()
            if not text or float(row['conf']) < 40:
                continue
            words.append(Word(text, Box(*(round(int(row[key]) / 2) for key in ('left', 'top', 'width', 'height'))),
                              float(row['conf']), tuple(row[key] for key in ('block_num', 'par_num', 'line_num'))))
        frame = Frame(path, size, words)
        path.with_suffix('.json').write_text(json.dumps({'text': frame.text, 'words': [
            {'text': word.text, 'confidence': word.confidence, 'box': vars(word.box)} for word in words]}, indent=2), encoding='utf-8')
        return frame


class ButtonImages:
    def __init__(self, directory, *, threshold=0.94, scales=(1.0,)):
        self.directory = Path(directory)
        if type(threshold) not in (int, float) or not 0.85 <= threshold <= 1:
            raise ValueError('ocr_image_threshold must be between 0.85 and 1.')
        if not isinstance(scales, (list, tuple)) or not scales or any(type(value) not in (int, float) or not 0.5 <= value <= 2 for value in scales):
            raise ValueError('ocr_image_scales must contain scales between 0.5 and 2.')
        self.threshold, self.scales = threshold, scales

    def available(self, name):
        return (self.directory / (name + '.png')).is_file()

    def find(self, frame, name, region=None):
        try:
            import cv2
        except ImportError as error:
            raise NeedsAttention("Install image matching with: python -m pip install -e '.[human]'") from error
        cv2.setNumThreads(1)
        path = self.directory / (name + '.png')
        if not path.is_file():
            raise NeedsAttention(f'Provide a cropped button/status image at {path}.')
        needle = cv2.imread(str(path), cv2.IMREAD_COLOR)
        source = cv2.imread(str(frame.path), cv2.IMREAD_COLOR)
        if needle is None or source is None or float(needle.reshape(-1, 3).std(axis=0).max()) < 2:
            raise NeedsAttention(f'{path.name} needs a readable, distinctive image with some surrounding background.')
        width, height = frame.size
        region = region or Box(0, 0, width, height)
        x0, y0 = max(0, region.left), max(0, region.top)
        x1, y1 = min(width, region.left + region.width), min(height, region.top + region.height)
        cropped = source[y0:y1, x0:x1]
        matches = []
        for scale in self.scales:
            tw, th = max(1, round(needle.shape[1] * scale)), max(1, round(needle.shape[0] * scale))
            if tw > cropped.shape[1] or th > cropped.shape[0]:
                continue
            image = cv2.resize(needle, (tw, th))
            scores = cv2.matchTemplate(cropped, image, cv2.TM_CCOEFF_NORMED)
            for _ in range(20):
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score < self.threshold:
                    break
                box = Box(x + x0, y + y0, tw, th)
                if not any(abs(box.center[0] - previous.center[0]) < max(tw, previous.width) // 2
                           and abs(box.center[1] - previous.center[1]) < max(th, previous.height) // 2 for previous in matches):
                    matches.append(box)
                scores[max(0, y - th // 2):min(scores.shape[0], y + th // 2 + 1),
                       max(0, x - tw // 2):min(scores.shape[1], x + tw // 2 + 1)] = -1
        return matches


def unique(matches, label):
    if len(matches) != 1:
        raise NeedsAttention(f'{label}: expected one visible match, found {len(matches)}. Inspect the screenshot or provide a more distinctive crop.')
    return matches[0]
