"""Keep-alive tasks must use an existing runtime without starting notebook code."""

import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab.runtime_keep_alive import run
from zepuppeteer.workflows import load_workflow, resolve_tasks


MODULE = "zepuppeteer.tasks.colab.runtime_keep_alive"
SHARED = "zepuppeteer.tasks.colab.start_runtime"


class RuntimeKeepAliveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-keepalive-task-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        manifest = root / "profile.toml"
        manifest.write_text(
            '[profile.platforms.colab]\nlogin_username="account@example.test"\n'
            'notebook_url="https://colab.research.google.com/drive/test"\n'
            'notebook_name="test.ipynb"\nauto_connect=true\n'
        )
        self.controls = SimpleNamespace(click=AsyncMock())
        self.page = SimpleNamespace(
            url="https://colab.research.google.com/drive/test",
            title=AsyncMock(return_value="test.ipynb - Colab"), close=AsyncMock(),
            get_by_role=lambda *args, **kwargs: self.controls,
        )
        self.browser = SimpleNamespace(new_page=AsyncMock(return_value=self.page))
        self.ctx = TaskContext(
            self.browser, Profile("acc-5", root / "browser", manifest_path=manifest),
            {"verbose": False}, {}, root, "test", "colab.runtime_keep_alive",
        )
        self.site = SimpleNamespace(
            open_notebook=AsyncMock(), run_all_and_wait_for_last_cell=AsyncMock(),
        )
        self.enterContext(patch(f"{SHARED}.ColabSite", return_value=self.site))
        self.login = self.enterContext(patch(f"{SHARED}.check_login", AsyncMock(return_value="logged_in")))
        self.runtime = self.enterContext(patch(
            f"{MODULE}.check_runtime_connection", AsyncMock(return_value="connected"),
        ))
        self.action = self.enterContext(patch(f"{MODULE}.keepAlive", AsyncMock(return_value=5)))
        self.output = self.enterContext(patch(f"{MODULE}.get_last_cell_output", AsyncMock(return_value="unchanged")))
        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=AsyncMock())))

    def tearDown(self):
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
        self.controls.click.assert_not_awaited()

    def test_workflow_resolves_keep_alive_task(self):
        workflow = load_workflow("config/workflows/colab_runtime_keep_alive.toml")
        self.assertIs(resolve_tasks(workflow)["colab.runtime_keep_alive"], run)

    def test_session_workflow_resolves_start_keep_alive_then_stop(self):
        workflow = load_workflow("config/workflows/colab_session.toml")
        self.assertEqual([step.task for step in workflow.steps], [
            "colab.start_runtime", "colab.runtime_keep_alive", "colab.stop_runtime",
        ])
        self.assertEqual(workflow.steps[1].input_from, "start")
        self.assertEqual(workflow.steps[2].input_from, "keep_alive")
        self.assertEqual(workflow.steps[1].params, {
            "duration_minutes": 120, "every_minutes": 15, "task_number": 1,
        })
        self.assertGreater(workflow.steps[1].timeout_seconds, 7200)
        self.assertEqual(len(resolve_tasks(workflow)), 3)

    async def test_connected_runtime_performs_one_random_action(self):
        result = await run(self.ctx)

        self.assertIs(result["success"], True)
        self.assertEqual(result.outputs, {"runtime_status": "connected", "kept_alive": True, "task_number": 5})
        self.site.open_notebook.assert_awaited_once_with(self.page.url)
        self.login.assert_awaited_once_with(self.page, "account@example.test")
        self.action.assert_awaited_once_with(self.page, random=True)
        self.page.close.assert_awaited_once()

    async def test_explicit_action_is_performed_exactly_once(self):
        for number in range(1, 6):
            with self.subTest(number=number):
                self.action.reset_mock()
                self.action.return_value = number
                ctx = replace(self.ctx, params={"verbose": False, "task_number": number})
                result = await run(ctx)
                self.assertIs(result["success"], True)
                self.assertEqual(result.outputs["task_number"], number)
                self.action.assert_awaited_once_with(self.page, task_number=number)

    def timed_clock(self):
        self.elapsed = 0

        async def sleep(delay):
            self.page.close.assert_not_awaited()
            self.elapsed += delay

        self.enterContext(patch(f"{MODULE}.time", SimpleNamespace(monotonic=lambda: self.elapsed)))
        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=sleep)))

    async def test_two_hour_window_runs_every_fifteen_minutes_without_action_drift(self):
        self.timed_clock()
        action_times = []

        async def action(page, task_number):
            action_times.append(self.elapsed)
            self.elapsed += 30
            return task_number

        self.action.side_effect = action
        ctx = replace(self.ctx, params={"verbose": False, "task_number": 1,
                                        "duration_minutes": 120, "every_minutes": 15})
        result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(action_times, list(range(0, 7200, 900)))
        self.assertEqual(self.elapsed, 7200)
        self.assertEqual(result.outputs["actions_performed"], 8)
        self.assertEqual(result.outputs["duration_minutes"], 120)
        self.assertEqual(self.runtime.await_count, 8)
        self.browser.new_page.assert_awaited_once()
        self.page.close.assert_awaited_once()

    async def test_short_window_waits_until_deadline_without_an_extra_action(self):
        self.timed_clock()
        result = await run(replace(self.ctx, params={"verbose": False, "duration_minutes": 2}))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.elapsed, 120)
        self.assertEqual(result.outputs["actions_performed"], 1)
        self.action.assert_awaited_once_with(self.page, random=True)

    async def test_timed_window_detects_connection_loss_before_next_action(self):
        self.timed_clock()
        self.runtime.side_effect = ["connected", "disconnected"]
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 120, "every_minutes": 15})
        await assert_task_failure(self, run(ctx), "requires an already working runtime")
        self.assertEqual(self.elapsed, 900)
        self.action.assert_awaited_once()
        self.page.close.assert_not_awaited()

    async def test_cancellation_during_timed_wait_propagates(self):
        self.timed_clock()
        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=AsyncMock(side_effect=asyncio.CancelledError))))
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 120})
        with self.assertRaises(asyncio.CancelledError):
            await run(ctx)
        self.action.assert_awaited_once()
        self.page.close.assert_not_awaited()

    async def test_invalid_window_options_fail_before_navigation(self):
        for field in ("duration_minutes", "every_minutes"):
            for value in (None, True, False, 0, -1, "15", float("nan"), float("inf")):
                with self.subTest(field=field, value=value):
                    params = {"duration_minutes": 120, "every_minutes": 15, field: value}
                    await assert_task_failure(self, run(replace(self.ctx, params=params)), "finite positive")
        await assert_task_failure(self, run(replace(self.ctx, params={"every_minutes": 15})),
                                  "every_minutes requires duration_minutes")
        self.browser.new_page.assert_not_awaited()

    async def test_invalid_action_fails_before_navigation(self):
        for number in (None, True, False, 0, 6, 1.5, "1"):
            with self.subTest(number=number):
                ctx = replace(self.ctx, params={"task_number": number})
                await assert_task_failure(self, run(ctx), "task_number must be an integer from 1 to 5")
        self.browser.new_page.assert_not_awaited()
        self.action.assert_not_awaited()

    async def test_inactive_runtime_is_not_started_even_with_auto_connect(self):
        for status in ("disconnected", "restarting", "unknown: missing toolbar"):
            with self.subTest(status=status):
                self.runtime.return_value = status
                result = await assert_task_failure(self, run(self.ctx), "requires an already working runtime")
                self.assertIs(result["needs_attention"], True)
        self.action.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_connecting_toolbar_can_finish_loading_an_existing_runtime(self):
        self.runtime.side_effect = ["connecting", "connected"]
        result = await run(self.ctx)
        self.assertIs(result["success"], True)
        self.action.assert_awaited_once()

    async def test_changing_live_output_verifies_a_stuck_connecting_toolbar(self):
        self.runtime.return_value = "connecting"
        self.output.side_effect = ["before", "after"]
        result = await run(self.ctx)
        self.assertIs(result["success"], True)
        self.action.assert_awaited_once()

    async def test_unchanged_saved_output_does_not_prove_runtime_activity(self):
        self.runtime.return_value = "connecting"
        await assert_task_failure(self, run(self.ctx), "requires an already working runtime")
        self.assertEqual(self.runtime.await_count, 61)
        self.action.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_wrong_account_does_not_touch_runtime(self):
        self.login.return_value = "wrong_account"
        await assert_task_failure(self, run(self.ctx), "wrong_account")
        self.runtime.assert_not_awaited()
        self.action.assert_not_awaited()

    async def test_wrong_notebook_does_not_touch_runtime(self):
        self.page.title.return_value = "another.ipynb - Colab"
        await assert_task_failure(self, run(self.ctx), "Notebook name mismatch")
        self.runtime.assert_not_awaited()
        self.action.assert_not_awaited()

    async def test_required_vpn_is_checked_before_navigation(self):
        with patch(f"{SHARED}.vpn_required", return_value=True):
            await assert_task_failure(self, run(self.ctx), "browser was not launched through its VPN")
        self.browser.new_page.assert_not_awaited()
        self.action.assert_not_awaited()

    async def test_action_failure_preserves_page_for_runner_evidence(self):
        self.action.side_effect = NeedsAttention("Could not save notebook")
        result = await assert_task_failure(self, run(self.ctx), "Could not save notebook")
        self.assertIs(result["needs_attention"], True)
        self.page.close.assert_not_awaited()

    async def test_cancellation_propagates(self):
        self.action.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await run(self.ctx)

    async def test_unconfigured_profile_is_skipped_without_navigation(self):
        self.ctx.profile.manifest_path.write_text("[profile]\n")
        result = await run(replace(self.ctx, params={}))
        self.assertEqual(result.status, "skipped")
        self.browser.new_page.assert_not_awaited()
        self.action.assert_not_awaited()
