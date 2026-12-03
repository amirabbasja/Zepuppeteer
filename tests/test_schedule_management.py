from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import io
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.auto_schedule_config import load_auto_schedule
from zepuppeteer.auto_scheduler import AutoScheduleStore, auto_schedule_plan, planned_jobs, run_auto_scheduler
from zepuppeteer.cli import main, parser, run
from zepuppeteer.models import Profile, Step, TaskResult, Workflow
from zepuppeteer.schedule_config import Recurrence, ScheduledJob
from zepuppeteer.schedule_management import change_schedule_status, read_schedule_status
from zepuppeteer.session_scheduler import run_scheduler, schedule_plan, scheduler_lock
from zepuppeteer.telegram.commands import initialize


NOW = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)


class ScheduleManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "data/state.sqlite"
        self.path = self.root / "schedule.json"
        self.other = self.root / "other.json"
        self.path.write_text(json.dumps({"schemes": {"main": {"tasks": {"notebook": {
            "workflow": "colab_human_session", "daily_minutes": [60, 60],
            "start_time": "09:00", "stop_time": "10:00"}}}},
            "profiles": {"one": {"scheme": "main"}}}))
        self.other.write_text(self.path.read_text())
        self.profile = Profile("one", self.root / "one/camoufox", settings={"execution": {
            "require_vpn": False, "min_profile_interval_seconds": 0, "min_platform_interval_seconds": 0}})
        self.requirements = load_auto_schedule(self.path, [self.profile])
        self.other_requirements = load_auto_schedule(self.other, [self.profile])
        self.workflow = Workflow("check", (Step("probe", "vpnCheck"),))
        self.job = ScheduledJob(str(self.path.resolve()), self.profile, "main", "check",
                                Recurrence("interval", ZoneInfo("UTC"), every_minutes=60), self.workflow)
        self.other_job = replace(self.job, source=str(self.other.resolve()))
        self.enterContext(patch("zepuppeteer.session_scheduler.deliver_sign_in_notices", AsyncMock()))
        self.enterContext(patch("zepuppeteer.auto_scheduler.deliver_sign_in_notices", AsyncMock()))
        self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        self.enterContext(redirect_stdout(io.StringIO()))

    async def start_cli(self, command, *options):
        if command == "auto_scheduler":
            task = {"workflow": "colab_human_session", "daily_minutes": [30, 30],
                    "start_time": "11:00", "stop_time": "11:30"}
        else:
            task = {"task": "vpnCheck", "type": "interval", "every_minutes": 60}
        self.path.write_text(json.dumps({"schemes": {"main": {"tasks": {"notebook": task}}},
                                        "profiles": {"one": {"scheme": "main"}}}))
        @asynccontextmanager
        async def no_bot(*args, **kwargs):
            yield
        args = parser().parse_args([command, "--schedule", str(self.path), "--state-db", str(self.database),
                                    "--once", "--no-install", *options])
        output = io.StringIO()
        with patch("zepuppeteer.cli.discover_profiles", return_value=[self.profile]), \
                patch("zepuppeteer.cli._browser_session", AsyncMock(return_value=(None, "/browser"))) as browser, \
                patch("zepuppeteer.profile_desktop.desktop_dependencies"), \
                patch("zepuppeteer.profile_desktop.assign_desktop"), \
                patch("zepuppeteer.cli.utcnow", return_value=NOW), \
                patch("zepuppeteer.auto_scheduler.utcnow", return_value=NOW), \
                patch("zepuppeteer.session_scheduler.utcnow", return_value=NOW), \
                patch("zepuppeteer.telegram.bot.telegram_scheduler_bot", no_bot), \
                patch("zepuppeteer.auto_scheduler.run_auto_scheduler", AsyncMock(return_value=0)) as auto, \
                patch("zepuppeteer.session_scheduler.run_scheduler", AsyncMock(return_value=0)) as session, \
                redirect_stdout(output):
            await run(args)
        return output.getvalue(), browser, auto, session

    def legacy_marker(self):
        with AutoScheduleStore(self.database) as state, state.connection:
            state.connection.execute("INSERT OR REPLACE INTO discontinued_schedules VALUES (?, ?)",
                                     (str(self.path.resolve()), NOW.isoformat()))

    def seed(self):
        with AutoScheduleStore(self.database) as state:
            plan = state.ensure_day(self.requirements, NOW)
            other = state.ensure_day(self.other_requirements, NOW)
            state.queue_day_summary(plan, None, NOW)
            state.queue_day_summary(other, None, NOW)
            state.sync(self.job, NOW)
            state.sync(self.other_job, NOW)
            initialize(state)
            with state.connection:
                for row in state.connection.execute("SELECT config,profile,task_id FROM schedule_entries").fetchall():
                    key = tuple(row)
                    state.connection.execute("INSERT INTO telegram_schedule_definitions VALUES (?, ?, ?, '{}')", key)
                    state.connection.execute("INSERT INTO scheduler_notices VALUES (?, ?, ?, ?, ?)", (*key, NOW.isoformat(), "Old notice"))
                    state.connection.execute("INSERT INTO scheduler_notice_delivery VALUES (?, ?, ?, ?, ?)", (*key, NOW.isoformat(), NOW.isoformat()))
            state.reserve_rate_start(self.job, NOW)
            state.begin_run("history", self.workflow, [self.profile], self.root / "artifacts")
            state.finish_step("history", "one", "probe", "success")
            state.finish_profile("history", "one", "success")
            state.finish_run("history", "success")
            return plan

    def snapshot(self, state):
        tables = ("auto_schedule_days", "auto_schedule_messages", "schedule_entries", "scheduled_runs", "runs", "profile_runs", "step_runs", "scheduler_notices", "scheduler_notice_delivery", "telegram_schedule_definitions", "execution_start_limits", "discontinued_schedules")
        return {name: [tuple(row) for row in state.connection.execute(f"SELECT * FROM {name} ORDER BY rowid")]
                for name in tables}

    def test_discontinue_removes_only_scheduling_state_and_legacy_marker(self):
        plan = self.seed()
        self.legacy_marker()
        with AutoScheduleStore(self.database) as state:
            state.pause_profile("one", "VPN failed.")
            before = self.snapshot(state)
        result = change_schedule_status(self.database, self.path, discontinue=True)
        self.assertTrue(result["ready_for_new_schedule"])
        self.assertFalse(result["discontinued"])
        self.assertEqual(result["registered_tasks"], 0)
        self.assertEqual(result["saved_days"], [])
        self.assertEqual(result["removed"]["schedule_entries"], 2)
        self.assertEqual(result["removed"]["auto_schedule_days"], 1)
        self.assertEqual(result["removed"]["auto_schedule_messages"], 1)
        self.assertEqual(result["removed"]["discontinued_schedules"], 1)
        with AutoScheduleStore(self.database) as state:
            after = self.snapshot(state)
            for table in ("scheduled_runs", "runs", "profile_runs", "step_runs", "execution_start_limits"):
                self.assertEqual(after[table], before[table])
            for table in ("auto_schedule_days", "auto_schedule_messages", "schedule_entries", "scheduler_notices", "scheduler_notice_delivery", "telegram_schedule_definitions"):
                self.assertEqual(after[table], [row for row in before[table] if row[0] not in (str(self.path.resolve()), plan["execution_source"])])
            self.assertEqual(state.sign_in_reason("one"), "VPN failed.")
            self.assertIsNone(state.discontinued_at(self.job.source))
        again = change_schedule_status(self.database, self.path, discontinue=True)
        self.assertTrue(all(count == 0 for count in again["removed"].values()))

    def test_resume_only_clears_an_old_disable_marker(self):
        plan = self.seed()
        self.legacy_marker()
        result = change_schedule_status(self.database, self.path, discontinue=False)
        self.assertFalse(result["discontinued"])
        with AutoScheduleStore(self.database) as state:
            restored = state.ensure_day(self.requirements, NOW)
            self.assertEqual(json.dumps(restored, sort_keys=True), json.dumps(plan, default=str, sort_keys=True))

    def test_dry_run_and_status_reads_do_not_create_files_or_change_database(self):
        result = change_schedule_status(self.database, self.path, discontinue=True, dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertFalse(self.database.parent.exists())
        self.seed()
        before = self.database.read_bytes()
        result = change_schedule_status(self.database, self.path, discontinue=True, dry_run=True)
        self.assertEqual(result["would_remove"]["schedule_entries"], 2)
        self.assertEqual(result["would_remove"]["auto_schedule_days"], 1)
        self.assertEqual(self.database.read_bytes(), before)

    def test_active_scheduler_lock_refuses_changes_without_writing(self):
        self.seed()
        before = self.database.read_bytes()
        with scheduler_lock(self.database):
            with self.assertRaisesRegex(RuntimeError, "Stop the scheduler"):
                change_schedule_status(self.database, self.path, discontinue=True)
        self.assertEqual(self.database.read_bytes(), before)

    def test_missing_config_can_be_cleared_if_registered_but_unknown_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "No saved schedule"):
            change_schedule_status(self.database, self.root / "typo.json", discontinue=True)
        self.assertFalse(self.database.exists())
        self.seed()
        self.path.unlink()
        self.assertTrue(change_schedule_status(self.database, self.path, discontinue=True)["ready_for_new_schedule"])

    def test_orphan_daily_entries_are_removed_without_matching_another_filename(self):
        self.seed()
        orphan = replace(self.job, source=f"auto_scheduler:{self.path.resolve()}:2026-12-01")
        unrelated = replace(self.job, source=f"auto_scheduler:{self.path.resolve()}:extra:2026-12-01")
        with AutoScheduleStore(self.database) as state:
            state.sync(orphan, NOW)
            state.sync(unrelated, NOW)
        change_schedule_status(self.database, self.path, discontinue=True)
        with AutoScheduleStore(self.database) as state:
            self.assertIsNone(state.entry(orphan))
            self.assertIsNotNone(state.entry(unrelated))

    async def test_same_day_restart_uses_changed_json_and_a_new_workflow_id(self):
        plan = self.seed()
        old_job = planned_jobs(plan)[0]
        with AutoScheduleStore(self.database) as state:
            state.start(old_job, NOW)
            old_id = state.entry(old_job)["run_id"]
            state.interrupt(old_job, NOW)
        change_schedule_status(self.database, self.path, discontinue=True)
        data = json.loads(self.path.read_text())
        data["schemes"]["main"]["tasks"]["notebook"].update(
            daily_minutes=[30, 30], start_time="11:00", stop_time="11:30")
        self.path.write_text(json.dumps(data))
        changed = load_auto_schedule(self.path, [self.profile])
        execute = AsyncMock(return_value=TaskResult())
        with AutoScheduleStore(self.database) as state:
            await run_auto_scheduler(changed, execute, state, once=True, clock=lambda: NOW.replace(hour=11))
            replacement = state.ensure_day(changed, NOW)
            job = planned_jobs(replacement)[0]
            self.assertEqual(replacement["day"], plan["day"])
            self.assertEqual(job.recurrence.minutes, 30)
            self.assertEqual(job.recurrence.start, NOW.replace(hour=11))
            self.assertNotEqual(state.entry(job)["run_id"], old_id)
        execute.assert_awaited_once()

    async def test_session_scheduler_can_register_fresh_occurrences_after_removal(self):
        self.seed()
        change_schedule_status(self.database, self.path, discontinue=True)
        execute = AsyncMock(return_value=TaskResult())
        with AutoScheduleStore(self.database) as state:
            await run_scheduler([self.job], execute, state, once=True, clock=lambda: NOW)
            self.assertEqual(state.entry(self.job)["status"], "success")
            self.assertIsNotNone(state.entry(self.other_job))
        execute.assert_awaited_once_with(self.job)

    def test_previews_show_a_fresh_unsaved_plan_after_discontinuation(self):
        self.seed()
        self.legacy_marker()
        change_schedule_status(self.database, self.path, discontinue=True)
        before = self.database.read_bytes()
        preview = schedule_plan([self.job], self.database, now=NOW)[0]
        self.assertFalse(preview["discontinued"])
        self.assertTrue(preview["due"])
        self.assertIsNone(preview["last_status"])
        self.assertFalse(auto_schedule_plan(self.requirements, self.database, now=NOW)["persisted"])
        self.assertEqual(self.database.read_bytes(), before)

    def test_cli_removal_does_not_open_a_browser_or_start_the_bot(self):
        self.seed()
        self.legacy_marker()
        with patch("zepuppeteer.cli._browser_session", AsyncMock()) as browser, \
                patch("zepuppeteer.cli.discover_profiles") as discovery, \
                patch("zepuppeteer.telegram.bot.telegram_app_bot") as bot:
            output = io.StringIO()
            with redirect_stdout(output):
                main(["discontinue-schedule", "--schedule", str(self.path), "--state-db", str(self.database)])
            self.assertTrue(json.loads(output.getvalue())["ready_for_new_schedule"])
            browser.assert_not_awaited()
            discovery.assert_not_called()
            bot.assert_not_called()

    async def test_cli_overrun_replaces_the_saved_plan_for_both_schedulers_and_alias(self):
        for command in ("auto_scheduler", "session_scheduler", "schedule"):
            with self.subTest(command=command):
                if not self.database.exists():
                    self.seed()
                self.legacy_marker()
                output, browser, auto, session = await self.start_cli(command, "--overrun")
                self.assertIn("Overrun:", output)
                browser.assert_awaited_once()
                self.assertFalse(read_schedule_status(self.database, self.path)["discontinued"])
                with AutoScheduleStore(self.database) as state:
                    self.assertIsNotNone(state.entry(self.other_job))
                    if command == "auto_scheduler":
                        saved = state.ensure_day(load_auto_schedule(self.path, [self.profile]), NOW)
                        self.assertEqual(saved["entries"][0]["minutes"], 30)
                        self.assertEqual(planned_jobs(saved)[0].recurrence.start, NOW.replace(hour=11))
                        auto.assert_awaited_once()
                    else:
                        self.assertIsNone(state.entry(self.job))
                        session.assert_awaited_once()

    async def test_cli_overrun_dry_run_leaves_saved_data_untouched(self):
        self.seed()
        self.legacy_marker()
        before = self.database.read_bytes()
        for command in ("auto_scheduler", "session_scheduler", "schedule"):
            output, browser, auto, session = await self.start_cli(command, "--overrun", "--dry-run")
            preview = json.loads(output)
            self.assertTrue(preview["overrun"])
            if command == "auto_scheduler":
                self.assertFalse(preview["persisted"])
                self.assertEqual(preview["entries"][0]["minutes"], 30)
            else:
                self.assertTrue(all(task["last_status"] is None for task in preview["scheduled_tasks"]))
            browser.assert_not_awaited()
            auto.assert_not_awaited()
            session.assert_not_awaited()
        self.assertEqual(self.database.read_bytes(), before)

    async def test_cli_overrun_refuses_to_replace_a_running_schedulers_state(self):
        self.seed()
        before = self.database.read_bytes()
        with scheduler_lock(self.database):
            for command in ("auto_scheduler", "session_scheduler"):
                with self.assertRaisesRegex(RuntimeError, "Another scheduler"):
                    await self.start_cli(command, "--overrun")
        self.assertEqual(self.database.read_bytes(), before)

    def test_overrun_planning_failure_preserves_the_previous_plan(self):
        self.seed()
        second = replace(self.requirements[0], profile=replace(self.profile, name="two", user_data_dir=self.root / "two"))
        with AutoScheduleStore(self.database) as state:
            before = self.snapshot(state)
            with self.assertRaisesRegex(ValueError, "cannot fit"):
                state.overrun_day([*self.requirements, second], NOW, max_concurrent=1)
            self.assertEqual(self.snapshot(state), before)

    def test_overrun_write_failure_rolls_back_removals(self):
        self.seed()
        self.legacy_marker()
        with AutoScheduleStore(self.database) as state:
            state.connection.execute("CREATE TRIGGER reject_plan BEFORE INSERT ON auto_schedule_days BEGIN SELECT RAISE(ABORT, 'replacement rejected'); END")
            before = self.snapshot(state)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "replacement rejected"):
                state.overrun_day(self.requirements, NOW)
            self.assertEqual(self.snapshot(state), before)
