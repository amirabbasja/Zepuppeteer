"""Runtime shutdown checks use mocks and locally intercepted notebook pages."""

import asyncio
from dataclasses import replace
import importlib.util
from html import escape
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import os
from unittest.mock import AsyncMock, Mock, call, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.camoufox_browser import find_camoufox, launch_context
from camoufox_fixtures import record_actions
from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab_driver.stop_runtime import run
from zepuppeteer.tasks.colab_driver.start_runtime import check_runtime_connection
from zepuppeteer.websites.colab import ColabSite
from zepuppeteer.workflows import load_workflow, resolve_tasks


MODULE = "zepuppeteer.tasks.colab_driver.stop_runtime"
SHARED = "zepuppeteer.tasks.colab_driver.start_runtime"
CAMOUFOX = find_camoufox()


class StopRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-stop-runtime-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        manifest = root / "profile.toml"
        manifest.write_text(
            '[profile.platforms.colab]\nlogin_username="account@example.test"\n'
            'notebook_url="https://colab.research.google.com/drive/test"\n'
            'notebook_name="test.ipynb"\nauto_connect=true\n'
        )
        self.page = SimpleNamespace(
            url="https://colab.research.google.com/drive/test",
            title=AsyncMock(return_value="test.ipynb - Colab"), close=AsyncMock(),
        )
        self.browser = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=self.page))
        self.ctx = TaskContext(
            self.browser, Profile("acc-5", root / "browser", manifest_path=manifest),
            {"verbose": False}, {}, root, "test", "colab_driver.stop_runtime",
        )
        self.navigation = SimpleNamespace(open_notebook=AsyncMock())
        self.site = SimpleNamespace(
            interrupt_execution=AsyncMock(), run_cleanup_cell=AsyncMock(return_value="cleanup"),
            stop_runtime=AsyncMock(return_value=True),
        )
        self.enterContext(patch(f"{SHARED}.ColabSite", return_value=self.navigation))
        self.enterContext(patch(f"{MODULE}.ColabSite", return_value=self.site))
        self.login = self.enterContext(patch(f"{SHARED}.check_login", AsyncMock(return_value="logged_in")))
        self.runtime = self.enterContext(patch(
            f"{MODULE}.check_runtime_connection", AsyncMock(side_effect=["connected", "connected", "disconnected"]),
        ))

    def test_workflow_resolves_stop_runtime_task(self):
        workflow = load_workflow("config/workflows/colab_driver_stop_runtime.toml")
        self.assertIs(resolve_tasks(workflow)["colab_driver.stop_runtime"], run)

    async def test_resumed_shutdown_reattaches_browser_before_cleanup(self):
        reconnect = SimpleNamespace(click=AsyncMock())
        self.page.locator = lambda selector: SimpleNamespace(
            get_by_role=lambda *args, **kwargs: SimpleNamespace(first=reconnect))
        self.runtime.side_effect = ["disconnected", "connected", "connected", "disconnected"]
        result = await run(replace(self.ctx, resuming=True))
        self.assertIs(result["success"], True, result["error"])
        reconnect.click.assert_awaited_once()
        self.site.stop_runtime.assert_awaited_once()

    async def test_success_verifies_disconnection_and_retains_workflow_page(self):
        order = Mock()
        order.attach_mock(self.site.interrupt_execution, "interrupt")
        order.attach_mock(self.site.run_cleanup_cell, "cleanup")
        order.attach_mock(self.site.stop_runtime, "stop")
        order.attach_mock(self.page.close, "close")
        result = await run(self.ctx)
        self.assertIs(result["success"], True)
        self.assertEqual(result.outputs, {"runtime_status": "disconnected", "runtime_stopped": True,
                                          "cleanup_completed": True, "cleanup_cell_id": "cleanup"})
        self.navigation.open_notebook.assert_awaited_once_with(self.page.url)
        self.login.assert_awaited_once_with(self.page, "account@example.test")
        self.site.stop_runtime.assert_awaited_once_with(timeout_seconds=60)
        self.assertEqual(self.runtime.await_args_list, [call(self.page), call(self.page, timeout=1),
                                                       call(self.page, timeout=1)])
        self.assertEqual(order.mock_calls, [
            call.interrupt(timeout_seconds=60), call.cleanup(timeout_seconds=300, allow_connecting=True),
            call.stop(timeout_seconds=60),
        ])
        self.page.close.assert_not_awaited()

    async def test_disconnected_runtime_is_skipped_without_starting_cleanup(self):
        self.runtime.side_effect = ["disconnected"]
        result = await run(self.ctx)
        self.assertIs(result["success"], True)
        self.assertEqual(result.status, "skipped")
        self.assertIs(result.outputs["runtime_stopped"], False)
        self.assertIs(result.outputs["cleanup_completed"], False)
        self.site.interrupt_execution.assert_not_awaited()
        self.site.run_cleanup_cell.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_connecting_runtime_can_be_interrupted_cleaned_up_and_stopped(self):
        for initial, after_interrupt in (
            ("connecting", "connecting"), ("connecting", "connected"), ("connected", "connecting"),
        ):
            with self.subTest(initial=initial, after_interrupt=after_interrupt):
                self.runtime.side_effect = [initial, after_interrupt, "disconnected"]
                result = await run(self.ctx)
                self.assertIs(result["success"], True, result["error"])
                self.assertIs(result.outputs["cleanup_completed"], True)
                self.assertIs(result.outputs["runtime_stopped"], True)

    async def test_unverified_shutdown_fails_and_preserves_page(self):
        for requested in (True, False):
            for status in ("connected", "connecting", "restarting", "unknown: no toolbar"):
                with self.subTest(requested=requested, status=status):
                    self.site.stop_runtime.return_value = requested
                    self.runtime.side_effect = ["connected", "connected", status]
                    result = await assert_task_failure(self, run(self.ctx), "shutdown could not be verified")
                    self.assertIs(result["needs_attention"], True)
        self.page.close.assert_not_awaited()

    async def test_configurable_stop_timeout_is_passed_to_adapter(self):
        await run(replace(self.ctx, params={"verbose": False, "interrupt_timeout_seconds": 120,
                                           "cleanup_timeout_seconds": 180, "stop_timeout_seconds": 90}))
        self.site.interrupt_execution.assert_awaited_once_with(timeout_seconds=120)
        self.site.run_cleanup_cell.assert_awaited_once_with(timeout_seconds=180, allow_connecting=True)
        self.site.stop_runtime.assert_awaited_once_with(timeout_seconds=90)

    async def test_wrong_account_does_not_stop_runtime(self):
        self.login.return_value = "wrong_account"
        await assert_task_failure(self, run(self.ctx), "wrong_account")
        self.site.stop_runtime.assert_not_awaited()

    async def test_wrong_notebook_does_not_stop_runtime(self):
        self.page.title.return_value = "other.ipynb - Colab"
        await assert_task_failure(self, run(self.ctx), "Notebook name mismatch")
        self.site.stop_runtime.assert_not_awaited()

    async def test_required_vpn_is_checked_before_navigation(self):
        with patch(f"{SHARED}.vpn_required", return_value=True):
            await assert_task_failure(self, run(self.ctx), "browser was not launched through its VPN")
        self.browser.new_page.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()

    async def test_stop_failure_preserves_page_for_evidence(self):
        self.site.stop_runtime.side_effect = NeedsAttention("Stop confirmation unavailable")
        await assert_task_failure(self, run(self.ctx), "Stop confirmation unavailable")
        self.assertEqual(self.runtime.await_count, 2)
        self.page.close.assert_not_awaited()

    async def test_cancellation_propagates(self):
        self.site.stop_runtime.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await run(self.ctx)

    async def test_interruption_failure_prevents_cleanup_and_shutdown(self):
        self.site.interrupt_execution.side_effect = NeedsAttention("Notebook execution did not stop")
        await assert_task_failure(self, run(self.ctx), "execution did not stop")
        self.site.run_cleanup_cell.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_cleanup_failure_prevents_shutdown(self):
        self.site.run_cleanup_cell.side_effect = NeedsAttention("The #cleanup cell failed")
        await assert_task_failure(self, run(self.ctx), "#cleanup cell failed")
        self.site.stop_runtime.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_disconnection_after_interrupt_prevents_cleanup(self):
        self.runtime.side_effect = ["connected", "disconnected"]
        await assert_task_failure(self, run(self.ctx), "disconnected before the #cleanup cell")
        self.site.run_cleanup_cell.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()

    async def test_unverified_initial_runtime_does_not_start_cleanup(self):
        for status in ("restarting", "unknown"):
            with self.subTest(status=status):
                self.runtime.side_effect = [status]
                await assert_task_failure(self, run(self.ctx), "a connected runtime is required")
        self.site.interrupt_execution.assert_not_awaited()
        self.site.run_cleanup_cell.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()

    async def test_unconfigured_profile_is_skipped_without_navigation(self):
        self.ctx.profile.manifest_path.write_text("[profile]\n")
        result = await run(replace(self.ctx, params={}))
        self.assertEqual(result.status, "skipped")
        self.browser.new_page.assert_not_awaited()
        self.site.stop_runtime.assert_not_awaited()

    async def test_invalid_timeout_is_rejected_without_touching_page(self):
        for timeout in (None, True, 0, -1, "60", float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "finite positive"):
                await ColabSite(None).stop_runtime(timeout_seconds=timeout)
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "finite positive"):
                await ColabSite(None).interrupt_execution(timeout_seconds=timeout)
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "finite positive"):
                await ColabSite(None).run_cleanup_cell(timeout_seconds=timeout)


