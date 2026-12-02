"""Runtime quota parsing uses local resource panels, without contacting Colab."""

import importlib.util
import asyncio
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import os
from unittest.mock import AsyncMock, Mock, patch

from zepuppeteer.camoufox_browser import find_camoufox, launch_context
from zepuppeteer.models import NeedsAttention, Profile
from zepuppeteer.tasks.colab_driver.start_runtime import getRemainingQuota


CAMOUFOX = find_camoufox()
SAMPLE = (
    "You are not subscribed. Learn more\n"
    "You currently have zero compute units available. Resources offered free of charge "
    "are not guaranteed. Purchase more units here.\n"
    "At your current usage level, this runtime may last up to 1 hour 40 minutes."
)
READY = (
    "You currently have 12.5 compute units available.\n"
    "At your current usage level, this runtime may last up to 2 hours."
)
MODULE = "zepuppeteer.tasks.colab_driver.start_runtime"


class QuotaLoadingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.elapsed = 0
        self.snapshots = [(READY, False)]
        self.page = SimpleNamespace(url="https://colab.research.google.com/drive/test", get_by_text=Mock())

        async def sleep(delay):
            self.elapsed += delay

        async def read(_):
            return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]

        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=sleep)))
        self.enterContext(patch(f"{MODULE}.time", SimpleNamespace(monotonic=lambda: self.elapsed)))
        self.enterContext(patch(f"{MODULE}.keepAlive", AsyncMock()))
        self.enterContext(patch(f"{MODULE}._read_runtime_resources", side_effect=read))

    async def test_partial_zero_waits_for_numeric_runtime_estimate(self):
        self.snapshots = [("You currently have zero compute units available.", False), (READY, False)]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 7200)
        self.assertEqual(result["time_remaining"], 7200)
        self.assertGreater(self.elapsed, 0)

    async def test_numeric_placeholders_are_ignored_while_loading(self):
        self.snapshots = [(SAMPLE, True), (READY, False)]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 7200)
        self.assertGreater(self.elapsed, 0)

    async def test_incomplete_or_busy_quota_waits_two_minutes_then_remains_unverified(self):
        for snapshot in (
            ("You currently have zero compute units available.", False),
            ("At your current usage level, this runtime may last up to Calculating...", False),
            ("Resources are loading.", True),
            (SAMPLE, True),
        ):
            with self.subTest(snapshot=snapshot):
                self.elapsed = 0
                self.snapshots = [snapshot]
                with self.assertRaisesRegex(NeedsAttention, "120 seconds.*loading or unavailable"):
                    await getRemainingQuota(self.page)
                self.assertEqual(self.elapsed, 120)

    async def test_zero_compute_units_do_not_reduce_runtime_quota(self):
        self.snapshots = [(SAMPLE, False)]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 6000)
        self.assertEqual(result["time_remaining"], 6000)
        self.assertEqual(self.elapsed, 0)

    async def test_user_duration_sentence_without_compute_units(self):
        self.snapshots = [(
            "At your current usage level, this runtime may last up to 4 hours 10 minutes.", False,
        )]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 15000)
        self.assertEqual(result["time_remaining"], 15000)
        self.assertEqual(self.elapsed, 0)

    async def test_confirmed_zero_duration_remains_zero(self):
        self.snapshots = [("At your current usage level, this runtime may last up to 0 seconds.", False)]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 0)
        self.assertEqual(result["time_remaining"], 0)
        self.assertEqual(self.elapsed, 0)

    async def test_ready_reading_near_deadline_is_accepted(self):
        self.snapshots = [("Resources are loading.", True)] * 479 + [(READY, False)]
        result = await getRemainingQuota(self.page)
        self.assertEqual(result["remaining_quota"], 7200)
        self.assertGreater(self.elapsed, 119)
        self.assertLess(self.elapsed, 120)


