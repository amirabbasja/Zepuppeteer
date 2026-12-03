import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from zepuppeteer.models import Profile, SignInRequired, Step, TaskResult, Workflow, task_result
from zepuppeteer.schedule_config import Recurrence, TelegramUpdates, load_schedule
from zepuppeteer.scheduler import ScheduleStore, run_scheduler
from zepuppeteer.runner import run_workflow


UTC = timezone.utc
START = datetime(2026, 11, 26, 10, 40, tzinfo=UTC)


class WorkflowWindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("zepuppeteer.camoufox_browser._options", side_effect=lambda **options: options))
        self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "schedule.json"
        self.database = self.root / "state.sqlite"
        workflow = self.root / "work.toml"
        workflow.write_text('[[steps]]\nid="work"\ntask="demo.fill_form"\n')
        self.definition = {"workflow": str(workflow), "type": "daily", "start_time": "10:40", "stop_time": "11:40"}
        self.profile = Profile("one", self.root / "profile", settings={"execution": {"min_profile_interval_seconds": 0, "min_platform_interval_seconds": 0, "require_vpn": False}})
        self.notify = self.enterContext(patch("zepuppeteer.scheduler.notify_scheduler_event", AsyncMock(return_value=True)))

    def job(self):
        self.path.write_text(json.dumps({"timezone": "UTC", "schemes": {"main": {"tasks": {"work": self.definition}}},
                                         "profiles": {"one": {"scheme": "main"}}}))
        return load_schedule(self.path, [self.profile])[0]

    async def test_sign_in_skips_each_due_occurrence_once_across_restarts_and_resume(self):
        send = self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        job = replace(self.job(), telegram_updates=TelegramUpdates(task_errors=False))
        other = replace(job, id="other", workflow=Workflow("daily", (Step("next", "other"), Step("clean", "other", always_run=True))))
        execute = AsyncMock(return_value={"success": False, "error": "Sign in manually.", "sign_in_required": True})
        async def scan(when):
            with ScheduleStore(self.database) as state:
                failures = await run_scheduler([job, other], execute, state, once=True, clock=lambda: when,
                                               artifact_root=self.root / "artifacts")
                return failures, [state.entry(j)["status"] for j in (job, other)]
        self.assertEqual(await scan(START), (1, ["failed", "skipped"]))
        execute.assert_awaited_once()
        self.assertEqual(send.await_count, 3)  # detection, next, clean
        self.assertEqual(await scan(START + timedelta(minutes=1)), (0, ["failed", "skipped"]))
        self.assertEqual(send.await_count, 3)
        self.assertEqual(await scan(START + timedelta(days=1)), (0, ["skipped", "skipped"]))
        self.assertEqual(send.await_count, 6)
        execute.assert_awaited_once()
        with ScheduleStore(self.database) as state:
            state.resume_profile(self.profile.name)
        execute.return_value = TaskResult()
        self.assertEqual(await scan(START + timedelta(days=2)), (0, ["success", "success"]))
        self.assertEqual(execute.await_count, 3)
        self.assertEqual(send.await_count, 6)

    async def test_crash_after_workflow_sign_out_preserves_the_failure_and_every_skip(self):
        send = self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        workflow = Workflow("session", (Step("start", "start"), Step("stop", "stop", always_run=True)))
        job = replace(self.job(), workflow=workflow, telegram_updates=TelegramUpdates(task_errors=False))
        self.enterContext(patch("zepuppeteer.runner.utcnow", return_value=START))
        launch = self.enterContext(patch("zepuppeteer.runner.launch_context",
            AsyncMock(return_value=SimpleNamespace(close=AsyncMock(), pages=[]))))
        @task_result
        async def start(ctx):
            raise SignInRequired("Colab login check returned logged_out.")
        stop = AsyncMock()
        with ScheduleStore(self.database) as state:
            async def execute(job):
                return await run_workflow(None, [job.profile], "/browser", workflow, {"start": start, "stop": stop},
                    state, self.root / "artifacts", run_id=state.entry(job)["run_id"], resume=True,
                    scheduled_stop_at=START + timedelta(hours=1), attention_notifications=False, trace=False)
            with patch.object(state, "finish_sign_in_occurrence", side_effect=RuntimeError("interrupted")), \
                    self.assertRaisesRegex(RuntimeError, "interrupted"):
                await run_scheduler([job], execute, state, once=True, clock=lambda: START)
            run_id = state.entry(job)["run_id"]
            self.assertTrue(state.resume_profile("one"))  # The user signed in before scheduler recovery.
        with ScheduleStore(self.database) as state:
            replay = AsyncMock()
            self.assertEqual(await run_scheduler([job], replay, state, once=True, clock=lambda: START), 1)
            replay.assert_not_awaited()
            self.assertEqual([r["status"] for r in state.task_results(run_id)["one"].values()], ["failed", "skipped"])
        launch.assert_awaited_once()
        stop.assert_not_awaited()
        self.assertEqual(send.await_count, 2)

    async def test_workflow_window_fields_are_required_and_validated(self):
        valid = dict(self.definition)
        for key in ("start_time", "stop_time"):
            self.definition = dict(valid)
            self.definition.pop(key)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "requires"):
                self.job()
        for update in ({"start_time": "25:00"}, {"stop_time": "1:00"}, {"stop_time": True}):
            self.definition = {**valid, **update}
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.job()
        self.definition = {**valid, "type": "weekly", "start_day": "monday"}
        with self.assertRaisesRegex(ValueError, "stop_day"):
            self.job()
        self.definition["stop_day"] = "friday"
        self.assertEqual(self.job().recurrence.as_dict(), {
            "type": "weekly", "timezone": "UTC", "start_time": "10:40", "stop_time": "11:40",
            "start_day": "monday", "stop_day": "friday"})

    async def test_overdue_recovery_resumes_work_and_notifies_even_if_flags_are_off(self):
        job = replace(self.job(), telegram_updates=TelegramUpdates(task_errors=False))
        execute = AsyncMock(return_value=TaskResult())
        with ScheduleStore(self.database) as state:
            state.sync(job, START)
            state.start(job, START + timedelta(minutes=5))
            run_id = state.entry(job)["run_id"]
        # A new database connection stands in for a new process after reboot.
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(days=1, hours=2))
            row = state.entry(job)
            self.assertEqual(row["status"], "completed_late")
            self.assertEqual(row["run_id"], run_id)
            self.assertEqual(datetime.fromisoformat(row["stop_at"]), START + timedelta(hours=1))
        execute.assert_awaited_once()
        self.notify.assert_awaited_once()
        self.assertEqual(self.notify.await_args.args[2], "workflow_unfinished")
        self.assertIn("could not finalize properly", self.notify.await_args.kwargs["error"])

    async def test_failed_telegram_delivery_remains_queued_across_restart(self):
        job = self.job()
        execute = AsyncMock(return_value=TaskResult())
        self.notify.return_value = False
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(hours=2))
            self.assertEqual(state.connection.execute("SELECT count(*) FROM scheduler_notices").fetchone()[0], 1)
        self.notify.reset_mock()
        self.notify.return_value = True
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(hours=3))
            self.assertEqual(state.connection.execute("SELECT count(*) FROM scheduler_notices").fetchone()[0], 0)
        self.notify.assert_awaited_once()
        execute.assert_awaited_once()

    async def test_overdue_recovery_finishes_shutdown_without_repeating_completed_work(self):
        job = replace(self.job(), workflow=Workflow("session", (
            Step("work", "work"), Step("stop", "colab_driver.stop_runtime", always_run=True))))
        with ScheduleStore(self.database) as state:
            state.sync(job, START)
            state.start(job, START)
            run_id = state.entry(job)["run_id"]
            state.begin_run(run_id, job.workflow, [job.profile], self.root / "artifacts")
            state.start_profile(run_id, "one")
            state.start_step(run_id, "one", "work", self.root / "work")
            state.finish_step(run_id, "one", "work", "success")
            state.start_step(run_id, "one", "stop", self.root / "stop")
        work = AsyncMock(return_value=TaskResult())
        stop = AsyncMock(return_value=TaskResult())
        browser = SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock(), pages=[])
        playwright = SimpleNamespace(firefox=SimpleNamespace(launch_persistent_context=AsyncMock(return_value=browser)))
        recovered_at = START + timedelta(hours=2)
        with ScheduleStore(self.database) as state:
            async def execute(item):
                row = state.entry(item)
                return await run_workflow(playwright, [job.profile], "/brave", job.workflow,
                    {"work": work, "colab_driver.stop_runtime": stop}, state, self.root / "artifacts",
                    run_id=row["run_id"], resume=True, trace=False,
                    scheduled_at=datetime.fromisoformat(row["occurrence_at"]),
                    scheduled_stop_at=datetime.fromisoformat(row["stop_at"]))
            with patch("zepuppeteer.runner.utcnow", return_value=recovered_at):
                await run_scheduler([job], execute, state, once=True, clock=lambda: recovered_at)
            statuses = [row[0] for row in state.connection.execute(
                "SELECT status FROM step_runs WHERE run_id=?", (run_id,))]
            self.assertEqual(statuses, ["success", "success"])
            self.assertEqual(state.entry(job)["status"], "completed_late")
        work.assert_not_awaited()
        stop.assert_awaited_once()
        self.assertEqual(self.notify.await_args.args[2], "workflow_unfinished")

    async def test_recovery_within_window_reuses_original_start_and_stop(self):
        job = self.job()
        with ScheduleStore(self.database) as state:
            state.sync(job, START)
            state.start(job, START + timedelta(minutes=5))
            original = dict(state.entry(job))
        execute = AsyncMock(return_value=TaskResult())
        execute.return_value["run_id"] = original["run_id"]
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(minutes=40))
            row = state.entry(job)
            self.assertEqual(row["run_id"], original["run_id"])
            self.assertEqual(row["occurrence_at"], original["occurrence_at"])
            self.assertEqual(row["stop_at"], original["stop_at"])
        execute.assert_awaited_once()
        self.notify.assert_not_awaited()

    async def test_recovery_continues_other_workflows_when_one_has_expired(self):
        expired = self.job()
        active = replace(expired, id="afternoon", recurrence=Recurrence(
            "daily", ZoneInfo("UTC"), time(11), stop_time=time(13)))
        with ScheduleStore(self.database) as state:
            for job in (expired, active):
                state.sync(job, START)
            state.start(expired, START)
            state.start(active, START + timedelta(minutes=35))
            original = dict(state.entry(active))
        executed = []
        with ScheduleStore(self.database) as state:
            async def execute(job):
                executed.append(job.id)
                row = state.entry(job)
                if job.id == active.id:
                    self.assertEqual(row["run_id"], original["run_id"])
                    self.assertEqual(row["occurrence_at"], original["occurrence_at"])
                    self.assertEqual(row["stop_at"], original["stop_at"])
                result = TaskResult()
                result["run_id"] = row["run_id"]
                return result
            await run_scheduler([expired, active], execute, state, once=True,
                                clock=lambda: START + timedelta(minutes=80))
            self.assertEqual(state.entry(active)["status"], "success")
            self.assertEqual(state.entry(expired)["status"], "completed_late")
        self.assertIn(active.id, executed)
        self.notify.assert_awaited_once()
        self.assertEqual(self.notify.await_args.args[1], expired.id)
        self.assertEqual(self.notify.await_args.args[2], "workflow_unfinished")

    async def test_failure_stays_retryable_until_the_original_cutoff(self):
        job = self.job()
        with ScheduleStore(self.database) as state:
            execute = AsyncMock(return_value=TaskResult(success=False, error="network unavailable"))
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(minutes=10))
            first = dict(state.entry(job))
            self.assertEqual(first["status"], "interrupted")
        with ScheduleStore(self.database) as state:
            self.notify.reset_mock()
            execute = AsyncMock(return_value=TaskResult())
            await run_scheduler([job], execute, state, once=True, clock=lambda: START + timedelta(hours=2))
            row = state.entry(job)
            self.assertEqual(row["status"], "completed_late")
            self.assertEqual(row["run_id"], first["run_id"])
            self.assertEqual(row["stop_at"], first["stop_at"])
        execute.assert_awaited_once()
        self.assertEqual(self.notify.await_args.args[2], "workflow_unfinished")

    async def test_late_recovery_notice_is_not_resent_after_another_crash(self):
        job = self.job()
        recovered_at = START + timedelta(hours=2)
        with ScheduleStore(self.database) as state:
            with self.assertRaises(asyncio.CancelledError):
                await run_scheduler([job], AsyncMock(side_effect=asyncio.CancelledError), state,
                                    once=True, clock=lambda: recovered_at)
        self.notify.assert_awaited_once()
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], AsyncMock(return_value=TaskResult()), state, once=True,
                                clock=lambda: recovered_at + timedelta(minutes=1))
            self.assertEqual(state.entry(job)["status"], "completed_late")
        self.notify.assert_awaited_once()

    async def test_retry_keeps_completed_steps_and_resets_only_failed_work(self):
        job = replace(self.job(), workflow=Workflow("retry", (
            Step("start", "start"), Step("work", "work"), Step("stop", "stop", always_run=True))))
        with ScheduleStore(self.database) as state:
            state.sync(job, START)
            state.start(job, START)
            run_id = state.entry(job)["run_id"]
            state.begin_run(run_id, job.workflow, [job.profile], self.root / "artifacts")
            state.start_profile(run_id, "one")
            state.start_step(run_id, "one", "start", self.root / "start")
            state.finish_step(run_id, "one", "start", "success", outputs={"saved": True})
            state.start_step(run_id, "one", "work", self.root / "work")
            state.finish_step(run_id, "one", "work", "failed", error="network unavailable")
            state.finish_profile(run_id, "one", "failed", "network unavailable")
            state.retry(job, START + timedelta(minutes=10), "network unavailable")
            rows = state.connection.execute("SELECT * FROM step_runs WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
            self.assertEqual([row["status"] for row in rows], ["success", "pending", "pending"])
            self.assertEqual(rows[1]["attempts"], 1)
            self.assertEqual(json.loads(rows[0]["outputs_json"]), {"saved": True})

    async def test_completed_checkpoint_is_not_reported_unfinished_after_late_reboot(self):
        job = self.job()
        with ScheduleStore(self.database) as state:
            state.sync(job, START)
            state.start(job, START)
            run_id = state.entry(job)["run_id"]
            state.begin_run(run_id, job.workflow, [job.profile], self.root / "artifacts")
            state.finish_step(run_id, "one", "work", "success")
            state.finish_profile(run_id, "one", "success")
            state.finish_run(run_id, "success")
        result = TaskResult()
        result["run_id"] = run_id
        with ScheduleStore(self.database) as state:
            await run_scheduler([job], AsyncMock(return_value=result), state, once=True,
                                clock=lambda: START + timedelta(days=1, hours=2))
            self.assertEqual(state.entry(job)["status"], "success")
        self.notify.assert_not_awaited()

    async def test_weekly_and_overnight_windows_include_the_original_start_date(self):
        zone = ZoneInfo("UTC")
        weekly = Recurrence("weekly", zone, time(9), (0,), stop_time=time(17), stop_day=4)
        wednesday = datetime(2026, 11, 25, 12, tzinfo=UTC)
        monday = datetime(2026, 11, 23, 9, tzinfo=UTC)
        self.assertEqual(weekly.next_run(wednesday, initial=True), monday)
        self.assertEqual(weekly.stop_for(monday), datetime(2026, 11, 27, 17, tzinfo=UTC))
        overnight = Recurrence("daily", zone, time(23), stop_time=time(1))
        after_midnight = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)
        occurrence = datetime(2026, 11, 26, 23, tzinfo=UTC)
        self.assertEqual(overnight.next_run(after_midnight, initial=True), occurrence)
        self.assertEqual(overnight.stop_for(occurrence), occurrence + timedelta(hours=2))
