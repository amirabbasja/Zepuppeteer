from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from zepuppeteer.auto_schedule_config import DailyActivity
from zepuppeteer.auto_scheduler import AutoScheduleStore, PlannedSession, planned_jobs
from zepuppeteer.models import Profile, Step, Workflow
from zepuppeteer.schedule_config import ScheduledJob
from zepuppeteer.telegram.schedule_display import format_daily_schedule, format_schedule
from zepuppeteer.telegram.notifications import message_chunks
from zepuppeteer.telegram.bot import command_reply
from zepuppeteer.telegram.commands import initialize


NOW = datetime(2026, 12, 2, 19, tzinfo=timezone.utc)
START = NOW.replace(minute=16)
STOP = NOW.replace(minute=46)
TIMING = {"type": "auto", "timezone": "UTC", "minutes": 30,
          "start_at": START.isoformat(), "stop_at": STOP.isoformat()}
EXPECTED = ("acc5 / notebook\nStatus: Scheduled\nDate: 2 Dec 2026\n"
            "Time: 19:16–19:46 UTC\nDuration: 30 minutes")


class ScheduleDisplayTests(unittest.TestCase):
    def daily_plan(self, **changes):
        entry = {"id": "notebook", "profile": {"name": "acc5", "settings": {"secret": "DO-NOT-SEND"}},
                 "workflow": {"name": "colab_human_session", "steps": [{"params": {"token": "DO-NOT-SEND"}}]},
                 "minutes": 30, "start_at": START.isoformat(), "stop_at": STOP.isoformat()}
        return {"day": "2026-12-02", "timezone": "UTC", "entries": [{**entry, **changes}]}

    def test_daily_summary_is_readable_and_does_not_expose_saved_settings(self):
        result = format_daily_schedule(self.daily_plan(), now=NOW)
        self.assertEqual(result, "Daily schedule — Wednesday, 2 Dec 2026\nTimezone: UTC\n"
                         "1 profile · 1 session · 30 minutes total activity\n\n"
                         "Profile: acc5 — 30 minutes total\nWorkflow: colab_human_session (task: notebook)\n"
                         "19:16–19:46 · 30 minutes · Scheduled")
        self.assertNotIn("DO-NOT-SEND", result)
        self.assertNotIn("start_at", result)

    def test_daily_summary_shows_local_times_midnight_and_elapsed_dst_duration(self):
        plan = self.daily_plan(start_at="2026-11-01T05:30:00+00:00", stop_at="2026-11-01T06:30:00+00:00", minutes=60)
        plan.update(day="2026-11-01", timezone="America/New_York")
        result = format_daily_schedule(plan)
        self.assertIn("01:30 (UTC-04:00)–01:30 (UTC-05:00) · 1 hour", result)
        plan = self.daily_plan(start_at="2026-12-02T23:30:00+00:00", stop_at="2026-12-03T00:00:00+00:00")
        self.assertIn("23:30–3 Dec 2026, 00:00", format_daily_schedule(plan))
        plan["timezone"] = "Asia/Tehran"
        self.assertIn("3 Dec 2026, 03:00–3 Dec 2026, 03:30", format_daily_schedule(plan))

    def test_daily_summary_marks_expired_completed_and_paused_work_clearly(self):
        plan = self.daily_plan()
        self.assertIn("· Missed", format_daily_schedule(plan, now=STOP))
        self.assertIn("· Completed", format_daily_schedule(plan, statuses={("acc5", "notebook"): "success"}, now=STOP))
        self.assertIn("Paused — manual attention required", format_daily_schedule(plan, paused_profiles={"acc5"}))
        self.assertIn("No sessions scheduled.", format_daily_schedule(plan, selected_profiles={"different"}))

    def test_long_daily_summary_fits_telegram_without_losing_parts_or_unicode(self):
        plan = self.daily_plan()
        plan["entries"] = [{**plan["entries"][0], "id": f"notebook:part-{part}", "task_id": "notebook",
                            "part": part, "parts": 100} for part in range(1, 101)]
        plan["entries"][0]["profile"]["name"] = "acc5 🐈"
        text = format_daily_schedule(plan)
        chunks = list(message_chunks(text))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) <= 7000 for chunk in chunks))
        self.assertEqual("".join(chunks), text)
        self.assertIn("Part 100 of 100", text)

    def test_user_example_has_readable_date_time_duration_and_status(self):
        self.assertEqual(format_schedule("acc5", "notebook", TIMING, status="pending"), EXPECTED)

    def test_timezone_and_cross_midnight_dates(self):
        result = format_schedule("acc5", "notebook", {**TIMING, "timezone": "Asia/Tehran"}, status="pending")
        self.assertIn("Time: 22:46–23:16 Asia/Tehran", result)
        result = format_schedule("acc5", "notebook", {**TIMING,
            "start_at": "2026-12-02T23:45:00+00:00", "stop_at": "2026-12-03T00:15:00+00:00"})
        self.assertIn("Date: 2 Dec 2026 → 3 Dec 2026", result)
        self.assertIn("Time: 23:45–00:15 UTC", result)
        self.assertIn("Duration: 30 minutes", result)

    def test_duration_uses_elapsed_time_across_daylight_saving_transition(self):
        result = format_schedule("acc5", "notebook", {**TIMING, "timezone": "America/New_York",
            "start_at": "2026-11-01T05:30:00+00:00", "stop_at": "2026-11-01T06:30:00+00:00"})
        self.assertIn("01:30 (UTC-04:00)–01:30 (UTC-05:00)", result)
        self.assertIn("Duration: 1 hour", result)

    def test_recurring_schedules_are_plain_language(self):
        cases = [
            ({"type": "interval", "every_hours": 6}, "Repeats: Every 6 hours"),
            ({"type": "interval", "every_minutes": 90}, "Repeats: Every 1 hour 30 minutes"),
            ({"type": "interval", "every_minutes": 0.5}, "Repeats: Every 30 seconds"),
            ({"type": "interval", "every_hours": 1, "tolerance_minutes": [-5, 10]}, "Repeats: Every 55 minutes to 1 hour 10 minutes"),
            ({"type": "daily", "at": "09:00"}, "Schedule: Every day at 09:00 UTC"),
            ({"type": "daily", "start_time": "22:00", "stop_time": "02:00"}, "Schedule: Every day, 22:00–02:00 UTC (ends next day)"),
            ({"type": "weekly", "days": ["monday", "friday"], "at": "09:00"}, "Schedule: Every Monday, Friday at 09:00 UTC"),
            ({"type": "weekly", "start_day": "monday", "stop_day": "tuesday", "start_time": "20:00", "stop_time": "02:00"}, "Schedule: Every Monday 20:00 → Tuesday 02:00 UTC"),
        ]
        for timing, expected in cases:
            with self.subTest(timing=timing):
                result = format_schedule("acc5", "notebook", timing, status="pending", next_run=START.isoformat())
                self.assertIn(expected, result)
                self.assertIn("Next: 2 Dec 2026, 19:16 UTC", result)
                self.assertNotIn('"type"', result)

    def test_readable_statuses_and_pause_reasons(self):
        for status, label in (("success", "Completed"), ("running", "Running"), ("missed", "Missed"),
                              ("completed_late", "Completed after cutoff"), ("discontinued", "Discontinued")):
            self.assertIn(f"Status: {label}", format_schedule("acc5", "notebook", TIMING, status=status))
        paused = format_schedule("acc5", "notebook", TIMING, status="pending", paused_reason="VPN failed.", error="VPN failed.")
        self.assertIn("Status: Paused — manual attention required", paused)
        self.assertEqual(paused.count("VPN failed."), 1)

    def test_corrupt_or_missing_definitions_fall_back_without_dumping_secrets(self):
        for timing in (None, [], {}, {"type": "unknown", "params": {"token": "DO-NOT-SEND"}},
                       {"type": "auto", "start_at": 123, "stop_at": []}):
            result = format_schedule("acc5", "notebook", timing, status="pending", next_run=START.isoformat())
            self.assertIn("Next: 2 Dec 2026, 19:16 UTC", result)
            self.assertIn("Schedule details unavailable.", result)
            self.assertNotIn("DO-NOT-SEND", result)


class SavedScheduleDisplayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.enterContext(AutoScheduleStore(self.root / "state.sqlite"))
        self.profile = Profile("acc5", self.root / "camoufox", settings={"secret": "DO-NOT-SEND"})
        self.workflow = Workflow("session", (Step("work", "vpnCheck", {"secret": "DO-NOT-SEND"}),))
        self.job = ScheduledJob("schedule.json", self.profile, "main", "notebook",
                                PlannedSession(ZoneInfo("UTC"), START, STOP, 30), self.workflow)
        self.state.sync(self.job, NOW)

    def test_saved_and_live_views_have_matching_readable_times_and_preserve_state(self):
        initialize(self.state)
        with self.state.connection:
            self.state.connection.execute("INSERT INTO telegram_schedule_definitions VALUES (?, ?, ?, ?)",
                                          (*self.job.key, json.dumps(TIMING)))
        before = self.state.path.read_bytes()
        for jobs in ([], [self.job]):
            for command in ("/schedules acc5", "/active_schedules acc5"):
                result = command_reply(command, jobs, self.state, now=NOW)
                self.assertIn(EXPECTED, result)
                self.assertNotIn('"start_at"', result)
                self.assertNotIn(".000000", result)
                self.assertNotIn("DO-NOT-SEND", result)
        self.assertEqual(self.state.path.read_bytes(), before)

    def test_saved_auto_plan_supplies_times_even_without_telegram_definitions(self):
        activity = DailyActivity(ZoneInfo("UTC"), (30, 30), START.time(), STOP.time())
        requirements = [replace(self.job, source=str(self.root / "auto.json"), recurrence=activity)]
        plan = self.state.ensure_day(requirements, NOW)
        self.assertFalse(self.state.connection.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_schedule_definitions'").fetchone())
        before = self.state.path.read_bytes()
        for jobs in ([], planned_jobs(plan)):
            result = command_reply("/schedules acc5", jobs, self.state, now=NOW)
            self.assertIn(EXPECTED, result)
            self.assertNotIn("DO-NOT-SEND", result)
        self.assertEqual(self.state.path.read_bytes(), before)

    def test_bad_saved_json_does_not_break_the_reply_or_expose_its_contents(self):
        initialize(self.state)
        with self.state.connection:
            self.state.connection.execute("INSERT INTO telegram_schedule_definitions VALUES (?, ?, ?, ?)",
                                          (*self.job.key, '{"secret":"DO-NOT-SEND"'))
        result = command_reply("/schedules acc5", [], self.state, now=NOW)
        self.assertIn("Next: 2 Dec 2026, 19:16 UTC", result)
        self.assertIn("Schedule details unavailable.", result)
        self.assertNotIn("DO-NOT-SEND", result)
