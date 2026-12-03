import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.execution_policy import ActionLimiter, ExecutionPolicy, ProfileInUse, execution_policy, restriction
from zepuppeteer.models import Profile, Step, TaskResult, Workflow
from zepuppeteer.profile_runtime import profile_lock, profile_runtime, current_runtime
from zepuppeteer.schedule_config import Recurrence, ScheduledJob
from zepuppeteer.scheduler import ScheduleStore, run_scheduler
from zepuppeteer.state import read_sign_in_pauses
from zepuppeteer.runner import run_workflow
from types import SimpleNamespace


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class ProfileLeaseTests(unittest.TestCase):
    def test_other_process_and_alias_cannot_open_the_same_browser_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "browser"
            data.mkdir()
            alias = root / "alias"
            alias.symlink_to(data, target_is_directory=True)
            profile = Profile("one", data)
            child = '''
import sys
from pathlib import Path
from zepuppeteer.models import Profile
from zepuppeteer.profile_runtime import profile_lock
from zepuppeteer.execution_policy import ProfileInUse
try:
 with profile_lock(Profile('different-name', Path(sys.argv[1]))): pass
except ProfileInUse:
 raise SystemExit(42)
'''
            with profile_lock(profile):
                with profile_lock(profile):
                    pass
                result = subprocess.run([sys.executable, "-c", child, str(alias)], capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 42, result.stderr)
            result = subprocess.run([sys.executable, "-c", child, str(alias)], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_private_download_temp_and_log_locations_restore_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            one = Profile("one", Path(temporary) / "one/camoufox")
            two = Profile("two", Path(temporary) / "two/camoufox")
            previous = {key: os.environ.get(key) for key in ("TMPDIR", "TMP", "TEMP")}
            with profile_runtime(one, "job-one") as first:
                self.assertIs(current_runtime(), first)
                self.assertEqual(Path(tempfile.gettempdir()), first.temporary)
                self.assertEqual(first.downloads.stat().st_mode & 0o777, 0o700)
                self.assertEqual(first.logs.stat().st_mode & 0o777, 0o700)
                with tempfile.NamedTemporaryFile() as file:
                    self.assertEqual(Path(file.name).parent, first.temporary)
                location = first.temporary
            self.assertFalse(location.exists())
            self.assertEqual({key: os.environ.get(key) for key in previous}, previous)
            with profile_runtime(two, "job-two") as second:
                self.assertNotEqual(first.downloads, second.downloads)
                self.assertNotEqual(first.browser_log, second.browser_log)
                self.assertNotEqual(first.temporary, second.temporary)


class PolicyTests(unittest.TestCase):
    def test_policy_validation_and_backoff_cap(self):
        self.assertEqual(ExecutionPolicy().retry_delay(100), 300)
        for data in ({"max_attempts": True}, {"max_attempts": 0}, {"max_attempts": 101},
                     {"min_action_interval_seconds": float("nan")}, {"retry_delay_seconds": -1},
                     {"vpn_check_interval_seconds": 0}, {"require_vpn": "true"}, {"unknown": 1}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                execution_policy(Profile("one", Path("/tmp/unused"), settings={"execution": data}))

    def test_explicit_restrictions_are_classified(self):
        for message, kind in (("Complete the CAPTCHA", "captcha"), ("Verify your identity", "verification"),
                              ("Access denied", "access"), ("HTTP 429: too many requests", "rate_limit")):
            self.assertEqual(restriction(message).kind, kind)
        self.assertIsNone(restriction("Saved successfully; verification completed."))


class DurableExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "state.sqlite"
        settings = {"execution": {"min_profile_interval_seconds": 0, "min_platform_interval_seconds": 0,
                                   "retry_delay_seconds": 5, "max_retry_delay_seconds": 20}}
        self.profile = Profile("one", self.root / "one/camoufox", settings=settings)
        self.job = ScheduledJob("schedule.json", self.profile, "main", "work",
                                Recurrence("daily", ZoneInfo("UTC"), time(12), stop_time=time(13)),
                                Workflow("work", (Step("work", "portal.work"),)))
        self.enterContext(patch("zepuppeteer.scheduler.notify_scheduler_event", AsyncMock(return_value=True)))
        self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))

    async def test_retry_attempt_limit_and_backoff_survive_restarts(self):
        execute = AsyncMock(return_value=TaskResult(success=False, error="temporary network failure"))
        for seconds, expected_attempts in ((0, 1), (4, 1), (5, 2), (14, 2), (15, 3), (100, 3)):
            with self.subTest(seconds=seconds), ScheduleStore(self.database) as state:
                await run_scheduler([self.job], execute, state, once=True, clock=lambda: NOW + timedelta(seconds=seconds))
                self.assertEqual(state.entry(self.job)["attempts"], expected_attempts)
        self.assertEqual(execute.await_count, 3)

    async def test_captcha_pauses_all_work_after_restart_until_explicit_resume(self):
        execute = AsyncMock(return_value=TaskResult(success=False, error="Complete the CAPTCHA"))
        with ScheduleStore(self.database) as state:
            await run_scheduler([self.job], execute, state, once=True, clock=lambda: NOW)
            self.assertIn("CAPTCHA", state.sign_in_reason("one"))
        self.assertIn("one", read_sign_in_pauses(self.database))
        with ScheduleStore(self.database) as state:
            another = replace(self.job, id="other")
            await run_scheduler([another], execute, state, once=True, clock=lambda: NOW + timedelta(minutes=1))
            execute.assert_awaited_once()
            self.assertEqual(state.entry(another)["status"], "skipped")
            self.assertTrue(state.skip_legacy_task_if_paused("legacy-run", "one", "legacy-task"))
            self.assertTrue(state.resume_profile("one"))
            self.assertIsNone(state.sign_in_reason("one"))

    async def test_busy_browser_is_deferred_without_pausing_or_consuming_attempt(self):
        execute = AsyncMock(side_effect=ProfileInUse("Browser data is already in use"))
        with ScheduleStore(self.database) as state:
            await run_scheduler([self.job], execute, state, once=True, clock=lambda: NOW)
            row = state.entry(self.job)
            self.assertEqual(row["status"], "interrupted")
            self.assertEqual(row["attempts"], 0)
            self.assertIsNone(state.sign_in_reason("one"))

    async def test_two_profiles_cannot_change_process_environment_concurrently(self):
        original = os.environ.get("TMPDIR")
        opened, release = asyncio.Event(), asyncio.Event()
        one = self.profile
        two = replace(one, name="two", user_data_dir=self.root / "two/camoufox")
        async def first():
            with profile_runtime(one) as runtime:
                opened.set()
                await release.wait()
                self.assertEqual(os.environ["TMPDIR"], str(runtime.temporary))
        running = asyncio.create_task(first())
        try:
            await opened.wait()
            with self.assertRaises(ProfileInUse):
                with profile_runtime(two):
                    self.fail("Concurrent profiles must have separate processes")
        finally:
            release.set()
            await running
        self.assertEqual(os.environ.get("TMPDIR"), original)

    async def test_slow_input_does_not_remove_the_next_action_interval(self):
        limiter = ActionLimiter(0.02)
        await limiter.wait()
        await asyncio.sleep(0.03)
        limiter.completed()
        completed = asyncio.get_running_loop().time()
        await limiter.wait()
        self.assertGreaterEqual(asyncio.get_running_loop().time() - completed, 0.018)

    async def test_platform_rate_limit_reserves_before_starting_another_profile(self):
        profile = replace(self.profile, settings={"execution": {"min_profile_interval_seconds": 0,
                                                                 "min_platform_interval_seconds": 1}})
        one = replace(self.job, profile=profile)
        two = replace(self.job, profile=replace(profile, name="two", user_data_dir=self.root / "two/camoufox"))
        current, seen = NOW, []
        with ScheduleStore(self.database) as state:
            async def execute(job):
                seen.append((job.profile.name, current))
                return TaskResult()

            async def wait(seconds):
                nonlocal current
                current += timedelta(seconds=seconds)

            with patch("zepuppeteer.scheduler.asyncio.sleep", side_effect=wait):
                await run_scheduler([one, two], execute, state, once=True, clock=lambda: current)
            self.assertEqual(len(seen), 2)
            self.assertGreaterEqual((seen[1][1] - seen[0][1]).total_seconds(), 1)
            self.assertGreater(state.rate_wait(two, current), 0)

    async def test_step_retry_limit_and_final_cleanup(self):
        profile = replace(self.profile, settings={"execution": {"max_attempts": 3, "retry_delay_seconds": 0,
                                                                 "max_retry_delay_seconds": 0}})
        work = AsyncMock(side_effect=RuntimeError("Temporary server failure"))
        cleanup = AsyncMock(return_value=TaskResult())
        browser = SimpleNamespace(close=AsyncMock(), pages=[])
        workflow = Workflow("bounded", (Step("work", "work", retries=50, retry_safe=True, retry_delay_seconds=0),
                                         Step("cleanup", "cleanup", always_run=True)))
        with ScheduleStore(self.database) as state, patch("zepuppeteer.runner.launch_context", AsyncMock(return_value=browser)):
            result = await run_workflow(None, [profile], "/browser", workflow, {"work": work, "cleanup": cleanup},
                                        state, self.root / "artifacts", trace=False)
            self.assertEqual(result.status, "failed")
            self.assertEqual(work.await_count, 3)
            cleanup.assert_awaited_once()
            attempts = state.connection.execute("SELECT attempts FROM step_runs WHERE step_id='work'").fetchone()[0]
            self.assertEqual(attempts, 3)
