import asyncio
from contextlib import asynccontextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.auto_schedule_config import load_auto_schedule
from zepuppeteer.auto_scheduler import AutoScheduleStore, _deliver_day_summary, auto_schedule_plan, plan_day, planned_jobs, run_auto_scheduler
from zepuppeteer.cli import main, parser
from zepuppeteer.models import Profile, Step, TaskResult, Workflow
from zepuppeteer.schedule_worker import _auto_session_tasks, job_payload, run_payload
from types import SimpleNamespace
from zepuppeteer.telegram.bot import command_reply


NOW = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)


class AutoFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "auto.json"
        self.database = self.root / "data/state.sqlite"
        policy = {"require_vpn": False, "min_profile_interval_seconds": 0, "min_platform_interval_seconds": 0}
        self.profiles = [Profile(name, self.root / name / "camoufox", settings={"execution": policy})
                         for name in ("one", "two")]
        self.data = {"timezone": "UTC", "schemes": {"standard": {"tasks": {"notebook": {
            "workflow": "colab_human_session", "daily_minutes": [60, 60],
            "start_time": "09:00", "stop_time": "10:00"}}}},
            "profiles": {"one": {"scheme": "standard"}, "two": {"scheme": "standard"}}}
        self.enterContext(patch("zepuppeteer.session_scheduler.notify_scheduler_event", AsyncMock(return_value=True)))
        self.enterContext(patch("zepuppeteer.session_scheduler.deliver_sign_in_notices", AsyncMock()))
        self.enterContext(patch("zepuppeteer.auto_scheduler.deliver_sign_in_notices", AsyncMock()))
        self.daily_message = self.enterContext(patch("zepuppeteer.auto_scheduler.notify_daily_schedule", AsyncMock(return_value=True)))
        self.enterContext(redirect_stdout(io.StringIO()))

    def load(self):
        self.path.write_text(json.dumps(self.data))
        return load_auto_schedule(self.path, self.profiles)


class AutoConfigTests(AutoFixture, unittest.TestCase):
    def test_profiles_override_budgets_windows_and_workflow_parameters(self):
        self.data["profiles"]["two"]["overrides"] = {"notebook": {
            "daily_minutes": [15, 30], "start_time": "12:00", "stop_time": "16:00",
            "parts": 3, "params": {"task_number": 2}}}
        first, second = self.load()
        self.assertEqual(first.recurrence.daily_minutes, (60, 60))
        self.assertEqual(second.recurrence.daily_minutes, (15, 30))
        self.assertEqual(second.recurrence.start_time.hour, 12)
        self.assertEqual(first.recurrence.parts, 1)
        self.assertEqual(second.recurrence.parts, 3)
        self.assertEqual(second.recurrence.as_dict()["parts"], 3)
        self.assertEqual(second.workflow.steps[1].params["task_number"], 2)

    def test_parts_reject_invalid_counts_and_zero_minute_sessions(self):
        task = self.data["schemes"]["standard"]["tasks"]["notebook"]
        for parts in (0, -1, True, False, 1.5, "3", None, [], 61):
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, "parts"):
                task["parts"] = parts
                self.load()

    def test_invalid_budgets_windows_and_non_session_workflows(self):
        baseline = deepcopy(self.data)
        invalid = [{"daily_minutes": value} for value in (1, [], [1], [0, 5], [10, 5], [True, 5], [1.5, 5], [1, 1441], [1, 61])]
        invalid += [{"stop_time": "08:00"}, {"stop_time": "09:00"}, {"start_time": "9:00"},
                    {"workflow": "colab_human"}, {"unknown": 1}, {"type": "daily"}]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.data = deepcopy(baseline)
                self.data["schemes"]["standard"]["tasks"]["notebook"].update(fields)
                self.load()

    def test_one_timezone_and_known_profiles_are_required(self):
        self.data["schemes"]["standard"]["timezone"] = "Europe/London"
        with self.assertRaisesRegex(ValueError, "top-level timezone"):
            self.load()
        del self.data["schemes"]["standard"]["timezone"]
        self.data["profiles"]["missing"] = {"scheme": "standard"}
        with self.assertRaisesRegex(ValueError, "Unknown scheduled profiles"):
            self.load()

    def test_duplicate_json_and_disabled_assignments(self):
        self.path.write_text('{"timezone":"UTC","timezone":"UTC"}')
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            load_auto_schedule(self.path, self.profiles)
        self.data["profiles"]["two"]["enabled"] = False
        self.assertEqual([job.profile.name for job in self.load()], ["one"])

    def test_example_and_both_command_names(self):
        jobs = load_auto_schedule("examples/auto_schedule.json", [replace(p, name=f"account-{i}")
                                  for i, p in enumerate(self.profiles, 1)])
        self.assertEqual([job.recurrence.daily_minutes for job in jobs], [(120, 180), (90, 120)])
        self.assertEqual([job.recurrence.parts for job in jobs], [3, 2])
        self.assertEqual(parser().parse_args(["auto_scheduler"]).schedule, "./schedules/auto_schedule.json")
        self.assertEqual(parser().parse_args(["session_scheduler"]).schedule, "./schedules/schedule.json")
        self.assertEqual(parser().parse_args(["schedule"]).command, "schedule")

    def test_auto_cli_preview_has_no_files_or_browser_side_effects(self):
        self.load()
        output = io.StringIO()
        with patch("zepuppeteer.cli.discover_profiles", return_value=self.profiles), \
                patch("zepuppeteer.cli._browser_session", AsyncMock()) as browser, redirect_stdout(output):
            main(["auto_scheduler", "--schedule", str(self.path), "--state-db", str(self.database), "--dry-run"])
        self.assertFalse(json.loads(output.getvalue())["persisted"])
        self.assertFalse(self.database.parent.exists())
        browser.assert_not_awaited()
        self.daily_message.assert_not_awaited()


