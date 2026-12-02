from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import tempfile
import unittest

from zepuppeteer.deadlines import parse_stop_at_time, resolve_stop_at_time
from zepuppeteer.models import Profile
from zepuppeteer.schedule_config import load_schedule
from zepuppeteer.scheduler import ScheduleStore


UTC = timezone.utc


class StopTimeTests(unittest.TestCase):
    def test_cutoff_is_anchored_to_original_occurrence_across_midnight(self):
        anchor = datetime(2026, 11, 28, 10, 40, tzinfo=UTC)
        self.assertEqual(resolve_stop_at_time("11:40", anchor), anchor + timedelta(hours=1))
        overnight = datetime(2026, 11, 28, 23, tzinfo=UTC)
        self.assertEqual(resolve_stop_at_time("01:00", overnight), overnight + timedelta(hours=2))

    def test_schedule_timezone_and_absolute_offset_are_respected(self):
        anchor = datetime(2026, 11, 29, 7, tzinfo=UTC)
        expected = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
        self.assertEqual(resolve_stop_at_time("11:40", anchor, "Asia/Tehran"), expected)
        self.assertEqual(resolve_stop_at_time("2026-11-29T11:40:00+03:30", anchor), expected)
        self.assertEqual(resolve_stop_at_time("2026-11-29T08:10:00Z", anchor), expected)

    def test_invalid_clock_values_are_rejected(self):
        for value in (None, True, 60, "", "1:00", "25:00", "11:60", "2026-11-29T11:40:00"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "stop_at_time"):
                parse_stop_at_time(value)

    def test_original_occurrence_survives_database_reopen_and_late_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "runs.sqlite"
            profile = Profile("acc-5", Path(temporary) / "profile")
            schedule = Path(temporary) / "schedule.json"
            schedule.write_text(json.dumps({"schemes": {"main": {"tasks": {"session": {
                "workflow": "colab_driver_session", "type": "daily", "start_time": "10:40", "stop_time": "11:40"}}}},
                "profiles": {"acc-5": {"scheme": "main"}}}))
            job = load_schedule(schedule, [profile])[0]
            start = datetime(2026, 11, 28, 10, 40, tzinfo=UTC)
            with ScheduleStore(database) as state:
                state.sync(job, start)
                state.start(job, start + timedelta(minutes=5))
                original = state.entry(job)["occurrence_at"]
                run_id = state.entry(job)["run_id"]
            with ScheduleStore(database) as state:
                state.recover()
                state.start(job, start + timedelta(days=1))
                row = state.entry(job)
                self.assertEqual(row["occurrence_at"], original)
                self.assertEqual(row["run_id"], run_id)
                cutoff = resolve_stop_at_time("11:40", datetime.fromisoformat(row["occurrence_at"]))
                self.assertEqual(cutoff, start + timedelta(hours=1))
