import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.auto_schedule_config import DailyActivity
from zepuppeteer.auto_scheduler import AutoScheduleStore, planned_jobs
from zepuppeteer.models import Profile, Step, Workflow
from zepuppeteer.schedule_config import ScheduledJob
from zepuppeteer.session_scheduler import ScheduleStore
from zepuppeteer.telegram.bot import command_reply, poll_commands


NOW = datetime(2026, 12, 3, 7, tzinfo=timezone.utc)


class QueryFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.enterContext(AutoScheduleStore(self.root / "state.sqlite"))
        profiles = [Profile(name, self.root / name, settings={"secret": "DO-NOT-SEND"})
                    for name in ("account one", "acc2", "other")]
        workflow = Workflow("colab_human_session", (
            Step("start", "colab_human.start_runtime", {"token": "DO-NOT-SEND"}),
            Step("keep_alive", "colab_human.runtime_keep_alive", input_from="start", wait_until_stop=True),
            Step("stop", "colab_human.stop_runtime", input_from="keep_alive", always_run=True)))
        recurrence = DailyActivity(ZoneInfo("UTC"), (120, 120), time(8), time(10), parts=3)
        source = str(self.root / "auto.json")
        self.requirements = [ScheduledJob(source, profile, "daily", "notebook", recurrence, workflow)
                             for profile in profiles[:2]]
        other = Workflow("other_session", (Step("hold", "vpnCheck", wait_until_stop=True),))
        self.requirements += [ScheduledJob(source, profile, "daily", "other_task",
            DailyActivity(ZoneInfo("UTC"), (60, 60), time(hour), time(hour + 1)), other)
            for profile, hour in ((profiles[0], 11), (profiles[2], 14))]
        self.plan = self.state.ensure_day(self.requirements, NOW, rng=random.Random(4))

    def reply(self, text, *, jobs=(), now=NOW):
        return command_reply(text, jobs, self.state, now=now)