class AutoPlanTests(AutoFixture, unittest.TestCase):
    def test_parts_share_one_sampled_budget_and_span_the_whole_window(self):
        task = self.data["schemes"]["standard"]["tasks"]["notebook"]
        task.update(daily_minutes=[60, 91], stop_time="15:00", parts=3)
        requirements = self.load()
        budgets = set()
        for seed in range(10):
            plan = plan_day(requirements, NOW.date(), max_concurrent=1, rng=random.Random(seed))
            self.assertEqual(len(plan["entries"]), 6)
            self.assertEqual(len({job.key for job in planned_jobs(plan)}), 6)
            for job in requirements:
                entries = [entry for entry in plan["entries"] if entry["profile"]["name"] == job.profile.name]
                total = sum(entry["minutes"] for entry in entries)
                self.assertTrue(60 <= total <= 91)
                budgets.add(total)
                self.assertEqual([entry["part"] for entry in entries], [1, 2, 3])
                self.assertLessEqual(max(entry["minutes"] for entry in entries)
                                     - min(entry["minutes"] for entry in entries), 1)
                for part, entry in enumerate(entries):
                    start, stop = map(datetime.fromisoformat, (entry["start_at"], entry["stop_at"]))
                    self.assertTrue(NOW + timedelta(hours=2 * part) <= start < stop
                                    <= NOW + timedelta(hours=2 * (part + 1)))
                    self.assertEqual((stop - start).total_seconds(), entry["minutes"] * 60)
                    self.assertEqual((entry["id"], entry["task_id"], entry["parts"]),
                                     (f"notebook:part-{part + 1}", "notebook", 3))
            for previous, following in zip(plan["entries"], plan["entries"][1:]):
                self.assertLessEqual(previous["stop_at"], following["start_at"])
            restored = planned_jobs(json.loads(json.dumps(plan, default=str)))
            for job in restored:
                self.assertEqual(job.workflow, requirements[0].workflow)
        self.assertGreater(len(budgets), 1)

    def test_whole_minute_rounding_fits_even_full_and_short_windows(self):
        task = self.data["schemes"]["standard"]["tasks"]["notebook"]
        for total, parts in ((7, 5), (8, 5), (7, 7)):
            with self.subTest(total=total, parts=parts):
                task.update(daily_minutes=[total, total], stop_time="09:08", parts=parts)
                entries = plan_day(self.load()[:1], NOW.date(), rng=random.Random(4))["entries"]
                self.assertEqual(sum(entry["minutes"] for entry in entries), total)
                self.assertTrue(all(entry["minutes"] >= 1 for entry in entries))
                self.assertEqual(entries[0]["start_at"], NOW.isoformat(timespec="microseconds"))
                self.assertLessEqual(entries[-1]["stop_at"], (NOW + timedelta(minutes=8)).isoformat(timespec="microseconds"))

    def test_parts_obey_shared_browser_capacity_and_reject_overload(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"].update(parts=3, stop_time="11:00")
        jobs = self.load()
        jobs[1] = replace(jobs[1], profile=replace(jobs[1].profile, user_data_dir=jobs[0].profile.user_data_dir))
        entries = plan_day(jobs, NOW.date(), rng=random.Random(4))["entries"]
        self.assertEqual(len(entries), 6)
        for previous, following in zip(entries, entries[1:]):
            self.assertLessEqual(previous["stop_at"], following["start_at"])
        self.data["schemes"]["standard"]["tasks"]["notebook"]["stop_time"] = "10:00"
        with self.assertRaisesRegex(ValueError, "cannot fit"):
            plan_day(self.load(), NOW.date(), max_concurrent=1)

    def test_full_day_of_one_minute_parts_does_not_hit_recursion_limit(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"].update(
            daily_minutes=[1440, 1440], start_time="00:00", stop_time="24:00", parts=1440)
        entries = plan_day(self.load()[:1], NOW.date(), rng=random.Random(4))["entries"]
        self.assertEqual(len(entries), 1440)
        self.assertEqual(sum(entry["minutes"] for entry in entries), 1440)
        self.assertEqual(entries[0]["start_at"], NOW.replace(hour=0).isoformat(timespec="microseconds"))
        self.assertEqual(entries[-1]["stop_at"], (NOW.replace(hour=0) + timedelta(days=1)).isoformat(timespec="microseconds"))

    def test_planner_backtracks_when_a_continuous_session_blocks_the_rest(self):
        base = self.load()[0]
        jobs = [replace(base, id=task_id, recurrence=replace(base.recurrence, daily_minutes=(2, 2),
                        start_time=(NOW + timedelta(minutes=start)).time(),
                        stop_time=(NOW + timedelta(minutes=stop)).time()))
                for task_id, start, stop in (("first", 0, 4), ("second", 2, 6), ("third", 0, 6))]
        entries = plan_day(jobs, NOW.date(), rng=random.Random(1))["entries"]
        self.assertEqual(len(entries), 3)
        for previous, following in zip(entries, entries[1:]):
            self.assertLessEqual(previous["stop_at"], following["start_at"])
        first = next(entry for entry in entries if entry["id"] == "first")
        self.assertNotEqual(first["start_at"], (NOW + timedelta(minutes=1)).isoformat(timespec="microseconds"))

    def test_planner_rejects_fragmented_free_minutes_without_a_continuous_slot(self):
        base = self.load()[0]
        jobs = [replace(base, id=task_id, recurrence=replace(base.recurrence, daily_minutes=(minutes, minutes),
                        start_time=(NOW + timedelta(minutes=start)).time(),
                        stop_time=(NOW + timedelta(minutes=stop)).time()))
                for task_id, minutes, start, stop in (("early", 1, 1, 2), ("late", 1, 3, 4), ("flexible", 2, 0, 5))]
        with self.assertRaisesRegex(ValueError, "cannot fit"):
            plan_day(jobs, NOW.date(), rng=random.Random(1))

    def test_saved_parts_keep_original_count_and_times_after_config_changes(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"].update(parts=3, stop_time="15:00")
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            original = json.dumps(state.ensure_day(jobs, NOW, rng=random.Random(3)), default=str, sort_keys=True)
            self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM schedule_entries").fetchone()[0], 6)
        changed = [replace(job, recurrence=replace(job.recurrence, parts=2)) for job in jobs]
        with AutoScheduleStore(self.database) as state:
            restored = state.ensure_day(changed, NOW + timedelta(hours=1))
            self.assertEqual(json.dumps(restored, sort_keys=True), original)
        self.assertEqual(len(auto_schedule_plan(changed, self.database, now=NOW)["entries"]), 6)

    def test_sampled_minutes_fit_windows_and_capacity(self):
        task = self.data["schemes"]["standard"]["tasks"]["notebook"]
        task.update(daily_minutes=[15, 60], stop_time="13:00")
        requirements = self.load()
        lengths = set()
        for seed in range(10):
            plan = plan_day(requirements, NOW.date(), max_concurrent=1, rng=random.Random(seed))
            entries = plan["entries"]
            for entry in entries:
                start, stop = map(datetime.fromisoformat, (entry["start_at"], entry["stop_at"]))
                self.assertTrue(NOW <= start < stop <= NOW.replace(hour=13))
                self.assertEqual((stop - start).total_seconds(), entry["minutes"] * 60)
                self.assertTrue(15 <= entry["minutes"] <= 60)
                lengths.add(entry["minutes"])
            self.assertLessEqual(entries[0]["stop_at"], entries[1]["start_at"])
        self.assertGreater(len(lengths), 1)

    def test_same_profile_and_shared_browser_never_overlap(self):
        task = self.data["schemes"]["standard"]["tasks"]["notebook"]
        task["stop_time"] = "11:00"
        jobs = self.load()
        for other in (replace(jobs[1], profile=jobs[0].profile),
                      replace(jobs[1], profile=replace(jobs[1].profile, user_data_dir=jobs[0].profile.user_data_dir))):
            entries = plan_day([jobs[0], other], NOW.date(), rng=random.Random(4))["entries"]
            self.assertLessEqual(entries[0]["stop_at"], entries[1]["start_at"])

    def test_tight_window_is_not_crowded_out_by_flexible_task(self):
        jobs = self.load()
        jobs[0] = replace(jobs[0], recurrence=replace(jobs[0].recurrence, stop_time=NOW.replace(hour=11).time()))
        entries = plan_day(jobs, NOW.date(), max_concurrent=1, rng=random.Random(3))["entries"]
        self.assertEqual(entries[0]["profile"]["name"], "two")
        self.assertEqual(entries[1]["start_at"], NOW.replace(hour=10).isoformat(timespec="microseconds"))

    def test_infeasible_plan_saves_nothing_and_does_not_reduce_sampled_minutes(self):
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            with self.assertRaisesRegex(ValueError, "cannot fit"):
                state.ensure_day(jobs, NOW, max_concurrent=1)
            self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM auto_schedule_days").fetchone()[0], 0)
            self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM schedule_entries").fetchone()[0], 0)

    def test_saved_day_and_workflows_survive_restart_and_config_changes(self):
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            original = json.dumps(state.ensure_day(jobs, NOW), default=str, sort_keys=True)
        changed = [replace(job, recurrence=replace(job.recurrence, daily_minutes=(10, 10))) for job in jobs]
        with AutoScheduleStore(self.database) as state, patch("zepuppeteer.auto_scheduler.plan_day") as planner:
            restored = state.ensure_day(changed, NOW + timedelta(minutes=5), max_concurrent=1)
            self.assertEqual(json.dumps(restored, sort_keys=True), original)
            planner.assert_not_called()
        preview = auto_schedule_plan(changed, self.database, now=NOW)
        self.assertTrue(preview["persisted"])
        self.assertEqual([e["minutes"] for e in preview["entries"]], [60, 60])

    def test_day_rollover_saves_new_budget(self):
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            first = state.ensure_day(jobs, NOW)
            second = state.ensure_day(jobs, NOW + timedelta(days=1))
            self.assertNotEqual(first["execution_source"], second["execution_source"])
            self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM auto_schedule_days").fetchone()[0], 2)

    def test_elapsed_minutes_across_dst_and_24_hour_end(self):
        self.data["timezone"] = "America/New_York"
        self.data["schemes"]["standard"]["tasks"]["notebook"].update(
            daily_minutes=[120, 120], start_time="00:00", stop_time="24:00")
        jobs = self.load()
        for day, hours in ((datetime(2026, 3, 8).date(), 23), (datetime(2026, 11, 1).date(), 25)):
            plan = plan_day(jobs, day, rng=random.Random(7))
            self.assertEqual((datetime.fromisoformat(plan["ends_at"]) - datetime.fromisoformat(plan["starts_at"])).total_seconds(), hours * 3600)
            for entry in plan["entries"]:
                self.assertEqual((datetime.fromisoformat(entry["stop_at"]) - datetime.fromisoformat(entry["start_at"])).total_seconds(), 7200)


class AutoExecutionTests(AutoFixture, unittest.IsolatedAsyncioTestCase):
    async def test_each_part_runs_every_workflow_step_with_a_fresh_checkpoint(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["parts"] = 3
        jobs = self.load()[:1]
        events = []
        now = NOW
        args = SimpleNamespace(executable="/browser", no_install=True, no_trace=True,
                               artifacts_dir=str(self.root / "artifacts"))

        @asynccontextmanager
        async def desktop(profile):
            yield

        @asynccontextmanager
        async def network(*args, **kwargs):
            yield "/browser", None

        async def work(ctx):
            events.append((ctx.run_id, ctx.step_id))
            return TaskResult(outputs={"previous": ctx.step_id})

        async def direct_task(task, ctx):
            return await task(ctx)

        async def execute(job):
            payload = json.loads(json.dumps(job_payload(job, state, args), default=str))
            result = await run_payload(payload)
            return SimpleNamespace(**result)

        with patch("zepuppeteer.schedule_worker.profile_desktop", desktop), \
                patch("zepuppeteer.schedule_worker.resolve_tasks", return_value={step.task: work for step in jobs[0].workflow.steps}), \
                patch("zepuppeteer.cli._browser_session", AsyncMock(return_value=(None, "/browser"))), \
                patch("zepuppeteer.runner.profile_network", network), \
                patch("zepuppeteer.desktop.DesktopBrowser.open", AsyncMock(return_value=SimpleNamespace(close=AsyncMock(), pages=[]))), \
                patch("zepuppeteer.browser_safety.run_guarded_task", side_effect=direct_task), \
                patch("zepuppeteer.runner.utcnow", side_effect=lambda: now), \
                patch("zepuppeteer.schedule_worker.utcnow", side_effect=lambda: now):
            for part in range(3):
                now = NOW + timedelta(minutes=20 * part)
                with AutoScheduleStore(self.database) as state:
                    await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: now)
                    entries = auto_schedule_plan(jobs, self.database, now=now)["entries"]
                    self.assertEqual([entry["status"] for entry in entries],
                                     ["success"] * (part + 1) + ["pending"] * (2 - part))
            # A restart after completion must not run any part a second time.
            with AutoScheduleStore(self.database) as state:
                await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: now)
        self.assertEqual(len(events), 9)
        self.assertEqual(len({run_id for run_id, _ in events}), 3)
        self.assertEqual([step for _, step in events], ["start", "keep_alive", "stop"] * 3)

    async def test_failure_in_first_part_does_not_suspend_later_parts(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["parts"] = 3
        jobs = self.load()[:1]
        jobs[0].profile.settings["execution"]["max_attempts"] = 1
        now, sleeps = NOW, 0
        execute = AsyncMock(side_effect=[TaskResult(success=False, error="Temporary task failure"),
                                         TaskResult(), TaskResult()])

        async def advance(seconds):
            nonlocal now, sleeps
            sleeps += 1
            if sleeps >= 3:
                raise asyncio.CancelledError
            now = NOW + timedelta(minutes=20 * sleeps)

        with AutoScheduleStore(self.database) as state, patch("zepuppeteer.auto_scheduler.asyncio.sleep", advance):
            with self.assertRaises(asyncio.CancelledError):
                await run_auto_scheduler(jobs, execute, state, clock=lambda: now)
            self.assertEqual(execute.await_count, 3)
            self.assertEqual([row[0] for row in state.connection.execute("SELECT status FROM schedule_entries ORDER BY task_id")],
                             ["suspended", "success", "success"])

    async def test_completed_sessions_are_not_repeated_after_restart(self):
        jobs = self.load()
        execute = AsyncMock(return_value=TaskResult())
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW)
        self.assertEqual(execute.await_count, 2)
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW)
            saved = planned_jobs(state.ensure_day(jobs, NOW))[0]
            self.assertIn("success", command_reply("/upcoming", [saved], state, now=NOW))
            self.assertNotIn("waiting in queue", command_reply("/upcoming", [saved], state, now=NOW))
        self.assertEqual(execute.await_count, 2)

    async def test_missed_days_and_today_expired_sessions_never_open_browser(self):
        jobs = self.load()
        execute = AsyncMock(return_value=TaskResult())
        with AutoScheduleStore(self.database) as state:
            state.ensure_day(jobs, NOW)
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW + timedelta(days=1, hours=2))
            statuses = [row[0] for row in state.connection.execute("SELECT status FROM schedule_entries")]
            self.assertEqual(statuses, ["missed"] * 4)
        execute.assert_not_awaited()

    async def test_interrupted_session_reuses_id_and_original_deadline(self):
        jobs = self.load()[:1]
        with AutoScheduleStore(self.database) as state:
            saved = planned_jobs(state.ensure_day(jobs, NOW))[0]
            state.start(saved, NOW)
            original = dict(state.entry(saved))
        async def execute(job):
            self.assertEqual(state.entry(job)["run_id"], original["run_id"])
            self.assertEqual(state.entry(job)["stop_at"], original["stop_at"])
            return TaskResult()
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW + timedelta(minutes=20))
            self.assertEqual(state.entry(saved)["status"], "success")

    async def test_overdue_unstarted_claim_is_missed(self):
        jobs = self.load()[:1]
        execute = AsyncMock()
        with AutoScheduleStore(self.database) as state:
            saved = planned_jobs(state.ensure_day(jobs, NOW))[0]
            state.start(saved, NOW)
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW + timedelta(hours=2))
            self.assertEqual(state.entry(saved)["status"], "missed")
        execute.assert_not_awaited()

    async def test_overdue_worker_allows_cleanup_and_prevents_startup(self):
        workflow = Workflow("session", (Step("start", "activity"), Step("stop", "activity", always_run=True)))
        activity = AsyncMock(return_value=TaskResult())
        with patch("zepuppeteer.schedule_worker.utcnow", return_value=NOW + timedelta(hours=2)):
            tasks = _auto_session_tasks(workflow, {"activity": activity}, NOW + timedelta(hours=1))
            result = await tasks["activity"](SimpleNamespace(step_id="start"))
            self.assertFalse(result.success)
            activity.assert_not_awaited()
            self.assertTrue((await tasks["activity"](SimpleNamespace(step_id="stop"))).success)
            activity.assert_awaited_once()

    async def test_cancellation_records_checkpoint_and_waits_for_cleanup(self):
        jobs = self.load()[:1]
        started, cleaned = asyncio.Event(), asyncio.Event()
        async def execute(job):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        with AutoScheduleStore(self.database) as state:
            running = asyncio.create_task(run_auto_scheduler(jobs, execute, state, clock=lambda: NOW))
            await asyncio.wait_for(started.wait(), 2)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
            self.assertTrue(cleaned.is_set())
            job = planned_jobs(state.ensure_day(jobs, NOW))[0]
            self.assertEqual(state.entry(job)["status"], "cancelled")
            self.assertIsNotNone(state.entry(job)["run_id"])

    async def test_profiles_execute_concurrently_within_limit(self):
        jobs = self.load()
        active, peak = 0, 0
        gate = asyncio.Event()
        async def execute(job):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == 2:
                gate.set()
            await gate.wait()
            active -= 1
            return TaskResult()
        with AutoScheduleStore(self.database) as state:
            await asyncio.wait_for(run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW), 2)
        self.assertEqual(peak, 2)

    async def test_continuous_scheduler_plans_next_day_without_restart(self):
        jobs = self.load()[:1]
        now = NOW.replace(hour=11)
        execute = AsyncMock(return_value=TaskResult())
        async def advance(seconds):
            nonlocal now
            if execute.await_count:
                raise asyncio.CancelledError
            now = NOW + timedelta(days=1)
        with AutoScheduleStore(self.database) as state, patch("zepuppeteer.auto_scheduler.asyncio.sleep", advance):
            with self.assertRaises(asyncio.CancelledError):
                await run_auto_scheduler(jobs, execute, state, clock=lambda: now)
            self.assertEqual(state.connection.execute("SELECT COUNT(*) FROM auto_schedule_days").fetchone()[0], 2)
            self.assertEqual(execute.await_count, 1)

    async def test_task_failure_does_not_suspend_the_next_days_session(self):
        jobs = self.load()[:1]
        jobs[0].profile.settings["execution"]["max_attempts"] = 1
        now, sleeps = NOW, 0
        execute = AsyncMock(side_effect=[TaskResult(success=False, error="Temporary task failure"), TaskResult()])
        async def advance(seconds):
            nonlocal now, sleeps
            sleeps += 1
            if sleeps == 1:
                now += timedelta(days=1)
            else:
                raise asyncio.CancelledError
        with AutoScheduleStore(self.database) as state, patch("zepuppeteer.auto_scheduler.asyncio.sleep", advance):
            with self.assertRaises(asyncio.CancelledError):
                await run_auto_scheduler(jobs, execute, state, clock=lambda: now)
            self.assertEqual(execute.await_count, 2)