@unittest.skipUnless((os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and CAMOUFOX and importlib.util.find_spec("playwright"), "Requires Camoufox, Playwright, and a desktop display")
class StopRuntimeBrowserTests(unittest.IsolatedAsyncioTestCase):
    cleanup_actions = ["interrupt", "code-stopped", "cleanup-start", "cleanup-finish"]

    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-stop-browser-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await launch_context(self.playwright, CAMOUFOX, Profile("stop-test", self.root / "browser"))
        self.addAsyncCleanup(self.browser.close)
        self.actions = []
        await record_actions(self.browser, "recordStopAction", self.actions)
        self.enterContext(patch(f"{MODULE}.ColabSite", side_effect=lambda page: ColabSite(page, timeout_ms=5000)))

        async def quick_runtime_check(page, timeout=15):
            return await check_runtime_connection(page, timeout=min(timeout, 0.1))

        self.enterContext(patch(f"{MODULE}.check_runtime_connection", side_effect=quick_runtime_check))

    async def fixture(self, *, mode="confirm", connected=True, disabled=False, command=True,
                      active="running", interrupt_mode="normal", cleanup_mode="normal",
                      cleanup_source="#cleanup\nsave_checkpoint()", duplicate_cleanup=False,
                      source_mode="textarea", toolbar_state=None,
                      confirmation_message="Disconnect and delete runtime?", confirmation_kind="dialog"):
        manifest = self.root / "profile.toml"
        manifest.write_text(
            '[profile.platforms.colab]\nlogin_username="account@example.test"\n'
            'notebook_url="https://colab.research.google.com/drive/test"\n'
            'notebook_name="test.ipynb"\nauto_connect=true\n'
        )
        html = '''<!doctype html><title>test.ipynb - Colab</title>
            <div role="menubar"><button onclick="document.getElementById('runtime-menu').hidden=false">Runtime</button></div>
            <main>Notebook</main>
            __CELLS__
            <button aria-label="Google Account: Test (account@example.test)">Account</button>
            <colab-connect-button>__TOOLBAR__</colab-connect-button>
            <div id="runtime-menu" role="menu" hidden>__COMMAND__</div>
            __CONFIRMATION_DIALOG__
            <button onclick="recordStopAction('run-all')">Run all</button>
            <script>
              const mode = __MODE__;
              const interruptMode = __INTERRUPT_MODE__;
              const cleanupMode = __CLEANUP_MODE__;
              window.cleanupDone = false;
              const confirmation = document.getElementById('confirmation');
              if (confirmation.tagName === 'MD-DIALOG') {
                confirmation.attachShadow({mode: 'open'}).innerHTML = `
                  <dialog role="alertdialog" aria-labelledby="headline">
                    <div id="headline"><slot name="headline"></slot></div>
                    <slot name="content"></slot><slot name="actions"></slot>
                  </dialog>`;
                for (const action of confirmation.querySelectorAll('md-filled-button, md-text-button')) {
                  action.attachShadow({mode: 'open'}).innerHTML = '<button><slot></slot></button>';
                }
              }
              const indicators = () => [...document.querySelectorAll('colab-run-button')]
                .map(host => host.shadowRoot.querySelector('.cell-execution'));
              for (const host of document.querySelectorAll('colab-run-button')) {
                host.attachShadow({mode: 'open'}).innerHTML =
                  '<div class="cell-execution ' + (host.dataset.state || '') + '">[1]</div>';
              }
              function requestInterrupt() {
                recordStopAction('interrupt');
                document.getElementById('runtime-menu').hidden = true;
                if (interruptMode === 'timeout') return;
                setTimeout(() => {
                  for (const indicator of indicators()) indicator.className = 'cell-execution';
                  recordStopAction('code-stopped');
                  if (interruptMode === 'disconnect') finishStop();
                }, 50);
              }
              function runCleanup() {
                if (indicators().some(indicator => indicator.matches('.running, .pending'))) {
                  recordStopAction('cleanup-before-stop'); return;
                }
                const indicator = document.getElementById('cleanup').querySelector('colab-run-button')
                  .shadowRoot.querySelector('.cell-execution');
                if (cleanupMode === 'never-starts') { recordStopAction('cleanup-click'); return; }
                if (cleanupMode === 'queue-cancelled') {
                  indicator.className = 'cell-execution pending';
                  indicator.className = 'cell-execution';
                  recordStopAction('cleanup-cancelled'); return;
                }
                indicator.className = 'cell-execution running';
                recordStopAction('cleanup-start');
                if (cleanupMode === 'timeout') return;
                const finish = () => {
                  if (cleanupMode === 'error') {
                    indicator.className = 'cell-execution error';
                    recordStopAction('cleanup-error'); return;
                  }
                  indicator.className = 'cell-execution';
                  if (cleanupMode === 'disconnect') {
                    recordStopAction('cleanup-disconnected'); finishStop(); return;
                  }
                  window.cleanupDone = true;
                  recordStopAction('cleanup-finish');
                };
                if (cleanupMode === 'fast') finish();
                else setTimeout(finish, 50);
              }
              function requestStop() {
                if (!window.cleanupDone) recordStopAction('shutdown-before-cleanup');
                recordStopAction('stop');
                document.getElementById('runtime-menu').hidden = true;
                if (mode === 'immediate') { finishStop(); return; }
                if (mode === 'timeout') return;
                if (mode === 'unrelated') {
                  document.getElementById('confirmation-text').textContent = 'Unrelated authorization prompt';
                  const headline = confirmation.querySelector('[slot="headline"]');
                  if (headline) headline.textContent = 'Authorization';
                }
                setTimeout(() => {
                  confirmation.hidden = false;
                  if (confirmation.shadowRoot) {
                    confirmation.setAttribute('open', '');
                    confirmation.shadowRoot.querySelector('dialog').showModal();
                  }
                }, 50);
              }
              function finishStop() {
                if (confirmation.shadowRoot) confirmation.shadowRoot.querySelector('dialog').close();
                confirmation.removeAttribute('open');
                confirmation.hidden = true;
                document.querySelector('colab-connect-button').innerHTML = '<button>Connect</button>';
              }
            </script>'''
        confirmation_dialog = '''<div id="confirmation" role="dialog" hidden>
              <p id="confirmation-text">__CONFIRMATION_MESSAGE__</p>
              <button onclick="recordStopAction('confirm'); finishStop()">Yes</button>
              <button onclick="recordStopAction('cancel')">Cancel</button>
            </div>'''
        if confirmation_kind == "material":
            # Match Colab's captured md-dialog: the alertdialog is in shadow DOM,
            # while its message and action buttons are slotted light DOM.
            confirmation_dialog = '''<md-dialog id="confirmation" type="alert" hidden>
              <div slot="headline">Disconnect and delete runtime</div>
              <form slot="content" method="dialog" id="dialog-form">
                <p id="confirmation-text">__CONFIRMATION_MESSAGE__</p>
              </form>
              <div slot="actions">
                <md-text-button dialogaction="cancel" value="cancel" form="dialog-form"
                  onclick="recordStopAction('cancel')">Cancel</md-text-button>
                <md-filled-button dialogaction="ok" value="ok" form="dialog-form" autofocus
                  onclick="recordStopAction('confirm'); finishStop()">Yes</md-filled-button>
              </div>
            </md-dialog>'''
        html = html.replace('__CONFIRMATION_DIALOG__', confirmation_dialog)
        toolbar = ('<button aria-label="Connected to Python 3 backend">Connected</button>'
                   if connected else '<button>Connect</button>')
        if toolbar_state is not None:
            toolbar = f'<button>{escape(toolbar_state)}</button>'
        menu_item = ('<button role="menuitem" ' + ('disabled ' if disabled else '')
                     + 'onclick="requestStop()">Disconnect and delete runtime</button>')
        menu = '<button role="menuitem" onclick="requestInterrupt()">Interrupt execution</button>'
        if command:
            menu += menu_item
        cells = f'''<div class="cell code" id="training"><textarea>train_forever()</textarea>
              <colab-run-button data-state="{active}"></colab-run-button>
              <div class="output">#cleanup in saved output is not a cleanup cell</div></div>
            <div class="cell code" id="cleanup"><textarea>\n{escape(cleanup_source)}</textarea>
              <colab-run-button onclick="runCleanup()"></colab-run-button>
              <div class="output">Saved output from an old cleanup run</div></div>
            <div class="cell text" id="notes"><textarea>#cleanup</textarea></div>'''
        if duplicate_cleanup:
            cells += '<div class="cell code" id="cleanup-copy"><textarea>#cleanup\nother_cleanup()</textarea></div>'
        if source_mode == "monaco":
            cells += '''<script>
                for (const cell of document.querySelectorAll('.cell.code')) {
                  cell.dataset.source = cell.querySelector('textarea').value;
                  const editor = document.createElement('div'); editor.className = 'monaco-editor';
                  cell.prepend(editor); editor.append(cell.querySelector('textarea'));
                  cell.querySelector('textarea').value = '#cleanup visible fragment';
                }
                window.monaco = {editor: {getEditors: () => [...document.querySelectorAll('.cell.code')].map(cell => ({
                  getDomNode: () => cell.querySelector('.monaco-editor'),
                  getModel: () => ({getValue: () => cell.dataset.source})
                }))}};
            </script>'''
        html = html.replace('__CELLS__', cells).replace('__TOOLBAR__', toolbar).replace('__COMMAND__', menu)
        html = html.replace('__CONFIRMATION_MESSAGE__', escape(confirmation_message))
        html = html.replace('__MODE__', json.dumps(mode))
        html = html.replace('__INTERRUPT_MODE__', json.dumps(interrupt_mode)).replace('__CLEANUP_MODE__', json.dumps(cleanup_mode))

        async def respond(route):
            await route.fulfill(content_type="text/html", body=html)

        await self.browser.route("**/*", respond)
        profile = Profile("stop-test", self.root / "browser", manifest_path=manifest)
        return TaskContext(self.browser, profile, {"verbose": False, "interrupt_timeout_seconds": 5,
                                                  "cleanup_timeout_seconds": 5, "stop_timeout_seconds": 5},
                           {}, self.root, "test", "colab_driver.stop_runtime")

    async def test_confirms_shutdown_and_verifies_disconnected_toolbar(self):
        ctx = await self.fixture()
        before = len(self.browser.pages)
        result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertIs(result.outputs["runtime_stopped"], True)
        self.assertIs(result.outputs["cleanup_completed"], True)
        self.assertEqual(result.outputs["cleanup_cell_id"], "cleanup")
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])
        self.assertEqual(len(self.browser.pages), before)

    async def test_reset_runtime_confirmation_clicks_yes(self):
        message = ("Are you sure you want to reset this runtime? The state of this runtime, "
                   "including all local variables and files, will be lost.")
        result = await run(await self.fixture(confirmation_message=message))
        self.assertIs(result["success"], True, result["error"])
        self.assertIs(result.outputs["runtime_stopped"], True)
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_material_reset_confirmation_clicks_yes(self):
        message = ("Are you sure you want to reset this runtime? The state of this runtime, "
                   "including all local variables and files, will be lost.")
        result = await run(await self.fixture(confirmation_kind="material", confirmation_message=message))
        self.assertIs(result["success"], True, result["error"])
        self.assertIs(result.outputs["runtime_stopped"], True)
        self.assertEqual(result.outputs["runtime_status"], "disconnected")
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_unrelated_material_confirmation_is_not_accepted(self):
        ctx = await self.fixture(confirmation_kind="material", mode="unrelated")
        await assert_task_failure(self, run(ctx), "showing a dialog")
        self.assertEqual(self.actions, self.cleanup_actions + ["stop"])
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_stuck_connecting_toolbar_allows_cleanup_and_shutdown(self):
        for state in ("Connecting...", "Reconnecting...", "Allocating...", "Initializing..."):
            with self.subTest(state=state):
                self.actions.clear()
                result = await run(await self.fixture(toolbar_state=state))
                self.assertIs(result["success"], True, result["error"])
                self.assertIs(result.outputs["cleanup_completed"], True)
                self.assertIs(result.outputs["runtime_stopped"], True)
                self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_actual_disconnection_during_cleanup_with_stuck_toolbar_prevents_shutdown(self):
        ctx = await self.fixture(toolbar_state="Connecting...", cleanup_mode="disconnect")
        await assert_task_failure(self, run(ctx), "disconnected before #cleanup completion")
        self.assertEqual(self.actions, ["interrupt", "code-stopped", "cleanup-start", "cleanup-disconnected"])
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_shutdown_without_confirmation_is_supported(self):
        result = await run(await self.fixture(mode="immediate"))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.actions, self.cleanup_actions + ["stop"])

    async def test_disconnected_runtime_is_skipped_without_running_cleanup(self):
        result = await run(await self.fixture(mode="immediate", connected=False))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(result.status, "skipped")
        self.assertIs(result.outputs["runtime_stopped"], False)
        self.assertIs(result.outputs["cleanup_completed"], False)
        self.assertEqual(self.actions, [])

    async def test_fast_cleanup_is_observed_even_when_it_finishes_between_polls(self):
        result = await run(await self.fixture(cleanup_mode="fast"))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_disabled_stop_command_and_disconnected_toolbar_are_skipped(self):
        result = await run(await self.fixture(connected=False, disabled=True))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(result.status, "skipped")
        self.assertEqual(self.actions, [])

    async def test_disabled_stop_command_on_connected_runtime_fails(self):
        ctx = await self.fixture(disabled=True)
        await assert_task_failure(self, run(ctx), "shutdown could not be verified")
        self.assertEqual(self.actions, self.cleanup_actions)
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_missing_command_returns_attention_without_stopping(self):
        ctx = await self.fixture(command=False)
        await assert_task_failure(self, run(ctx), "Could not select or confirm")
        self.assertEqual(self.actions, self.cleanup_actions)
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_shutdown_timeout_is_not_reported_as_success(self):
        ctx = await self.fixture(mode="timeout")
        await assert_task_failure(self, run(ctx), "did not disconnect")
        self.assertEqual(self.actions, self.cleanup_actions + ["stop"])
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_unrelated_confirmation_is_not_accepted(self):
        ctx = await self.fixture(mode="unrelated")
        await assert_task_failure(self, run(ctx), "showing a dialog")
        self.assertEqual(self.actions, self.cleanup_actions + ["stop"])
        self.assertFalse(self.browser.pages[-1].is_closed())

    async def test_idle_notebook_runs_cleanup_without_an_interrupt_request(self):
        result = await run(await self.fixture(active=""))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.actions, ["cleanup-start", "cleanup-finish", "stop", "confirm"])

    async def test_queued_work_is_interrupted_before_cleanup(self):
        result = await run(await self.fixture(active="pending"))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_interrupt_timeout_prevents_cleanup_and_shutdown(self):
        ctx = await self.fixture(interrupt_mode="timeout")
        await assert_task_failure(self, run(ctx), "execution did not stop")
        self.assertEqual(self.actions, ["interrupt"])

    async def test_cleanup_timeout_prevents_shutdown(self):
        ctx = await self.fixture(cleanup_mode="timeout")
        await assert_task_failure(self, run(ctx), "#cleanup cell did not finish")
        self.assertEqual(self.actions, ["interrupt", "code-stopped", "cleanup-start"])

    async def test_cleanup_error_prevents_shutdown(self):
        ctx = await self.fixture(cleanup_mode="error")
        await assert_task_failure(self, run(ctx), "#cleanup cell failed")
        self.assertEqual(self.actions, ["interrupt", "code-stopped", "cleanup-start", "cleanup-error"])

    async def test_saved_output_and_cancelled_queue_do_not_prove_cleanup_ran(self):
        for mode in ("never-starts", "queue-cancelled"):
            with self.subTest(mode=mode):
                self.actions.clear()
                ctx = await self.fixture(cleanup_mode=mode)
                await assert_task_failure(self, run(ctx), "#cleanup cell did not finish")
                self.assertNotIn("stop", self.actions)
                self.assertNotIn("cleanup-start", self.actions)

    async def test_marker_must_be_the_first_line_of_a_code_cell(self):
        for source in ("print('before')\n#cleanup", "\n#cleanup", "#cleanup later", "#Cleanup"):
            with self.subTest(source=source):
                self.actions.clear()
                ctx = await self.fixture(cleanup_source=source)
                await assert_task_failure(self, run(ctx), "exactly one code cell whose first line is #cleanup")
                self.assertEqual(self.actions, ["interrupt", "code-stopped"])

    async def test_duplicate_cleanup_cells_prevent_execution_and_shutdown(self):
        ctx = await self.fixture(duplicate_cleanup=True)
        await assert_task_failure(self, run(ctx), "exactly one code cell")
        self.assertEqual(self.actions, ["interrupt", "code-stopped"])

    async def test_full_monaco_source_identifies_cleanup(self):
        result = await run(await self.fixture(source_mode="monaco"))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.actions, self.cleanup_actions + ["stop", "confirm"])

    async def test_runtime_disconnection_after_interrupt_prevents_cleanup(self):
        ctx = await self.fixture(interrupt_mode="disconnect")
        await assert_task_failure(self, run(ctx), "disconnected before the #cleanup")
        self.assertEqual(self.actions, ["interrupt", "code-stopped"])

    async def test_runtime_disconnection_during_cleanup_prevents_shutdown_request(self):
        ctx = await self.fixture(cleanup_mode="disconnect")
        await assert_task_failure(self, run(ctx), "disconnected before #cleanup completion")
        self.assertEqual(self.actions, ["interrupt", "code-stopped", "cleanup-start", "cleanup-disconnected"])
