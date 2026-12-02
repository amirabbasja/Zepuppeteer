"""Quota gates notebook execution after a verified runtime connection."""

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab_driver.start_runtime import run


MODULE = "zepuppeteer.tasks.colab_driver.start_runtime"


class ColabStartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-colab-startup-")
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
            title=AsyncMock(return_value="test.ipynb - Colab"),
            close=AsyncMock(), get_by_role=lambda *args, **kwargs: self.controls,
        )
        browser = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=self.page))
        self.ctx = TaskContext(browser, Profile("test", root / "browser", manifest_path=manifest),
                               {"verbose": False}, {}, root, "test", "colab_driver.start_runtime")
        self.site = SimpleNamespace(
            open_notebook=AsyncMock(),
            run_all_and_wait_for_last_cell=AsyncMock(return_value="main-job"),
        )
        self.enterContext(patch(f"{MODULE}.ColabSite", return_value=self.site))
        self.enterContext(patch(f"{MODULE}.asyncio", SimpleNamespace(sleep=AsyncMock())))
        self.enterContext(patch(f"{MODULE}.check_login", AsyncMock(return_value="logged_in")))
        self.runtime = self.enterContext(patch(
            f"{MODULE}.check_runtime_connection",
            AsyncMock(side_effect=["disconnected", "connected"]),
        ))
        self.quota = self.enterContext(patch(
            f"{MODULE}.getRemainingQuota",
            AsyncMock(return_value={"remaining_quota": 10.0, "time_remaining": 6000}),
        ))

    async def test_startup_checks_quota_after_connection_before_running_cells(self):
        async def read_quota(page):
            self.assertEqual(self.runtime.await_count, 2)
            self.runtime.assert_awaited_with(self.page, timeout=600)
            self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
            return {"remaining_quota": 10.0, "time_remaining": 6000}

        self.quota.side_effect = read_quota
        result = await run(self.ctx)

        self.assertIs(result["success"], True)
        self.quota.assert_awaited_once_with(self.page)
        self.site.run_all_and_wait_for_last_cell.assert_awaited_once_with(timeout_seconds=300)
        self.page.close.assert_not_awaited()

    async def test_connected_runtime_checks_quota_without_requesting_startup(self):
        self.runtime.side_effect = ["connected"]
        result = await run(self.ctx)

        self.assertIs(result["success"], True)
        self.controls.click.assert_not_awaited()
        self.quota.assert_awaited_once_with(self.page)

    async def test_connecting_runtime_waits_then_starts_job_without_keep_alive(self):
        self.runtime.side_effect = ["connecting", "connected"]
        manifest = self.ctx.profile.manifest_path
        manifest.write_text(manifest.read_text().replace("auto_connect=true", "auto_connect=false"))
        with patch(f"{MODULE}.keepAlive", AsyncMock()) as keep_alive:
            result = await run(self.ctx)

        self.assertIs(result["success"], True)
        self.runtime.assert_awaited_with(self.page, timeout=600)
        self.controls.click.assert_not_awaited()
        self.quota.assert_awaited_once_with(self.page)
        self.site.run_all_and_wait_for_last_cell.assert_awaited_once_with(timeout_seconds=300)
        keep_alive.assert_not_awaited()

    async def test_stuck_connecting_runtime_does_not_run_cells(self):
        self.runtime.side_effect = ["connecting", "connecting"]
        await assert_task_failure(self, run(self.ctx), "after waiting up to 600 seconds")
        self.controls.click.assert_not_awaited()
        self.quota.assert_not_awaited()
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()

    async def test_exhausted_quota_returns_false_without_running_cells(self):
        for units, seconds in ((10.0, 0), (0.0, 0), (None, 0)):
            with self.subTest(units=units, seconds=seconds):
                self.runtime.side_effect = ["disconnected", "connected"]
                self.quota.return_value = {"remaining_quota": units, "time_remaining": seconds}
                await assert_task_failure(self, run(self.ctx), "no remaining Colab runtime quota")

        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_positive_runtime_can_run_with_zero_or_missing_compute_units(self):
        for units, seconds in ((0.0, 15000), (None, 15000)):
            with self.subTest(units=units, seconds=seconds):
                self.runtime.side_effect = ["disconnected", "connected"]
                self.quota.return_value = {"remaining_quota": units, "time_remaining": seconds}
                result = await run(self.ctx)
                self.assertIs(result["success"], True)

    async def test_compute_units_cannot_substitute_for_unknown_runtime_duration(self):
        self.quota.return_value = {"remaining_quota": 100.0, "time_remaining": None}
        await assert_task_failure(self, run(self.ctx), "runtime duration is unavailable")
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()

    async def test_unreadable_quota_returns_false_without_running_cells(self):
        self.quota.side_effect = NeedsAttention("Could not parse runtime duration")
        await assert_task_failure(self, run(self.ctx), "Could not parse")

        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_failed_startup_returns_false_without_reading_quota_or_running_cells(self):
        for status in ("disconnected", "connecting", "restarting", "unknown"):
            with self.subTest(status=status):
                self.runtime.side_effect = ["disconnected", status]
                await assert_task_failure(self, run(self.ctx), f"runtime is {status}")

        self.quota.assert_not_awaited()
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_unavailable_connection_menu_returns_false(self):
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        self.controls.click.side_effect = PlaywrightTimeoutError("Connection menu unavailable")
        await assert_task_failure(self, run(self.ctx), "could not select Connect to a hosted runtime")

        self.quota.assert_not_awaited()
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_disconnected_runtime_without_auto_connect_returns_false(self):
        manifest = self.ctx.profile.manifest_path
        manifest.write_text(manifest.read_text().replace("auto_connect=true", "auto_connect=false"))
        await assert_task_failure(self, run(self.ctx), "Set auto_connect = true")

        self.controls.click.assert_not_awaited()
        self.quota.assert_not_awaited()
        self.site.run_all_and_wait_for_last_cell.assert_not_awaited()