class DailyScheduleMessageTests(AutoFixture, unittest.IsolatedAsyncioTestCase):
    async def test_continuous_scheduler_announces_new_day_without_a_restart(self):
        jobs = self.load()[:1]
        now = NOW
        original_sleep = asyncio.sleep
        execute = AsyncMock(return_value=TaskResult())

        async def advance(seconds):
            nonlocal now
            if self.daily_message.await_count >= 2:
                raise asyncio.CancelledError
            now = NOW + timedelta(days=1)
            await original_sleep(0)

        with AutoScheduleStore(self.database) as state, patch("zepuppeteer.auto_scheduler.asyncio.sleep", advance):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(run_auto_scheduler(jobs, execute, state, clock=lambda: now), 2)
        self.assertEqual(self.daily_message.await_count, 2)
        self.assertIn("Wednesday, 2 Dec 2026", self.daily_message.await_args_list[0].args[0])
        self.assertIn("Thursday, 3 Dec 2026", self.daily_message.await_args_list[1].args[0])

    async def test_summary_is_sent_once_for_saved_day_and_again_for_the_next_day(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["parts"] = 3
        jobs = self.load()
        execute = AsyncMock(return_value=TaskResult())
        for when in (NOW, NOW + timedelta(minutes=20)):
            with AutoScheduleStore(self.database) as state:
                await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: when)
        self.daily_message.assert_awaited_once()
        message = self.daily_message.await_args.args[0]
        self.assertIn("Daily schedule — Wednesday, 2 Dec 2026", message)
        self.assertIn("Timezone: UTC", message)
        self.assertIn("2 profiles · 6 sessions · 2 hours total activity", message)
        for name in ("one", "two"):
            self.assertIn(f"Profile: {name} — 1 hour total", message)
        self.assertIn("Part 1 of 3: 09:00–09:20 · 20 minutes · Scheduled", message)
        self.assertIn("Part 3 of 3: 09:40–10:00 · 20 minutes · Scheduled", message)
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW + timedelta(days=1))
        self.assertEqual(self.daily_message.await_count, 2)
        self.assertIn("Thursday, 3 Dec 2026", self.daily_message.await_args.args[0])

    async def test_slow_telegram_does_not_hold_up_profile_work(self):
        jobs = self.load()[:1]
        started = asyncio.Event()

        async def send(message):
            await started.wait()
            return True

        async def execute(job):
            started.set()
            return TaskResult()

        self.daily_message.side_effect = send
        with AutoScheduleStore(self.database) as state:
            await asyncio.wait_for(run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW), 2)
        self.daily_message.assert_awaited_once()

    async def test_profile_filter_is_respected_and_each_selection_is_announced_once(self):
        jobs = self.load()
        execute = AsyncMock(return_value=TaskResult())
        for selected in ({"one"}, {"one"}, {"two"}):
            with AutoScheduleStore(self.database) as state:
                await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW,
                                         selected_profiles=selected)
        self.assertEqual(self.daily_message.await_count, 2)
        first, second = [call.args[0] for call in self.daily_message.await_args_list]
        self.assertIn("Profile: one", first)
        self.assertNotIn("Profile: two", first)
        self.assertIn("Profile: two", second)
        self.assertNotIn("Profile: one", second)

    async def test_partial_delivery_retries_only_unsent_chunks_after_restart(self):
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            plan = state.ensure_day(jobs, NOW)
            self.daily_message.side_effect = [True, False]
            with patch("zepuppeteer.auto_scheduler.message_chunks", return_value=iter(["first", "second", "third"])):
                await _deliver_day_summary(state, plan, None, NOW)
        self.assertEqual([call.args[0] for call in self.daily_message.await_args_list], ["first", "second"])
        self.daily_message.reset_mock(side_effect=True)
        with AutoScheduleStore(self.database) as state:
            await _deliver_day_summary(state, plan, None, NOW + timedelta(minutes=4))
            self.daily_message.assert_not_awaited()
            await _deliver_day_summary(state, plan, None, NOW + timedelta(minutes=5))
            self.assertEqual([call.args[0] for call in self.daily_message.await_args_list], ["second", "third"])
            self.assertEqual(state.connection.execute(
                "SELECT COUNT(*) FROM auto_schedule_messages WHERE delivered_at IS NOT NULL").fetchone()[0], 3)

    async def test_replacing_a_plan_clears_old_receipts_and_sends_a_fresh_summary(self):
        jobs = self.load()
        with AutoScheduleStore(self.database) as state:
            plan = state.ensure_day(jobs, NOW)
            await _deliver_day_summary(state, plan, None, NOW)
            removed = state.overrun_day(jobs, NOW)
            self.assertEqual(removed["auto_schedule_messages"], 1)
            replacement = state.ensure_day(jobs, NOW)
            await _deliver_day_summary(state, replacement, None, NOW)
        self.assertEqual(self.daily_message.await_count, 2)

    async def test_delivery_failure_keeps_summary_pending_and_allows_work_to_finish(self):
        jobs = self.load()
        self.daily_message.return_value = False
        execute = AsyncMock(return_value=TaskResult())
        with AutoScheduleStore(self.database) as state:
            failures = await run_auto_scheduler(jobs, execute, state, once=True, clock=lambda: NOW)
            self.assertEqual(failures, 0)
            self.assertEqual(execute.await_count, 2)
            self.assertIsNone(state.connection.execute("SELECT delivered_at FROM auto_schedule_messages").fetchone()[0])
