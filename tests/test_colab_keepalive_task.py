"""Keep-alive tasks must use an existing runtime without starting notebook code."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab_driver.runtime_keep_alive import run
from zepuppeteer.workflows import load_workflow, resolve_tasks


MODULE = "zepuppeteer.tasks.colab_driver.runtime_keep_alive"
SHARED = "zepuppeteer.tasks.colab_driver.start_runtime"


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
        self.browser = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=self.page))
        self.ctx = TaskContext(
            self.browser, Profile("acc-5", root / "browser", manifest_path=manifest),
            {"verbose": False}, {}, root, "test", "colab_driver.runtime_keep_alive",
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
        workflow = load_workflow("config/workflows/colab_driver_runtime_keep_alive.toml")
        self.assertIs(resolve_tasks(workflow)["colab_driver.runtime_keep_alive"], run)

    def test_session_workflow_resolves_start_keep_alive_then_stop(self):
        workflow = load_workflow("config/workflows/colab_driver_session.toml")
        self.assertEqual([step.task for step in workflow.steps], [
            "colab_driver.start_runtime", "colab_driver.runtime_keep_alive", "colab_driver.stop_runtime",
        ])
        self.assertEqual(workflow.steps[1].input_from, "start")
        self.assertEqual(workflow.steps[2].input_from, "keep_alive")
        self.assertEqual(workflow.steps[1].params, {
            "every_minutes": [15, 15], "task_number": "random",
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
        self.page.close.assert_not_awaited()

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

    async def test_explicit_random_selects_a_random_action(self):
        result = await run(replace(self.ctx, params={"verbose": False, "task_number": "random"}))
        self.assertIs(result["success"], True, result["error"])
        self.action.assert_awaited_once_with(self.page, random=True)

    async def test_resumed_browser_reconnects_without_starting_notebook_code(self):
        reconnect = SimpleNamespace(click=AsyncMock())
        self.page.locator = lambda selector: SimpleNamespace(
            get_by_role=lambda *args, **kwargs: SimpleNamespace(first=reconnect))
        self.runtime.side_effect = ["disconnected", "connected"]
        result = await run(replace(self.ctx, resuming=True))
        self.assertIs(result["success"], True, result["error"])
        reconnect.click.assert_awaited_once()
        self.action.assert_awaited_once_with(self.page, random=True)

    async def test_stop_clock_uses_only_the_remaining_time_after_restart(self):
        self.timed_clock()
        resumed_at = datetime(2026, 11, 29, 11, 20, tzinfo=timezone.utc)
        cutoff = resumed_at + timedelta(minutes=20)
        ctx = replace(self.ctx, stop_at=cutoff, resuming=True,
                      params={"stop_at_time": "11:40", "every_minutes": [8, 15], "task_number": "random"})
        with patch(f"{MODULE}.utcnow", side_effect=lambda: resumed_at + timedelta(seconds=self.elapsed)), \
                patch(f"{MODULE}.random.uniform", side_effect=[480, 900]):
            result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.elapsed, 1200)
        self.assertEqual(result.outputs["actions_performed"], 2)
        self.assertTrue(result.outputs["stop_at_time_reached"])
        self.page.close.assert_not_awaited()

    async def test_expired_stop_clock_succeeds_without_another_keep_alive_action(self):
        cutoff = datetime(2026, 11, 28, 11, 40, tzinfo=timezone.utc)
        with patch(f"{MODULE}.utcnow", return_value=cutoff + timedelta(days=1)):
            result = await run(replace(self.ctx, stop_at=cutoff, params={"stop_at_time": "11:40"}))
        self.assertIs(result["success"], True, result["error"])
        self.assertTrue(result.outputs["stop_at_time_reached"])
        self.action.assert_not_awaited()
        self.browser.new_page.assert_not_awaited()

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
                                        "duration_minutes": 120, "every_minutes": [15, 15]})
        result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(action_times, list(range(0, 7200, 900)))
        self.assertEqual(self.elapsed, 7200)
        self.assertEqual(result.outputs["actions_performed"], 8)
        self.assertEqual(result.outputs["duration_minutes"], 120)
        self.assertEqual(self.runtime.await_count, 8)
        self.browser.new_page.assert_awaited_once()
        self.page.close.assert_not_awaited()

    async def test_short_window_waits_until_deadline_without_an_extra_action(self):
        self.timed_clock()
        result = await run(replace(self.ctx, params={"verbose": False, "duration_minutes": 2}))
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(self.elapsed, 120)
        self.assertEqual(result.outputs["actions_performed"], 1)
        self.action.assert_awaited_once_with(self.page, random=True)

    async def test_range_resamples_each_interval_and_keeps_the_deadline(self):
        self.timed_clock()
        action_times = []

        async def action(page, *, random):
            self.assertTrue(random)
            action_times.append(self.elapsed)
            self.elapsed += 30  # Action time must not shift the next interval.
            return len(action_times)

        self.action.side_effect = action
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 30,
                                        "every_minutes": [8, 15], "task_number": "random"})
        with patch(f"{MODULE}.random.uniform", side_effect=[480, 900, 600]) as uniform:
            result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(action_times, [0, 480, 1380])
        self.assertEqual(uniform.call_args_list, [call(480, 900)] * 3)
        self.assertEqual(result.outputs["actions_performed"], 3)
        self.assertEqual(self.elapsed, 1800)
        self.page.close.assert_not_awaited()

    async def test_zero_interval_at_lower_bound_waits_for_each_action_to_finish(self):
        self.timed_clock()
        action_times = []

        async def action(page, *, random):
            self.assertTrue(random)
            action_times.append(self.elapsed)
            self.elapsed += 20
            return 1

        self.action.side_effect = action
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 1,
                                        "every_minutes": [0, 0]})
        result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(action_times, [0, 20, 40])
        self.assertEqual(self.elapsed, 60)

    async def test_equal_bounds_preserve_fixed_intervals_without_sampling(self):
        self.timed_clock()
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 30,
                                        "every_minutes": [10, 10]})
        with patch(f"{MODULE}.random.uniform") as uniform:
            result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        self.assertEqual(result.outputs["actions_performed"], 3)
        uniform.assert_not_called()
        self.assertEqual(self.action.await_args_list, [call(self.page, random=True)] * 3)
        self.assertEqual(self.elapsed, 1800)

    async def test_large_interval_is_allowed_without_extending_the_window(self):
        self.timed_clock()
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 1,
                                        "every_minutes": [10000, 20000]})
        with patch(f"{MODULE}.random.uniform", return_value=1200000) as uniform:
            result = await run(ctx)
        self.assertIs(result["success"], True, result["error"])
        uniform.assert_called_once_with(600000, 1200000)
        self.action.assert_awaited_once_with(self.page, random=True)
        self.assertEqual(self.elapsed, 60)
        self.page.close.assert_not_awaited()

    async def test_invalid_interval_range_fails_before_navigation(self):
        cases = [
            (None, "two-number range"), (True, "two-number range"), (2, "two-number range"),
            ([], "two-number range"), ([0], "two-number range"), ([0, 1, 2], "two-number range"),
            ([False, 1], "two-number range"), (["0", 1], "two-number range"),
            ([2, 1], "minimum must not exceed"), ([-1, 0], "nonnegative"),
            ([0, float("inf")], "finite"), ([float("nan"), 0], "finite"),
            ([0, 10 ** 400], "finite"),
        ]
        for interval, message in cases:
            with self.subTest(interval=interval):
                ctx = replace(self.ctx, params={"duration_minutes": 60, "every_minutes": interval})
                await assert_task_failure(self, run(ctx), message)
        self.browser.new_page.assert_not_awaited()

    async def test_timed_window_detects_connection_loss_before_next_action(self):
        self.timed_clock()
        self.runtime.side_effect = ["connected", "disconnected"]
        ctx = replace(self.ctx, params={"verbose": False, "duration_minutes": 120, "every_minutes": [15, 15]})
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
        for value in (None, True, False, 0, -1, "15", float("nan"), float("inf")):
            with self.subTest(value=value):
                params = {"duration_minutes": value, "every_minutes": [15, 15]}
                await assert_task_failure(self, run(replace(self.ctx, params=params)), "finite positive")
        await assert_task_failure(self, run(replace(self.ctx, params={"every_minutes": [15, 15]})),
                                  "every_minutes requires duration_minutes")
        await assert_task_failure(self, run(replace(self.ctx, params={"duration_minutes": 60,
                                                                   "tolerance_minutes": [0, 1]})),
                                  "tolerance_minutes is no longer supported")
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
