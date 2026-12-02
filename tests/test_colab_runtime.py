"""Runtime connection flows use local fixtures instead of allocating real runtimes."""

import importlib.util
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import os
from unittest.mock import AsyncMock, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.camoufox_browser import find_camoufox, launch_context
from camoufox_fixtures import record_actions
from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab_driver.start_runtime import check_runtime_connection, run
from zepuppeteer.tasks.colab_driver.runtime_keep_alive import run as keep_alive_runtime


CAMOUFOX = find_camoufox()
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


@unittest.skipUnless((os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and CAMOUFOX and HAS_PLAYWRIGHT, "Requires installed Camoufox, Playwright, and a desktop display")
class ColabRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-runtime-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await launch_context(self.playwright, CAMOUFOX, Profile("runtime-test", self.root / "browser"))
        self.addAsyncCleanup(self.browser.close)

    async def test_runtime_states_in_shadow_toolbar(self):
        page = await self.browser.new_page()
        cases = [
            ('<button aria-label="Connected to Python 3 backend">Connected</button>', "connected"),
            ('<button><span>RAM</span><span>Disk</span></button>', "connected"),
            ('<button>Connect</button>', "disconnected"),
            ('<button>Reconnect</button>', "disconnected"),
            ('<button>Connecting...</button><span>RAM</span><span>Disk</span>', "connecting"),
            ('<button>Restarting...</button>', "restarting"),
            ('<button>Restarting...</button><span>RAM</span><span>Disk</span>', "restarting"),
            ('<button>Connect</button><span>RAM</span><span>Disk</span>', "disconnected"),
            ('<button>Help</button>', "unknown"),
            ('<span hidden>RAM</span><span hidden>Disk</span>', "unknown"),
        ]
        for html, expected in cases:
            with self.subTest(expected=expected, html=html):
                await page.set_content('<p>RAM Disk Connected</p><colab-connect-button></colab-connect-button>')
                await page.locator("colab-connect-button").evaluate(
                    "(host, html) => { host.attachShadow({mode: 'open'}).innerHTML = html; }", html)
                status = await check_runtime_connection(page, timeout=0.1)
                if expected == "unknown":
                    self.assertTrue(status.startswith("unknown: "), status)
                    diagnostics = json.loads(status.removeprefix("unknown: "))
                    self.assertEqual(diagnostics["url"], page.url)
                    self.assertEqual(diagnostics["toolbar_count"], 1)
                    self.assertEqual(diagnostics["toolbar_visible"], "hidden" not in html)
                    if "Help" in html:
                        self.assertIn("Help", diagnostics["toolbar_snapshot"])
                else:
                    self.assertEqual(status, expected)
        await page.set_content("<p>RAM Disk Connected</p>")
        status = await check_runtime_connection(page, timeout=0.1)
        self.assertTrue(status.startswith("unknown: "), status)
        diagnostics = json.loads(status.removeprefix("unknown: "))
        self.assertEqual(diagnostics["toolbar_count"], 0)
        self.assertFalse(diagnostics["toolbar_visible"])

    async def test_waits_for_runtime_that_is_already_connecting(self):
        page = await self.browser.new_page()
        await page.set_content('<colab-connect-button><button>Connecting...</button></colab-connect-button>')
        await page.evaluate('''mw:() => setTimeout(() => {
            document.querySelector('colab-connect-button').innerHTML =
                '<button aria-label="Connected to Python 3 backend">Connected</button>';
        }, 50)''')
        self.assertEqual(await check_runtime_connection(page, timeout=2), "connected")

    async def task_fixture(self, toolbar, *, quota_units=12.5, runtime_duration="1 hour"):
        manifest = self.root / "profile.toml"
        manifest.write_text('[profile.platforms.colab]\nlogin_username="account@example.test"\n'
                            'notebook_url="https://colab.research.google.com/drive/test"\n'
                            'notebook_name="test.ipynb"\nauto_connect=true\n')
        if "Additional connection options" not in toolbar:
            toolbar += '''<button aria-label="Additional connection options" onclick="
                document.getElementById('resource-menu').hidden = false;">Options</button>
                <div id="resource-menu" hidden><button role="menuitem" onclick="
                    document.getElementById('resource-menu').hidden = true;
                    document.getElementById('quota-panel').hidden = false;">View resources</button></div>'''
        html = ('<title>test.ipynb - Colab</title><div role="menubar">File</div>'
                '<main>Notebook</main><button aria-label="Google Account: Test (account@example.test)">Account</button>'
                f'<colab-connect-button>{toolbar}</colab-connect-button>'
                '<colab-resource-display id="quota-panel" hidden>'
                f'<p>You currently have {quota_units} compute units available.</p>'
                f'<p>At your current usage level, this runtime may last up to {runtime_duration}.</p>'
                '</colab-resource-display>'
                '<div class="cell code" id="main-job"><textarea>train()</textarea><colab-run-button>'
                '<div class="cell-execution">Run cell</div></colab-run-button></div>'
                '<button onclick="document.querySelector(\'.cell-execution\').classList.add(\'running\')">'
                'Run all</button>')

        async def respond(route):
            await route.fulfill(content_type="text/html", body=html)

        await self.browser.route("**/*", respond)
        profile = Profile("runtime-test", self.root / "browser", manifest_path=manifest)
        return TaskContext(self.browser, profile, {}, {}, self.root, "test", "open")

    async def test_connected_task_succeeds(self):
        ctx = await self.task_fixture('<button><span>RAM</span><span>Disk</span></button>')
        result = await run(ctx)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.outputs, {"job_started": True, "last_cell_id": "main-job"})

    async def test_keep_alive_performs_one_real_action_on_existing_runtime(self):
        ctx = await self.task_fixture('<button><span>RAM</span><span>Disk</span></button>')
        ctx = replace(ctx, params={"verbose": False, "task_number": 2})
        before = len(self.browser.pages)
        with patch("zepuppeteer.tasks.colab_driver.start_runtime.asyncio", SimpleNamespace(sleep=AsyncMock())), \
                patch("zepuppeteer.websites.colab.ColabSite.run_all_and_wait_for_last_cell", AsyncMock()) as run_all:
            result = await keep_alive_runtime(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(result.outputs["task_number"], 2)
        self.assertIs(result.outputs["kept_alive"], True)
        self.assertEqual(len(self.browser.pages), before)
        run_all.assert_not_awaited()

    async def test_keep_alive_does_not_connect_a_disconnected_runtime(self):
        actions = []
        await record_actions(self.browser, "recordConnectionAction", actions)
        ctx = await self.task_fixture(self.connection_controls())

        async def quick_check(page, timeout=15):
            return await check_runtime_connection(page, timeout=0.1)

        with patch("zepuppeteer.tasks.colab_driver.runtime_keep_alive.check_runtime_connection", side_effect=quick_check):
            await assert_task_failure(self, keep_alive_runtime(ctx), "requires an already working runtime")
        self.assertEqual(actions, [])
        self.assertFalse(self.browser.pages[-1].is_closed())

    def connection_controls(self, *, connects=True):
        finish = """setTimeout(() => {
            document.getElementById('connect-main').hidden = true;
            document.getElementById('resources').hidden = false;
        }, 50);""" if connects else ""
        return f'''
            <button id="connect-main">Connect</button>
            <button aria-label="Additional connection options" onclick="
                recordConnectionAction('options');
                document.getElementById('hosted-menu').hidden = false;">Options</button>
            <div role="menu" id="hosted-menu" hidden>
                <button role="menuitem" onclick="
                    recordConnectionAction('hosted');
                    document.getElementById('hosted-menu').hidden = true;
                    document.getElementById('connect-main').textContent = 'Connecting...';
                    {finish}">Connect to a hosted runtime: T4</button>
                <button role="menuitem" onclick="
                    recordConnectionAction('resources');
                    document.getElementById('hosted-menu').hidden = true;
                    document.getElementById('quota-panel').hidden = false;">View resources</button>
            </div>
            <span id="resources" hidden><span>RAM</span><span>Disk</span></span>
        '''

    async def test_disconnected_task_connects_through_hosted_runtime_menu(self):
        actions = []
        await record_actions(self.browser, "recordConnectionAction", actions)
        ctx = await self.task_fixture(self.connection_controls())

        async def quick_check(page, timeout=15):
            return await check_runtime_connection(page, timeout=0.1 if timeout == 15 else 2)

        with patch("zepuppeteer.tasks.colab_driver.start_runtime.check_runtime_connection", side_effect=quick_check):
            result = await run(ctx)
        self.assertEqual(result.status, "success")
        self.assertEqual(actions, ["options", "hosted", "options", "resources"])

    async def test_exhausted_quota_after_startup_does_not_run_cells(self):
        actions = []
        await record_actions(self.browser, "recordConnectionAction", actions)
        ctx = await self.task_fixture(self.connection_controls(), quota_units=100, runtime_duration="0 seconds")

        async def quick_check(page, timeout=15):
            return await check_runtime_connection(page, timeout=0.1 if timeout == 15 else 2)

        with patch("zepuppeteer.tasks.colab_driver.start_runtime.check_runtime_connection", side_effect=quick_check), \
                patch("zepuppeteer.tasks.colab_driver.start_runtime.asyncio", SimpleNamespace(sleep=AsyncMock())):
            await assert_task_failure(self, run(ctx), "no remaining Colab runtime quota")
        self.assertEqual(actions, ["options", "hosted", "options", "resources"])
        page = self.browser.pages[-1]
        self.assertFalse(page.is_closed())
        self.assertEqual(await page.locator(".cell-execution.running").count(), 0)

    async def test_zero_compute_units_with_positive_runtime_starts_job(self):
        ctx = await self.task_fixture(
            '<button><span>RAM</span><span>Disk</span></button>', quota_units=0,
            runtime_duration="4 hours 10 minutes")
        with patch("zepuppeteer.tasks.colab_driver.start_runtime.asyncio", SimpleNamespace(sleep=AsyncMock())):
            result = await run(ctx)
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.outputs["job_started"])

    async def test_connection_timeout_keeps_page_for_failure_evidence(self):
        actions = []
        await record_actions(self.browser, "recordConnectionAction", actions)
        ctx = await self.task_fixture(self.connection_controls(connects=False))

        async def quick_check(page, timeout=15):
            return await check_runtime_connection(page, timeout=0.1)

        with patch("zepuppeteer.tasks.colab_driver.start_runtime.check_runtime_connection", side_effect=quick_check):
            await assert_task_failure(self, run(ctx), 'runtime is connecting')
        self.assertEqual(actions, ["options", "hosted"])
        page = self.browser.pages[-1]
        self.assertFalse(page.is_closed())
        self.assertTrue(await page.get_by_role("button", name="Connecting...", exact=True).is_visible())

    async def test_already_connecting_task_waits_without_requesting_another_runtime(self):
        ctx = await self.task_fixture('<button>Connecting...</button>')
        checks = 0

        async def progressing_check(page, timeout=15):
            nonlocal checks
            checks += 1
            if checks == 1:
                return "connecting"
            await page.locator("colab-connect-button").evaluate(
                "host => { host.innerHTML = '<span>RAM</span><span>Disk</span>'; }")
            return await check_runtime_connection(page, timeout=1)

        with patch("zepuppeteer.tasks.colab_driver.start_runtime.check_runtime_connection", side_effect=progressing_check):
            result = await run(ctx)
        self.assertEqual(result.status, "success")
        self.assertEqual(checks, 2)