@unittest.skipUnless((os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and CAMOUFOX and importlib.util.find_spec("playwright"), "Requires Camoufox, Playwright, and a desktop display")
class ColabQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-quota-")
        self.addCleanup(temporary.cleanup)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await launch_context(self.playwright, CAMOUFOX, Profile("quota-test", Path(temporary.name) / "browser"))
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()
        # Exercise real menus and polling without keepAlive's human pauses.
        async def quick_sleep(delay):
            await asyncio.sleep(min(delay, 0.01))
        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=quick_sleep)))

    async def fixture(self, text, *, delay_ms=0):
        await self.page.set_content('''
            <button aria-label="Additional connection options" onclick="
                window.actions.push('options');
                document.querySelector('#menu').hidden=false;">Options</button>
            <div id="menu" hidden>
              <button role="menuitem" onclick="
                  window.actions.push('resources');
                  document.querySelector('#menu').hidden=true;
                  document.querySelector('#panel').hidden=false;
                  setTimeout(() => {
                    document.querySelector('#contents').hidden=false;
                  }, window.contentDelay);">View resources</button>
            </div>
            <colab-resource-display id="panel" role="complementary" hidden>
              <h2>Resources</h2><div id="contents" hidden></div>
            </colab-resource-display>
            <aside hidden>You currently have 999 compute units available.
              At your current usage level, this runtime may last up to 99 hours.</aside>
            <script>window.actions=[];</script>
        ''')
        paragraphs = "".join(f"<p>{escape(line)}</p>" for line in text.splitlines())
        await self.page.locator('#contents').evaluate("(node, html) => node.innerHTML=html", paragraphs)
        await self.page.evaluate("mw:delay => window.contentDelay=delay", delay_ms)

    def assert_estimate(self, result, seconds, before, after):
        self.assertEqual(set(result), {
            "name", "remaining_quota", "time_remaining", "end_timestamp", "end_time",
        })
        self.assertEqual(result["name"], "google_colab")
        self.assertEqual(result["remaining_quota"], seconds)
        self.assertEqual(result["time_remaining"], seconds)
        self.assertIs(type(result["end_timestamp"]), int)
        self.assertGreaterEqual(result["end_timestamp"], int(before.timestamp()) + seconds)
        self.assertLessEqual(result["end_timestamp"], int(after.timestamp()) + seconds)
        end_time = datetime.fromisoformat(result["end_time"])
        self.assertEqual(end_time.utcoffset(), timedelta(hours=3, minutes=30))
        self.assertEqual(int(end_time.timestamp()), result["end_timestamp"])

    async def test_sample_opens_resources_and_uses_duration_despite_zero_units(self):
        await self.fixture(SAMPLE)
        before = datetime.now(timezone.utc)
        result = await getRemainingQuota(self.page)
        after = datetime.now(timezone.utc)
        self.assertEqual(result["remaining_quota"], 6000)
        self.assert_estimate(result, 6000, before, after)
        self.assertEqual(await self.page.evaluate("mw:window.actions"), ["options", "resources"])
        self.assertTrue(await self.page.locator('#panel').is_visible())

    async def test_duration_units_ignore_compute_unit_balance(self):
        for duration, seconds in (
            ("1 day 2 hours 3 minutes 4 seconds", 93784),
            ("45 minutes", 2700),
            ("1.5 hours", 5400),
        ):
            with self.subTest(duration=duration):
                await self.fixture(
                    "You currently have 1,234.5 compute units available.\n"
                    f"At your current usage level, this runtime may last up to {duration}.")
                before = datetime.now(timezone.utc)
                result = await getRemainingQuota(self.page)
                after = datetime.now(timezone.utc)
                self.assertEqual(result["remaining_quota"], seconds)
                self.assert_estimate(result, seconds, before, after)

    async def test_waits_for_delayed_resource_text(self):
        await self.fixture(SAMPLE, delay_ms=150)
        result = await getRemainingQuota(self.page, timeout=2)
        self.assertEqual(result["remaining_quota"], 6000)
        self.assertEqual(result["time_remaining"], 6000)

    async def test_split_shadow_text_ignores_notebook_content(self):
        await self.fixture("")
        await self.page.locator('#panel').evaluate('''panel => {
            const cell = document.createElement('div');
            cell.className = 'cell code';
            const output = document.createElement('colab-output');
            cell.append(output);
            output.attachShadow({mode: 'open'}).innerHTML =
                '<p>You currently have 999 compute units available.</p>'
                + '<p>At your current usage level, this runtime may last up to 99 hours.</p>';
            panel.before(cell);
            panel.attachShadow({mode: 'open'}).innerHTML =
                '<h2>Resources</h2>'
                + '<p><span>You currently have </span><b>12.5</b>'
                + '<span> compute units available.</span></p>'
                + '<p><span>At your current usage level, this runtime may last up to 2 hours</span>'
                + '<span> and 5 minutes.</span></p>';
        }''')
        before = datetime.now(timezone.utc)
        result = await getRemainingQuota(self.page)
        after = datetime.now(timezone.utc)
        self.assertEqual(result["remaining_quota"], 7500)
        self.assert_estimate(result, 7500, before, after)

    async def test_compute_units_alone_cannot_determine_quota(self):
        await self.fixture("You currently have 0 compute units available.")
        with self.assertRaisesRegex(NeedsAttention, "loading or unavailable"):
            await getRemainingQuota(self.page, timeout=0.4)

    async def test_duration_is_accepted_without_compute_units(self):
        await self.fixture("At your current usage level, this runtime may last up to 4 hours 10 minutes.")
        before = datetime.now(timezone.utc)
        result = await getRemainingQuota(self.page, timeout=0.5)
        self.assert_estimate(result, 15000, before, datetime.now(timezone.utc))

    async def test_compute_unit_loading_does_not_delay_runtime_duration(self):
        await self.fixture(
            "You currently have Loading compute units available.\n"
            "At your current usage level, this runtime may last up to 4 hours 10 minutes.")
        await self.page.locator('#contents p').first.evaluate('''node => {
            node.setAttribute('aria-busy', 'true');
            node.insertAdjacentHTML('beforeend', '<span role="progressbar">Calculating</span>');
        }''')
        result = await getRemainingQuota(self.page, timeout=0.5)
        self.assertEqual(result["remaining_quota"], 15000)

    async def test_waits_for_calculating_placeholder_to_be_replaced(self):
        await self.fixture(SAMPLE)
        await self.page.locator('#contents p').last.evaluate('''node => {
            node.textContent = 'This runtime may last up to 0 seconds. Calculating quota...';
        }''')
        await self.page.locator('#contents').evaluate('''node => {
            setTimeout(() => {
                node.innerHTML = '<p>You currently have 12.5 compute units available.</p>'
                    + '<p>This runtime may last up to 2 hours.</p>';
            }, 150);
        }''')
        result = await getRemainingQuota(self.page, timeout=2)
        self.assertEqual(result["remaining_quota"], 7200)
        self.assertEqual(result["time_remaining"], 7200)

    async def test_visible_spinner_and_busy_panel_prevent_accepting_zero(self):
        for marker, busy in (
            ('<span role="progressbar" style="display:inline-block;width:16px;height:16px"></span>', False),
            ('', True),
        ):
            with self.subTest(marker=marker, busy=busy):
                await self.fixture(SAMPLE)
                await self.page.locator('#contents').evaluate('''(node, {marker, busy}) => {
                    const duration = node.querySelector('p:last-child');
                    duration.textContent = 'This runtime may last up to 0 seconds.';
                    duration.insertAdjacentHTML('beforeend', marker);
                    if (busy) duration.setAttribute('aria-busy', 'true');
                    setTimeout(() => {
                        node.innerHTML = '<p>You currently have 12.5 compute units available.</p>'
                            + '<p>This runtime may last up to 2 hours.</p>';
                    }, 150);
                }''', {"marker": marker, "busy": busy})
                result = await getRemainingQuota(self.page, timeout=2)
                self.assertEqual(result["remaining_quota"], 7200)

    async def test_hidden_spinner_does_not_hide_a_confirmed_duration(self):
        await self.fixture(SAMPLE)
        await self.page.locator('#contents p').last.evaluate('''node => {
            node.insertAdjacentHTML('beforeend', '<span role="progressbar" hidden>Loading</span>'
                + '<span role="progressbar" aria-valuenow="50">RAM usage</span>');
        }''')
        result = await getRemainingQuota(self.page, timeout=0.5)
        self.assertEqual(result["remaining_quota"], 6000)

    async def test_unrecognized_resources_raise_instead_of_inventing_values(self):
        await self.fixture("Resources are loading. CPU RAM Disk")
        with self.assertRaises(NeedsAttention):
            await getRemainingQuota(self.page, timeout=0.3)
