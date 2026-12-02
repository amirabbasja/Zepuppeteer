"""Run-all readiness tests simulate cell execution locally; no notebook code runs."""

import importlib.util
from html import escape
from pathlib import Path
import tempfile
import unittest
import os

from zepuppeteer.camoufox_browser import find_camoufox, launch_context
from zepuppeteer.models import NeedsAttention, Profile
from zepuppeteer.websites.colab import ColabSite


CAMOUFOX = find_camoufox()


@unittest.skipUnless((os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and CAMOUFOX and importlib.util.find_spec("playwright"), "Requires Camoufox, Playwright, and a desktop display")
class ColabExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-run-all-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await launch_context(self.playwright, CAMOUFOX, Profile("execution-test", self.root / "browser"))
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()

    async def fixture(self, script="", *, active="", code_cells=True, cleanup_source=None, source_mode="textarea"):
        cells = '''<div class="cell code" id="setup"><textarea>setup()</textarea>
                <colab-run-button></colab-run-button></div>
            <div class="cell code" id="main-job"><textarea>train()</textarea><colab-run-button></colab-run-button>
                <div class="output">Saved output from a previous run</div></div>
            <div class="cell text" id="trailing-markdown">Notes</div>''' if code_cells else ""
        if cleanup_source is not None:
            cells += f'''<div class="cell code" id="cleanup"><textarea>{escape(cleanup_source)}</textarea>
                <colab-run-button></colab-run-button></div>'''
        html = f'''<title>Test - Colab</title>{cells}
            <div id="dialogs"></div>
            <button onclick="window.clicks++; {script}">Run all Run all cells in notebook</button>
            <script>
                window.clicks = 0;
                for (const host of document.querySelectorAll('colab-run-button')) {{
                    host.attachShadow({{mode: 'open'}}).innerHTML = '<div class="cell-execution {active}">[ ]</div>';
                }}
                window.indicator = id => document.getElementById(id).querySelector('colab-run-button')
                    .shadowRoot.querySelector('.cell-execution');
            </script>'''
        if source_mode == "monaco":
            html += '''<script>
                for (const cell of document.querySelectorAll('.cell.code')) {
                    cell.dataset.source = cell.querySelector('textarea').value;
                    const editor = document.createElement('div'); editor.className = 'monaco-editor';
                    cell.prepend(editor); editor.append(cell.querySelector('textarea'));
                    cell.querySelector('textarea').value = 'only a visible editor fragment';
                }
                window.monaco = {editor: {getEditors: () => [...document.querySelectorAll('.cell.code')].map(cell => ({
                    getDomNode: () => cell.querySelector('.monaco-editor'),
                    getModel: () => ({getValue: () => cell.dataset.source})
                }))}};
            </script>'''

        async def respond(route):
            await route.fulfill(content_type="text/html", body=html)

        await self.page.route("https://colab.research.google.com/**", respond)
        await self.page.goto("https://colab.research.google.com/drive/local-test")

    async def test_waits_for_last_code_cell_running_not_earlier_cell_or_queue(self):
        await self.fixture('''indicator('setup').classList.add('running');
            indicator('main-job').classList.add('pending');
            setTimeout(() => {
                indicator('setup').classList.remove('running');
                indicator('main-job').classList.replace('pending', 'running');
            }, 100);''')
        cell_id = await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=2)
        self.assertEqual(cell_id, "main-job")
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 1)
        self.assertEqual(await self.page.locator("#main-job colab-run-button .running").count(), 1)

    async def test_training_start_does_not_wait_for_queued_cleanup(self):
        await self.fixture("indicator('main-job').classList.add('running'); "
                           "indicator('cleanup').classList.add('pending');",
                           cleanup_source="#cleanup\nsave_results()")
        cell_id = await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.5)
        self.assertEqual(cell_id, "main-job")
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 1)
        self.assertEqual(await self.page.locator("#cleanup colab-run-button .pending").count(), 1)

    async def test_cleanup_marker_is_read_from_full_monaco_source(self):
        await self.fixture("indicator('main-job').classList.add('running'); "
                           "indicator('cleanup').classList.add('pending');",
                           cleanup_source="#cleanup\nsave_results()", source_mode="monaco")
        cell_id = await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.5)
        self.assertEqual(cell_id, "main-job")

    async def test_cleanup_only_notebook_is_not_started(self):
        await self.fixture()
        await self.page.locator('.cell.code textarea').evaluate_all(
            "editors => editors.forEach(editor => editor.value = '#cleanup\\nsave_results()')")
        with self.assertRaisesRegex(NeedsAttention, "no code cells outside #cleanup"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.5)
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 0)

    async def test_unreadable_source_is_not_used_as_startup_target(self):
        await self.fixture()
        await self.page.locator('#main-job textarea').evaluate("editor => editor.remove()")
        with self.assertRaisesRegex(NeedsAttention, "full source"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.5)
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 0)

    async def test_queued_last_cell_is_not_reported_as_started(self):
        await self.fixture("indicator('setup').classList.add('running'); indicator('main-job').classList.add('pending');")
        with self.assertRaisesRegex(NeedsAttention, "did not start executing"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.1)
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 1)
        self.assertFalse(self.page.is_closed())

    async def test_saved_output_is_not_evidence_of_new_execution(self):
        await self.fixture()
        with self.assertRaisesRegex(NeedsAttention, "did not start executing"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=0.1)

    async def test_running_or_pending_work_is_not_started_again(self):
        for state in ("running", "pending"):
            with self.subTest(state=state):
                await self.fixture(active=state)
                with self.assertRaisesRegex(NeedsAttention, "already has running or queued"):
                    await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=1)
                self.assertEqual(await self.page.evaluate("mw:window.clicks"), 0)

    async def test_blocking_dialog_requires_attention(self):
        await self.fixture("document.getElementById('dialogs').innerHTML = '<div role=dialog>Input required</div>';")
        with self.assertRaisesRegex(NeedsAttention, "showing a dialog"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=2)

    async def test_no_code_cells_requires_attention(self):
        await self.fixture(code_cells=False)
        with self.assertRaisesRegex(NeedsAttention, "no rendered code cells"):
            await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=1)
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 0)

    async def test_invalid_job_start_timeout_is_rejected(self):
        await self.fixture()
        for timeout in (0, -1, True, "300", float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                await ColabSite(self.page).run_all_and_wait_for_last_cell(timeout_seconds=timeout)
        self.assertEqual(await self.page.evaluate("mw:window.clicks"), 0)