class DailyScheduleQueryTests(QueryFixture, unittest.TestCase):
    def test_profile_query_shows_all_its_tasks_and_parts_for_today(self):
        result = self.reply('/profile_schedule "account one"')
        self.assertIn("Schedule for profile: account one", result)
        self.assertIn("Thursday, 3 Dec 2026", result)
        self.assertIn("Profile: account one — 3 hours total", result)
        for part, start, stop in ((1, "08:00", "08:40"), (2, "08:40", "09:20"), (3, "09:20", "10:00")):
            self.assertIn(f"Part {part} of 3: {start}–{stop} · 40 minutes", result)
        self.assertIn("11:00–12:00 · 1 hour", result)
        self.assertIn("other_session", result)
        self.assertNotIn("acc2", result)
        self.assertNotIn("Profile: other", result)
        self.assertNotIn("DO-NOT-SEND", result)
        self.assertNotIn(str(self.root), result)

    def test_task_query_lists_every_assigned_profile_and_time(self):
        result = self.reply("/task_schedule notebook 2026-12-03")
        self.assertIn("Schedule for task: notebook", result)
        self.assertIn("2 profiles · 6 sessions · 4 hours total activity", result)
        self.assertIn("Profile: account one — 2 hours total", result)
        self.assertIn("Profile: acc2 — 2 hours total", result)
        self.assertEqual(result.count("08:00–08:40"), 2)
        self.assertNotIn("other_task", result)
        self.assertNotIn("other_session", result)
        self.assertNotIn("DO-NOT-SEND", result)

    def test_task_selector_accepts_workflow_and_exact_step_names(self):
        for task in ("colab_human_session", "colab_human.start_runtime", "colab_human.runtime_keep_alive"):
            with self.subTest(task=task):
                result = self.reply(f"/task_schedule {task}")
                self.assertIn("2 profiles · 6 sessions", result)
                self.assertNotIn("other_session", result)
        self.assertIn("No saved schedules", self.reply("/task_schedule note"))

    def test_explicit_date_reads_older_plan_and_does_not_mix_in_today(self):
        self.state.ensure_day(self.requirements, NOW - timedelta(days=1))
        result = self.reply('/profile_schedule "account one" 2026-12-02')
        self.assertIn("Wednesday, 2 Dec 2026", result)
        self.assertNotIn("Thursday, 3 Dec 2026", result)
        self.assertIn("· Missed", result)
        result = self.reply('/profile_schedule "account one" today')
        self.assertIn("Thursday, 3 Dec 2026", result)
        self.assertNotIn("Wednesday, 2 Dec 2026", result)

    def test_queries_work_offline_after_restart_and_ignore_live_profile_filters(self):
        with ScheduleStore(self.state.path) as reopened:
            result = command_reply("/task_schedule notebook", [], reopened, now=NOW)
        self.assertIn("Scheduler is offline. Showing saved plans.", result)
        self.assertIn("Profile: acc2", result)
        selected_jobs = [job for job in planned_jobs(self.plan) if job.profile.name == "acc2"]
        result = self.reply('/profile_schedule "account one"', jobs=selected_jobs)
        self.assertIn("Profile: account one", result)
        self.assertNotIn("Scheduler is offline", result)

    def test_commands_are_read_only_and_never_plan_a_missing_day(self):
        before = self.state.path.read_bytes()
        changes = self.state.connection.total_changes
        for text in ('/profile_schedule "account one"', "/task_schedule notebook",
                     '/profile_schedule "account one" 2026-12-04', "/task_schedule notebook 2026-12-04", "/help"):
            result = self.reply(text)
            if "2026-12-04" in text:
                self.assertIn("No saved schedules", result)
                self.assertIn("already-planned days", result)
        self.assertEqual(self.state.connection.total_changes, changes)
        self.assertEqual(self.state.path.read_bytes(), before)
        self.assertEqual(self.state.connection.execute("SELECT COUNT(*) FROM auto_schedule_days").fetchone()[0], 1)

    def test_today_uses_each_schedule_timezone_near_utc_midnight(self):
        now = NOW.replace(hour=1)
        jobs = [replace(job, source=str(self.root / "new_york.json"),
                        recurrence=replace(job.recurrence, zone=ZoneInfo("America/New_York")))
                for job in self.requirements[:2]]
        self.state.ensure_day(jobs, now)
        result = self.reply("/task_schedule notebook", now=now)
        self.assertIn("Wednesday, 2 Dec 2026", result)
        self.assertIn("Thursday, 3 Dec 2026", result)
        self.assertIn("Timezone: America/New_York", result)
        self.assertIn("Timezone: UTC", result)
        result = self.reply("/task_schedule notebook 2026-12-03", now=now)
        self.assertNotIn("America/New_York", result)
        self.assertIn("Timezone: UTC", result)

    def test_statuses_pauses_and_bot_suffix_are_readable(self):
        job = next(job for job in planned_jobs(self.plan) if job.profile.name == "account one")
        self.state.start(job, NOW)
        self.state.finish(job, NOW, "success")
        self.state.pause_profile("account one", "Manual check needed.")
        result = self.reply('/PROFILE_SCHEDULE@my_bot "account one"')
        self.assertIn("· Completed", result)
        self.assertIn("Paused — manual attention required", result)
        self.assertIn("Part 3 of 3", result)

    def test_legacy_plan_without_part_metadata_still_matches_task(self):
        plan = json.loads(json.dumps(self.plan, default=str))
        for entry in plan["entries"]:
            entry.pop("task_id", None)
        with self.state.connection:
            self.state.connection.execute("UPDATE auto_schedule_days SET plan_json=?", (json.dumps(plan),))
        self.assertIn("2 profiles · 6 sessions", self.reply("/task_schedule notebook"))

    def test_bad_syntax_dates_unknown_profiles_and_unknown_tasks_get_useful_replies(self):
        for text in ("/profile_schedule", "/task_schedule", '/profile_schedule "',
                     "/task_schedule notebook 2026-02-30", "/task_schedule notebook 20261203",
                     "/profile_schedule acc2 2026-12-03 extra", "/task_schedule notebook tomorrow"):
            with self.subTest(text=text):
                result = self.reply(text)
                self.assertIn("Usage:", result)
                self.assertIn("YYYY-MM-DD", result)
        self.assertIn("No saved schedules for profile", self.reply("/profile_schedule missing"))
        self.assertIn("No saved schedules for task", self.reply("/task_schedule missing"))

    def test_missing_or_corrupt_plans_never_break_replies_or_dump_their_contents(self):
        with ScheduleStore(self.root / "empty.sqlite") as empty:
            before = empty.path.read_bytes()
            result = command_reply("/task_schedule notebook", [], empty, now=NOW)
            self.assertIn("No saved schedules", result)
            self.assertEqual(empty.path.read_bytes(), before)
        with self.state.connection:
            self.state.connection.execute("UPDATE auto_schedule_days SET plan_json=?", ('{"secret":"DO-NOT-SEND"}',))
        result = self.reply("/task_schedule notebook")
        self.assertIn("could not be read", result)
        self.assertNotIn("DO-NOT-SEND", result)

    def test_help_groups_commands_and_explains_dates_names_and_examples(self):
        result = self.reply("/help")
        for section in ("Daily schedules", "Status and history", "Workflow controls", "Help and connection", "Examples"):
            self.assertIn(section, result)
        for command in ("/profile_schedule", "/task_schedule", "/active_schedules", "/schedules", "/status",
                        "/upcoming", "/history", "/run", "/stop", "/requests", "/ping", "/help"):
            self.assertIn(command, result)
        self.assertIn("YYYY-MM-DD", result)
        self.assertIn("quotes", result)
        self.assertEqual(self.reply("/start"), result)
        self.assertEqual(self.reply("/helpp@my_bot"), result)


class DailyScheduleQueryPollingTests(QueryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_new_commands_send_messages_only_to_authorized_chat(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/task_schedule notebook"}},
            {"update_id": 2, "message": {"chat": {"id": 123}, "from": {"is_bot": True}, "text": "/task_schedule notebook"}},
            {"update_id": 3, "message": {"chat": {"id": 123}, "text": '/profile_schedule "account one" 2026-12-03'}},
            {"update_id": 4, "message": {"chat": {"id": 123}, "text": "/task_schedule notebook 2026-12-03"}},
        ]

        async def inline(function, *args):
            return function(*args)

        with patch("zepuppeteer.telegram.bot.asyncio.to_thread", side_effect=inline), \
                patch("zepuppeteer.telegram.bot.asyncio.sleep", new_callable=AsyncMock), \
                patch("zepuppeteer.telegram.bot._fetch_updates", side_effect=[updates, asyncio.CancelledError]), \
                patch("zepuppeteer.telegram.bot._send_telegram") as send:
            with self.assertRaises(asyncio.CancelledError):
                await poll_commands([], self.state, "token", "123")
        self.assertEqual(send.call_count, 2)
        self.assertIn("Schedule for profile: account one", send.call_args_list[0].args[2])
        self.assertIn("Schedule for task: notebook", send.call_args_list[1].args[2])
        self.assertTrue(all(call.args[:2] == ("token", "123") for call in send.call_args_list))
