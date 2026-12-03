import asyncio
from contextlib import asynccontextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from itertools import product
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.cli import main
from zepuppeteer.models import NeedsAttention, Profile, Step, TaskResult, Workflow
from zepuppeteer.runner import run_workflow
from zepuppeteer.schedule_config import Recurrence, load_schedule
from zepuppeteer.scheduler import ScheduleStore, run_scheduler, schedule_plan, scheduler_lock
from zepuppeteer.state import read_history
from zepuppeteer.workflows import resolve_tasks


UTC = timezone.utc
NOW = datetime(2026, 11, 26, 10, tzinfo=UTC)


class RecurrenceTests(unittest.TestCase):
    def test_colab_driver_session_example_loads_the_ordered_workflow(self):
        jobs = load_schedule("examples/colab_driver_session_schedule.json", [Profile("acc-5", Path("unused"))])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].recurrence.type, "daily")
        self.assertEqual([step.task for step in jobs[0].workflow.steps], [
            "colab_driver.start_runtime", "colab_driver.runtime_keep_alive", "colab_driver.stop_runtime",
        ])

    def test_daily_first_activation_and_subsequent_run(self):
        schedule = Recurrence("daily", ZoneInfo("UTC"), time(9))
        self.assertEqual(schedule.next_run(NOW, initial=True), NOW.replace(hour=9))
        self.assertEqual(schedule.next_run(NOW), (NOW + timedelta(days=1)).replace(hour=9))
        before = NOW.replace(hour=8)
        self.assertEqual(schedule.next_run(before, initial=True), NOW.replace(hour=9))
        self.assertEqual(schedule.next_run(before), NOW.replace(hour=9))

    def test_weekly_multiple_days_and_timezone(self):
        schedule = Recurrence("weekly", ZoneInfo("Asia/Tehran"), time(12), (0, 3))
        self.assertEqual(schedule.next_run(NOW, initial=True), NOW.replace(hour=8, minute=30))
        self.assertEqual(schedule.next_run(NOW), datetime(2026, 11, 30, 8, 30, tzinfo=UTC))
        # First activation on Friday waits for Monday instead of replaying Thursday.
        self.assertEqual(schedule.next_run(NOW + timedelta(days=1), initial=True),
                         datetime(2026, 11, 30, 8, 30, tzinfo=UTC))

    def test_interval_uses_elapsed_time(self):
        schedule = Recurrence("interval", ZoneInfo("Europe/London"), every_hours=1.5)
        self.assertEqual(schedule.next_run(NOW, initial=True), NOW)
        self.assertEqual(schedule.next_run(NOW), NOW + timedelta(minutes=90))

    def test_interval_tolerance_samples_offsets_and_first_activation_is_immediate(self):
        schedule = Recurrence("interval", ZoneInfo("UTC"), every_hours=6, tolerance_hours=(-0.5, 0.5))
        with patch("zepuppeteer.schedule_config.random.uniform", side_effect=[-0.5, 0.5, 0]) as uniform:
            self.assertEqual(schedule.next_run(NOW, initial=True), NOW)
            uniform.assert_not_called()
            for hours in (5.5, 6.5, 6):
                self.assertEqual(schedule.next_run(NOW), NOW + timedelta(hours=hours))
            self.assertEqual(uniform.call_count, 3)
            uniform.assert_called_with(-0.5, 0.5)

    def test_interval_without_tolerance_keeps_fixed_timing(self):
        schedule = Recurrence("interval", ZoneInfo("UTC"), every_hours=6)
        with patch("zepuppeteer.schedule_config.random.uniform") as uniform:
            self.assertEqual(schedule.next_run(NOW), NOW + timedelta(hours=6))
            uniform.assert_not_called()
        self.assertNotIn("tolerance_hours", schedule.as_dict())
        self.assertEqual(schedule.as_dict(), {"type": "interval", "timezone": "UTC", "every_hours": 6})

    def test_dst_gap_moves_time_forward(self):
        schedule = Recurrence("daily", ZoneInfo("America/New_York"), time(2, 30))
        before = datetime(2026, 3, 8, 5, tzinfo=UTC)
        self.assertEqual(schedule.next_run(before), datetime(2026, 3, 8, 7, 30, tzinfo=UTC))
        self.assertEqual(schedule.next_run(datetime(2026, 3, 8, 8, tzinfo=UTC)),
                         datetime(2026, 3, 9, 6, 30, tzinfo=UTC))

    def test_dst_fold_runs_only_first_occurrence(self):
        schedule = Recurrence("daily", ZoneInfo("America/New_York"), time(1, 30))
        self.assertEqual(schedule.next_run(datetime(2026, 11, 1, 4, tzinfo=UTC)),
                         datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
        self.assertEqual(schedule.next_run(datetime(2026, 11, 1, 5, 31, tzinfo=UTC)),
                         datetime(2026, 11, 2, 6, 30, tzinfo=UTC))


class ScheduleFixture:
    def setUp(self):
        self.enterContext(patch("zepuppeteer.camoufox_browser._options", side_effect=lambda **options: options))
        self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        self.telegram = AsyncMock(return_value=True)
        telegram_patch = patch("zepuppeteer.scheduler.notify_scheduler_event", self.telegram)
        telegram_patch.start()
        self.addCleanup(telegram_patch.stop)
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-scheduler-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "schedules" / "schedule.json"
        self.path.parent.mkdir()
        self.database = self.root / "data" / "runs.sqlite"
        self.profiles = [Profile(name, self.root / "profiles" / name / "src", settings={"execution": {"min_profile_interval_seconds": 0, "min_platform_interval_seconds": 0, "require_vpn": False}}) for name in ("one", "two")]
        for profile in self.profiles:
            profile.user_data_dir.mkdir(parents=True)
        self.data = {
            "schemes": {"standard": {"tasks": {
                "notebook": {"task": "kaggle.open_notebook", "type": "interval", "every_hours": 6}
            }}},
            "profiles": {"one": {"scheme": "standard"}, "two": {"scheme": "standard"}},
        }

    def load(self):
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        return load_schedule(self.path, self.profiles)


class ScheduleConfigTests(ScheduleFixture, unittest.TestCase):
    def test_telegram_settings_defaults_and_notification_changes_preserve_timers(self):
        job = self.load()[0]
        self.assertTrue(job.telegram_updates.task_errors)
        self.assertFalse(job.telegram_updates.task_start)
        self.assertFalse(job.telegram_updates.Task_finish)
        self.data["telegram_updates"] = {"task_errors": False, "task_start": True, "Task_finish": True}
        updated = self.load()[0]
        self.assertFalse(updated.telegram_updates.task_errors)
        self.assertTrue(updated.telegram_updates.task_start)
        self.assertTrue(updated.telegram_updates.Task_finish)
        self.assertEqual(job.fingerprint, updated.fingerprint)
        self.data["telegram_updates"] = {"task_start": True}
        self.assertTrue(self.load()[0].telegram_updates.task_errors)

    def test_invalid_telegram_settings_are_rejected(self):
        for options in (None, [], True, {"task_errors": "true"}, {"task_start": 1},
                        {"Task_finish": None}, {"task_finish": True}, {"unknown": False}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.data["telegram_updates"] = options
                self.load()

    def test_minute_intervals_and_mixed_tolerance_units(self):
        cases = [
            ({"every_minutes": 30}, None, 30),
            ({"every_minutes": 1.5}, None, 1.5),
            ({"every_minutes": 30, "tolerance_minutes": [-5, 5]}, 5, 35),
            ({"every_hours": 1, "tolerance_minutes": [-5, 5]}, -5, 55),
            ({"every_minutes": 60, "tolerance_hours": [-0.5, 0.5]}, 0.5, 90),
        ]
        for fields, sample, expected_minutes in cases:
            with self.subTest(fields=fields):
                self.data["schemes"]["standard"]["tasks"]["notebook"] = {
                    "task": "kaggle.open_notebook", "type": "interval", **fields}
                recurrence = self.load()[0].recurrence
                with patch("zepuppeteer.schedule_config.random.uniform", return_value=sample) as uniform:
                    self.assertEqual(recurrence.next_run(NOW, initial=True), NOW)
                    uniform.assert_not_called()
                    self.assertEqual(recurrence.next_run(NOW), NOW + timedelta(minutes=expected_minutes))
                    if sample is None:
                        uniform.assert_not_called()
                    else:
                        uniform.assert_called_once()
                self.assertEqual(recurrence.as_dict(), {"type": "interval", "timezone": "UTC", **fields})

    def test_invalid_minute_values_and_conflicting_units_are_rejected(self):
        cases = [
            ({}, "exactly one"),
            ({"every_hours": 1, "every_minutes": 60}, "exactly one"),
            ({"every_minutes": 0}, "positive"),
            ({"every_minutes": -1}, "positive"),
            ({"every_minutes": True}, "positive"),
            ({"every_minutes": "30"}, "positive"),
            ({"every_minutes": None}, "positive"),
            ({"every_minutes": 1e100}, "too large"),
            ({"every_minutes": 1e-20}, "too small"),
            ({"every_minutes": 30, "tolerance_hours": [0, 1], "tolerance_minutes": [0, 1]}, "only one"),
            ({"every_minutes": 30, "tolerance_minutes": [-30, 0]}, "positive"),
            ({"every_hours": 1, "tolerance_minutes": [-60, 0]}, "positive"),
            ({"every_minutes": 30, "tolerance_hours": [-0.5, 0]}, "positive"),
            ({"every_minutes": 30, "tolerance_minutes": [5, -5]}, "minimum must not exceed"),
            ({"every_minutes": 30, "tolerance_minutes": [False, 1]}, "two-number range"),
            ({"every_minutes": 30, "tolerance_minutes": None}, "two-number range"),
            ({"every_minutes": 30, "tolerance_minutes": [0, 1e100]}, "too large"),
        ]
        for fields, message in cases:
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, message):
                self.data["schemes"]["standard"]["tasks"]["notebook"] = {
                    "task": "kaggle.open_notebook", "type": "interval", **fields}
                self.load()

    def test_profile_overrides_can_switch_between_hour_and_minute_units(self):
        hour_fields = {"every_hours": 6, "tolerance_hours": [-0.5, 0.5]}
        minute_fields = {"every_minutes": 30, "tolerance_minutes": [-5, 5]}
        for base, override in ((hour_fields, minute_fields), (minute_fields, hour_fields)):
            with self.subTest(base=base):
                self.data["schemes"]["standard"]["tasks"]["notebook"] = {
                    "task": "kaggle.open_notebook", "type": "interval", **base}
                self.data["profiles"]["two"]["overrides"] = {"notebook": override}
                first, second = self.load()
                self.assertEqual(first.recurrence.as_dict(), {"type": "interval", "timezone": "UTC", **base})
                self.assertEqual(second.recurrence.as_dict(), {"type": "interval", "timezone": "UTC", **override})
                self.assertNotEqual(first.fingerprint, second.fingerprint)

    def test_explicit_conflicting_override_units_are_rejected(self):
        for override in ({"every_hours": 1, "every_minutes": 60},
                         {"tolerance_hours": [0, 1], "tolerance_minutes": [0, 1]}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "one"):
                self.data["profiles"]["two"]["overrides"] = {"notebook": override}
                self.load()

    def test_changing_minute_interval_to_daily_clears_inherited_timing(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"] = {
            "task": "kaggle.open_notebook", "type": "interval",
            "every_minutes": 30, "tolerance_minutes": [-5, 5]}
        self.data["profiles"]["two"]["overrides"] = {"notebook": {"type": "daily", "at": "09:00"}}
        _, second = self.load()
        self.assertEqual(second.recurrence.as_dict(), {"type": "daily", "timezone": "UTC", "at": "09:00"})

    def test_calendar_tasks_reject_minute_fields(self):
        for kind in ("daily", "weekly"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "incompatible.*every_minutes"):
                definition = {"type": kind, "at": "09:00", "every_minutes": 30, "tolerance_minutes": [-5, 5]}
                if kind == "weekly":
                    definition["days"] = ["monday"]
                self.data["schemes"]["standard"]["tasks"]["notebook"] = definition
                self.load()

    def test_multiple_schemes_overrides_and_disabled_assignments(self):
        self.data["timezone"] = "Asia/Tehran"
        self.data["schemes"]["light"] = {"timezone": "Europe/London", "tasks": {
            "colab_driver.start_runtime": {"type": "daily", "at": "09:00", "timeout_seconds": 900}}}
        self.profiles += [Profile("three", self.root / "three"), Profile("four", self.root / "four", enabled=False)]
        self.data["profiles"].update({"three": {"scheme": "light"}, "four": {"scheme": "light"}})
        self.data["profiles"]["two"]["overrides"] = {"notebook": {"every_hours": 12, "params": {"key": "value"}}}
        jobs = self.load()
        self.assertEqual([job.profile.name for job in jobs], ["one", "two", "three"])
        self.assertEqual([job.recurrence.zone.key for job in jobs], ["Asia/Tehran", "Asia/Tehran", "Europe/London"])
        self.assertEqual(jobs[1].recurrence.every_hours, 12)
        self.assertEqual(jobs[1].workflow.steps[0].params, {"key": "value"})
        self.assertEqual(jobs[2].workflow.steps[0].timeout_seconds, 900)
        self.data["profiles"]["one"]["enabled"] = False
        self.data["profiles"]["two"]["overrides"]["notebook"] = {"enabled": False}
        self.assertEqual([job.profile.name for job in self.load()], ["three"])

    def test_override_can_change_recurrence_type_and_preserves_other_fields(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        self.data["profiles"]["two"]["overrides"] = {"notebook": {"type": "daily", "at": "18:00"}}
        first, second = self.load()
        self.assertEqual(first.recurrence.type, "interval")
        self.assertEqual(second.recurrence.type, "daily")
        self.assertIsNone(second.recurrence.every_hours)
        self.assertIsNone(second.recurrence.tolerance_hours)
        self.assertEqual(second.workflow.steps[0].task, "kaggle.open_notebook")

    def test_tolerance_can_be_overridden_or_disabled_per_profile(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        self.data["profiles"]["two"]["overrides"] = {"notebook": {"tolerance_hours": [0, 1]}}
        first, second = self.load()
        self.assertEqual(first.recurrence.tolerance_hours, (-0.5, 0.5))
        self.assertEqual(second.recurrence.tolerance_hours, (0, 1))
        self.assertEqual(second.recurrence.as_dict()["tolerance_hours"], [0, 1])
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        self.data["profiles"]["two"]["overrides"]["notebook"]["tolerance_hours"] = [0, 0]
        _, second = self.load()
        self.assertEqual(second.recurrence.next_run(NOW), NOW + timedelta(hours=6))

    def test_tolerance_also_applies_to_scheduled_workflows(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"] = {
            "workflow": "kaggle", "type": "interval", "every_hours": 6, "tolerance_hours": [-0.5, 0.5]}
        job = self.load()[0]
        self.assertEqual(job.workflow.name, "kaggle")
        self.assertEqual(job.recurrence.tolerance_hours, (-0.5, 0.5))

    def test_invalid_tolerance_ranges_are_rejected(self):
        valid = deepcopy(self.data)
        for value, message in [
            (None, "two-number range"), (1, "two-number range"),
            ([], "two-number range"), ([0], "two-number range"), ([0, 1, 2], "two-number range"),
            ([False, 1], "two-number range"), (["0", 1], "two-number range"),
            ([1, -1], "minimum must not exceed"),
            ([-6, 0], "positive"), ([-7, -6.5], "positive"),
            ([-5.999999999999999, 0], "too small"),
            ([0, 1e100], "too large"), ([0, 10 ** 400], "finite"),
            ([0, float("inf")], "Cannot read JSON"), ([float("nan"), 0], "Cannot read JSON"),
        ]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                self.data = deepcopy(valid)
                self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = value
                self.load()

    def test_daily_and_weekly_tasks_reject_tolerance(self):
        for kind in ("daily", "weekly"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "incompatible.*tolerance_hours"):
                definition = {"type": kind, "at": "09:00", "tolerance_hours": [-0.5, 0.5]}
                if kind == "weekly":
                    definition["days"] = ["monday"]
                self.data["schemes"]["standard"]["tasks"]["notebook"] = definition
                self.load()

    def test_workflow_reference_preserves_dependencies_and_retry_policy(self):
        self.data["schemes"]["standard"]["tasks"]["pipeline"] = {
            "workflow": "demo", "type": "weekly", "start_day": "MONDAY", "stop_day": "friday",
            "start_time": "12:00", "stop_time": "17:00"}
        jobs = self.load()
        pipeline = next(job for job in jobs if job.id == "pipeline")
        self.assertEqual(pipeline.recurrence.days, (0,))
        self.assertEqual(pipeline.recurrence.stop_day, 4)
        self.assertEqual(pipeline.workflow.steps[1].input_from, "demo.fill_form")

    def test_workflow_params_merge_defaults_and_profile_overrides(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"] = {
            "workflow": "colab_driver_session", "type": "daily", "start_time": "09:00", "stop_time": "11:40",
            "params": {"keep_alive_every_minutes": [8, 15],
                       "task_number": 2}}
        self.data["profiles"]["two"]["overrides"] = {
            "notebook": {"stop_time": "14:00", "params": {"task_number": "random"}}}
        first, second = self.load()
        self.assertEqual(first.workflow.steps[1].params,
                         {"every_minutes": [8, 15], "task_number": 2})
        self.assertEqual(second.workflow.steps[1].params,
                         {"every_minutes": [8, 15], "task_number": "random"})
        self.assertEqual(second.workflow.steps[1].input_from, "start")
        self.assertEqual(second.workflow.steps[2].input_from, "keep_alive")
        self.assertEqual(first.workflow.steps[1].timeout_seconds, 691200)
        self.assertEqual(second.workflow.steps[1].timeout_seconds, 691200)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        # A fresh load without parameters still uses the original TOML defaults.
        self.data["schemes"]["standard"]["tasks"]["notebook"].pop("params")
        self.assertEqual(self.load()[0].workflow.steps[1].params,
                         {"every_minutes": [15, 15], "task_number": "random"})

    def test_workflow_params_reject_unknown_names_and_invalid_types(self):
        definition = {"workflow": "colab_driver_session", "type": "daily", "start_time": "09:00", "stop_time": "11:40"}
        for params, message in [(None, "JSON object"), ([], "JSON object"),
                                ({"missing": 60}, "Unknown workflow parameters"),
                                ({"keep_alive_for_minutes": 60}, "Unknown workflow parameters"),
                                ({"stop_at_time": True}, "Unknown workflow parameters"),
                                ({"stop_at_time": "25:00"}, "Unknown workflow parameters"),
                                ({"stop_at_time": "2026-11-29T11:40:00"}, "Unknown workflow parameters"),
                                ({"keep_alive_every_minutes": "10"}, "default's type"),
                                ({"keep_alive_every_minutes": 10}, "default's type"),
                                ({"keep_alive_tolerance_minutes": [0, 1]}, "Unknown workflow parameters"),
                                ({"task_number": 6}, "must be one of"),
                                ({"task_number": True}, "must be one of")]:
            for profile_override in (False, True):
                with self.subTest(params=params, profile_override=profile_override):
                    self.data["schemes"]["standard"]["tasks"]["notebook"] = dict(definition)
                    self.data["profiles"]["two"].pop("overrides", None)
                    target = self.data["schemes"]["standard"]["tasks"]["notebook"]
                    if profile_override:
                        target = {}
                        self.data["profiles"]["two"]["overrides"] = {"notebook": target}
                    target["params"] = params
                    with self.assertRaisesRegex(ValueError, message):
                        self.load()

    def test_workflow_profile_params_preserve_other_scheme_parameters(self):
        workflow_path = self.root / "parameterized.toml"
        workflow_path.write_text('[parameters]\nfirst="default"\nsecond=1\n'
                                 '[[steps]]\ntask="demo.fill_form"\n'
                                 '[steps.params]\na={parameter="first"}\nb={parameter="second"}\n')
        self.data["schemes"]["standard"]["tasks"]["notebook"] = {
            "workflow": str(workflow_path), "type": "daily", "start_time": "09:00", "stop_time": "11:00",
            "params": {"first": "scheme", "second": 2}}
        self.data["profiles"]["two"]["overrides"] = {
            "notebook": {"params": {"second": 3}}}
        first, second = self.load()
        self.assertEqual(first.workflow.steps[0].params, {"a": "scheme", "b": 2})
        self.assertEqual(second.workflow.steps[0].params, {"a": "scheme", "b": 3})

    def test_invalid_task_fields_are_rejected(self):
        valid = deepcopy(self.data)
        cases = [
            ({"type": "cron"}, "type must"),
            ({"every_hours": 0}, "positive"),
            ({"every_hours": True}, "positive"),
            ({"every_hours": 1e100}, "too large"),
            ({"enabled": "no"}, "boolean"),
            ({"every_hour": 2}, "Unknown"),
            ({"at": "09:00"}, "incompatible"),
            ({"task": "../escape"}, "dotted Python"),
            ({"params": []}, "params"),
            ({"retries": 1}, "retry_safe"),
            ({"timeout_seconds": -1}, "positive"),
            ({"workflow": "demo"}, "workflow TOML"),
        ]
        for update, message in cases:
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, message):
                self.data = deepcopy(valid)
                self.data["schemes"]["standard"]["tasks"]["notebook"].update(update)
                self.load()
        for definition, message in [
            ({"type": "daily", "at": "9:00"}, "HH:MM"),
            ({"type": "daily", "at": "25:00"}, "invalid clock"),
            ({"type": "weekly", "at": "09:00", "days": []}, "weekday"),
            ({"type": "weekly", "at": "09:00", "days": ["mon"]}, "weekday"),
        ]:
            with self.subTest(definition=definition), self.assertRaisesRegex(ValueError, message):
                self.data = deepcopy(valid)
                self.data["schemes"]["standard"]["tasks"]["notebook"] = definition
                self.load()

    def test_unknown_profiles_schemes_and_overrides_are_rejected(self):
        valid = deepcopy(self.data)
        for changes, message in [
            ({"three": {"scheme": "standard"}}, "Unknown scheduled profiles"),
            ({"one": {"scheme": "missing"}}, "Unknown scheme"),
            ({"one": {"scheme": "standard", "overrides": {"typo": {"enabled": False}}}}, "Unknown task overrides"),
        ]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                self.data = deepcopy(valid)
                self.data["profiles"].update(changes)
                self.load()

    def test_invalid_json_and_timezones_fail_clearly(self):
        for source, message in [('{"schemes":{},"schemes":{}}', "Duplicate JSON key"),
                                ('{"schemes":', "Cannot read JSON"), ('[]', "JSON object")]:
            self.path.write_text(source)
            with self.assertRaisesRegex(ValueError, message):
                load_schedule(self.path, self.profiles)
        self.data["timezone"] = "Not/AZone"
        with self.assertRaisesRegex(ValueError, "Unknown timezone"):
            self.load()

    def test_versioned_example_is_valid(self):
        profiles = [Profile(f"account-{number}", self.root / str(number)) for number in (1, 2, 3)]
        jobs = load_schedule("examples/schedule.json", profiles)
        self.assertEqual(len(jobs), 6)
        for job in jobs:
            self.assertTrue(resolve_tasks(job.workflow))


class SchedulerTests(ScheduleFixture, unittest.IsolatedAsyncioTestCase):
    async def test_telegram_event_switches_control_success_and_failure_messages(self):
        for index, (errors, start, finish, success) in enumerate(product((False, True), repeat=4)):
            with self.subTest(errors=errors, start=start, finish=finish, success=success):
                self.data["telegram_updates"] = {"task_errors": errors, "task_start": start, "Task_finish": finish}
                job = self.load()[0]
                execute = AsyncMock(return_value={"success": success, "error": "" if success else "MFA required"})
                self.telegram.reset_mock()
                with ScheduleStore(self.root / f"events-{index}.sqlite") as state:
                    await self.scan(state, execute, jobs=[job])
                    plan = schedule_plan([job], state.path, now=NOW)
                    self.assertEqual(plan[0]["telegram_updates"], self.data["telegram_updates"])
                expected = (["task_start"] if start else [])
                if errors and not success:
                    expected.append("task_errors")
                if finish:
                    expected.append("Task_finish")
                self.assertEqual([call.args[2] for call in self.telegram.await_args_list], expected)
                for call in self.telegram.await_args_list:
                    self.assertEqual(call.args[:2], (job.profile, job.id))
                    if call.args[2] != "task_start":
                        self.assertIs(call.kwargs["success"], success)
                        self.assertEqual(call.kwargs["error"], "" if success else "MFA required")

    async def test_suspended_scans_do_not_repeat_telegram_errors(self):
        job = self.jobs[0]
        current, scans = NOW, 0
        execute = AsyncMock(return_value={"success": False, "error": "Needs login"})
        async def tick(_):
            nonlocal current, scans
            scans += 1
            if scans == 2:
                raise asyncio.CancelledError
            current += timedelta(days=1)
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with patch("zepuppeteer.scheduler.asyncio.sleep", side_effect=tick):
                with self.assertRaises(asyncio.CancelledError):
                    await run_scheduler([job], execute, state, clock=lambda: current)
            execute.assert_awaited_once()
            self.telegram.assert_awaited_once_with(job.profile, job.id, "task_errors", success=False, error="Needs login")
            self.assertEqual(state.entry(job)["status"], "suspended")

    async def scan(self, state, execute, now=NOW, jobs=None):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return await run_scheduler(jobs or self.jobs, execute, state, once=True, clock=lambda: now)

    async def asyncSetUp(self):
        self.jobs = self.load()
        self.execute = AsyncMock(return_value=SimpleNamespace(status="success", run_id="run-1"))

    async def test_minute_timing_persists_from_completion_and_resamples_next_attempt(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"] = {
            "task": "kaggle.open_notebook", "type": "interval",
            "every_minutes": 30, "tolerance_minutes": [-5, 5]}
        job = self.load()[0]
        current = NOW
        async def execute(job):
            nonlocal current
            current += timedelta(minutes=2)
            return SimpleNamespace(status="success", run_id="done")
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()):
            with patch("zepuppeteer.schedule_config.random.uniform", return_value=5) as uniform:
                await run_scheduler([job], execute, state, once=True, clock=lambda: current)
            uniform.assert_called_once_with(-5, 5)
            self.assertEqual(datetime.fromisoformat(state.entry(job)["next_run_at"]), NOW + timedelta(minutes=37))
        with ScheduleStore(self.database) as state:
            with patch("zepuppeteer.schedule_config.random.uniform", side_effect=AssertionError("Unexpected redraw")):
                await self.scan(state, self.execute, NOW + timedelta(minutes=10), jobs=[job])
                plan = schedule_plan([job], self.database, now=NOW + timedelta(minutes=10))
            self.execute.assert_not_awaited()
            self.assertEqual(plan[0]["schedule"]["every_minutes"], 30)
            self.assertEqual(plan[0]["schedule"]["tolerance_minutes"], [-5, 5])
            self.assertEqual(datetime.fromisoformat(plan[0]["next_run_at"]), NOW + timedelta(minutes=37))
            with patch("zepuppeteer.schedule_config.random.uniform", return_value=-5) as uniform:
                await self.scan(state, self.execute, NOW + timedelta(minutes=37), jobs=[job])
            uniform.assert_called_once_with(-5, 5)
            self.execute.assert_awaited_once_with(job)
            self.assertEqual(datetime.fromisoformat(state.entry(job)["next_run_at"]), NOW + timedelta(minutes=62))

    async def test_restart_preserves_due_times_and_does_not_repeat_completed_jobs(self):
        with ScheduleStore(self.database) as state:
            self.assertEqual(await self.scan(state, self.execute), 0)
            self.assertEqual(self.execute.await_count, 2)
            for job in self.jobs:
                row = state.entry(job)
                self.assertEqual(datetime.fromisoformat(row["next_run_at"]), NOW + timedelta(hours=6))
                self.assertEqual(datetime.fromisoformat(row["last_success_at"]), NOW)
                self.assertEqual(row["run_id"], "run-1")
        self.execute.reset_mock()
        with ScheduleStore(self.database) as state:
            await self.scan(state, self.execute, NOW + timedelta(hours=1))
            self.execute.assert_not_awaited()
            await self.scan(state, self.execute, NOW + timedelta(days=10))
            self.assertEqual(self.execute.await_count, 2)
            self.assertEqual(datetime.fromisoformat(state.entry(self.jobs[0])["next_run_at"]),
                             NOW + timedelta(days=10, hours=6))

    async def test_interval_starts_from_completion_and_jobs_are_sequential(self):
        current = NOW
        seen = []
        async def execute(job):
            nonlocal current
            seen.append(job.profile.name)
            current += timedelta(hours=1)
            return SimpleNamespace(status="success", run_id="done")
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()):
            await run_scheduler(self.jobs, execute, state, once=True, clock=lambda: current)
            self.assertEqual(seen, ["one", "two"])
            self.assertEqual(datetime.fromisoformat(state.entry(self.jobs[0])["next_run_at"]),
                             NOW + timedelta(hours=7))
            self.assertEqual(datetime.fromisoformat(state.entry(self.jobs[1])["next_run_at"]),
                             NOW + timedelta(hours=8))

    async def test_tolerance_is_sampled_once_and_anchored_to_completion(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        jobs = self.load()
        current = NOW
        async def execute(job):
            nonlocal current
            current += timedelta(hours=1)
            return SimpleNamespace(status="success", run_id="done")
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()):
            with patch("zepuppeteer.schedule_config.random.uniform", side_effect=[-0.5, 0.5]) as uniform:
                await run_scheduler(jobs, execute, state, once=True, clock=lambda: current)
            self.assertEqual(uniform.call_count, 2)
            self.assertEqual(datetime.fromisoformat(state.entry(jobs[0])["next_run_at"]),
                             NOW + timedelta(hours=6.5))
            self.assertEqual(datetime.fromisoformat(state.entry(jobs[1])["next_run_at"]),
                             NOW + timedelta(hours=8.5))
        # Reading or restarting must not redraw either persisted tolerance.
        with patch("zepuppeteer.schedule_config.random.uniform", side_effect=AssertionError("Unexpected redraw")):
            plan = schedule_plan(jobs, self.database, now=current)
            self.assertEqual(datetime.fromisoformat(plan[0]["next_run_at"]), NOW + timedelta(hours=6.5))
            with ScheduleStore(self.database) as state:
                await self.scan(state, self.execute, now=current, jobs=jobs)
            self.execute.assert_not_awaited()

    async def test_interrupted_tolerance_claim_keeps_its_chosen_time(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        job = self.load()[0]
        with ScheduleStore(self.database) as state:
            state.sync(job, NOW)
            with patch("zepuppeteer.schedule_config.random.uniform", return_value=0.5) as uniform:
                state.start(job, NOW)
                uniform.assert_called_once()
        with ScheduleStore(self.database) as state:
            with patch("zepuppeteer.schedule_config.random.uniform", side_effect=AssertionError("Unexpected redraw")):
                await self.scan(state, self.execute, NOW + timedelta(hours=6), jobs=[job])
            self.execute.assert_awaited_once_with(job)
            row = state.entry(job)
            self.assertEqual(row["status"], "success")
            self.assertEqual(datetime.fromisoformat(row["next_run_at"]), NOW + timedelta(hours=12.5))

    async def test_failed_and_cancelled_attempts_keep_the_sampled_tolerance(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        jobs = self.load()
        self.execute.side_effect = [RuntimeError("website down"), asyncio.CancelledError]
        with ScheduleStore(self.database) as state:
            with patch("zepuppeteer.schedule_config.random.uniform", side_effect=[-0.5, 0.5]) as uniform:
                with self.assertRaises(asyncio.CancelledError):
                    await self.scan(state, self.execute, jobs=jobs)
            self.assertEqual(uniform.call_count, 2)
            self.assertEqual(state.entry(jobs[0])["status"], "suspended")
            self.assertEqual(state.entry(jobs[1])["status"], "cancelled")
            self.assertEqual(datetime.fromisoformat(state.entry(jobs[0])["next_run_at"]),
                             NOW + timedelta(hours=5.5))
            self.assertEqual(datetime.fromisoformat(state.entry(jobs[1])["next_run_at"]),
                             NOW + timedelta(hours=6.5))

    async def test_fresh_tolerance_preview_does_not_sample_or_create_state(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"]["tolerance_hours"] = [-0.5, 0.5]
        jobs = self.load()
        with patch("zepuppeteer.schedule_config.random.uniform", side_effect=AssertionError("Unexpected sample")):
            plan = schedule_plan(jobs, self.database, now=NOW)
        self.assertEqual(plan[0]["schedule"]["tolerance_hours"], [-0.5, 0.5])
        self.assertEqual(datetime.fromisoformat(plan[0]["next_run_at"]), NOW)
        self.assertFalse(self.database.parent.exists())

    async def test_failure_keeps_last_success_and_continues_other_profile(self):
        with ScheduleStore(self.database) as state:
            await self.scan(state, self.execute)
            self.execute.side_effect = [RuntimeError("website down"), SimpleNamespace(status="failed", run_id="bad")]
            self.assertEqual(await self.scan(state, self.execute, NOW + timedelta(hours=6)), 2)
            first, second = [state.entry(job) for job in self.jobs]
            self.assertIn("website down", first["error"])
            self.assertEqual(second["run_id"], "bad")
            self.assertEqual(first["status"], "suspended")
            self.assertEqual(datetime.fromisoformat(first["last_success_at"]), NOW)
            self.assertEqual(datetime.fromisoformat(first["next_run_at"]), NOW + timedelta(hours=12))

    async def test_changed_definition_resets_only_its_due_time(self):
        with ScheduleStore(self.database) as state:
            await self.scan(state, self.execute)
            self.data["profiles"]["two"]["overrides"] = {"notebook": {"every_hours": 12}}
            updated = self.load()
            self.execute.reset_mock()
            await self.scan(state, self.execute, NOW + timedelta(hours=1), jobs=updated)
            self.execute.assert_awaited_once_with(updated[1])

    async def test_failure_suspends_task_aliases_for_one_profile_until_restart(self):
        tasks = self.data["schemes"]["standard"]["tasks"]
        tasks["independent"] = {"task": "colab_driver.start_runtime", "type": "interval", "every_hours": 6}
        tasks["alias"] = {"task": "kaggle.open_notebook", "type": "interval", "every_hours": 6}
        jobs = self.load()
        current, scans, seen = NOW, 0, []
        async def execute(job):
            seen.append((job.profile.name, job.id))
            if job.profile.name == "one" and job.id == "notebook":
                return {"success": False, "error": "Please log in again."}
            return {"success": True, "error": ""}
        async def tick(_):
            nonlocal current, scans
            scans += 1
            if scans == 2:
                raise asyncio.CancelledError
            current += timedelta(hours=6)
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with patch("zepuppeteer.scheduler.asyncio.sleep", side_effect=tick):
                with self.assertRaises(asyncio.CancelledError):
                    await run_scheduler(jobs, execute, state, clock=lambda: current)
            self.assertEqual(seen.count(("one", "notebook")), 1)
            self.assertNotIn(("one", "alias"), seen)
            self.assertEqual(seen.count(("one", "independent")), 2)
            self.assertEqual(seen.count(("two", "notebook")), 2)
            self.assertEqual(seen.count(("two", "alias")), 2)
            plan = schedule_plan(jobs, self.database, now=NOW + timedelta(days=1))
            blocked = [item for item in plan if item["profile"] == "one" and item["id"] in ("notebook", "alias")]
            self.assertTrue(all(item["suspended"] and not item["due"] for item in blocked))
            self.assertTrue(all(item["error"] == "Please log in again." for item in blocked))
        # A new scheduler session clears suspension, even with the same database.
        with ScheduleStore(self.database) as state:
            self.execute.reset_mock()
            await self.scan(state, self.execute, NOW + timedelta(days=1), jobs=jobs)
            self.assertEqual(self.execute.await_count, 6)
            self.assertTrue(all(state.entry(job)["status"] == "success" for job in jobs))

    async def test_failed_workflow_suspends_only_its_failed_task_module(self):
        safe = self.jobs[0]
        pipeline = replace(safe, id="pipeline", workflow=Workflow("pipeline", (
            Step("safe", "kaggle.open_notebook"), Step("bad", "colab_driver.start_runtime"))))
        alias = replace(safe, id="bad-alias", workflow=Workflow("bad-alias", (Step("bad", "colab_driver.start_runtime"),)))
        seen = []
        async def execute(job):
            seen.append(job.id)
            if job.id == "pipeline":
                return SimpleNamespace(status="failed", run_id="bad-run", results={"one": {
                    "safe": {"task": "kaggle.open_notebook", "status": "success", "success": True, "error": ""},
                    "bad": {"task": "colab_driver.start_runtime", "status": "failed", "success": False, "error": "Temporary network failure"}}})
            return {"success": True, "error": ""}
        with ScheduleStore(self.database) as state:
            failed = await self.scan(state, execute, jobs=[pipeline, safe, alias, self.jobs[1]])
            self.assertEqual(failed, 1)
            self.assertEqual(seen, ["pipeline", "notebook", "notebook"])
            self.assertEqual(state.entry(alias)["status"], "suspended")
            self.assertEqual(state.entry(pipeline)["error"], "Temporary network failure")
            self.assertEqual(state.entry(safe)["status"], "success")

    async def test_attention_exception_is_reported_as_exact_error_text(self):
        self.execute.side_effect = [NeedsAttention("Account MFA required"),
                                   {"success": True, "error": ""}]
        with ScheduleStore(self.database) as state:
            self.assertEqual(await self.scan(state, self.execute), 1)
            row = state.entry(self.jobs[0])
            self.assertEqual(row["status"], "failed")
            self.assertEqual(state.sign_in_reason("one"), "Account MFA required")
            self.assertEqual(row["error"], "Account MFA required")

    async def test_malformed_dictionary_result_is_a_failure_and_is_suspended(self):
        self.execute.side_effect = [{"success": "false", "error": "Invalid result"},
                                   {"success": True, "error": ""}]
        with ScheduleStore(self.database) as state:
            self.assertEqual(await self.scan(state, self.execute), 1)
            self.assertEqual(state.entry(self.jobs[0])["status"], "suspended")
            self.assertIn("boolean success", state.entry(self.jobs[0])["error"])

    async def test_interrupted_claim_resumes_immediately(self):
        with ScheduleStore(self.database) as state:
            for job in self.jobs:
                state.sync(job, NOW)
            state.start(self.jobs[0], NOW)
        with ScheduleStore(self.database) as state:
            await self.scan(state, self.execute, NOW + timedelta(minutes=1))
            self.assertEqual(self.execute.await_args_list[0].args, (self.jobs[0],))
            self.assertEqual(self.execute.await_count, 2)
            self.assertEqual(state.entry(self.jobs[0])["status"], "success")
            self.assertIsNotNone(state.entry(self.jobs[0])["last_success_at"])

    async def test_restart_resumes_steps_and_outputs_using_the_same_workflow(self):
        job = replace(self.jobs[1], workflow=Workflow("pipeline", (
            Step("first", "first"), Step("second", "second", input_from="first"), Step("last", "last"))))
        directory = self.root / "artifacts" / "saved-run"
        directory.mkdir(parents=True)
        with ScheduleStore(self.database) as state:
            for item in (self.jobs[0], job):
                state.sync(item, NOW)
            state.start(job, NOW)
            run_id = state.entry(job)["run_id"]
            state.begin_run(run_id, job.workflow, [job.profile], directory)
        writer = subprocess.run([sys.executable, "-c", """
import os
from pathlib import Path
import sys
from zepuppeteer.state import StateStore
database, run_id, profile, directory = sys.argv[1:]
state = StateStore(database)
state.start_profile(run_id, profile)
state.start_step(run_id, profile, 'first', Path(directory) / 'first')
state.finish_step(run_id, profile, 'first', 'success', outputs={'token': 'saved'})
state.start_step(run_id, profile, 'second', Path(directory) / 'second')
os._exit(23)  # Simulate a crash without cleanup or closing the database.
""", str(self.database), run_id, job.profile.name, str(directory)],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(writer.returncode, 23, writer.stderr)
        # A new connection represents a new scheduler process after power loss.
        before = self.database.read_bytes()
        plan = schedule_plan([job], self.database, now=NOW + timedelta(minutes=1))
        self.assertTrue(plan[0]["due"])
        self.assertTrue(plan[0]["resuming"])
        self.assertEqual(self.database.read_bytes(), before)
        first = AsyncMock(return_value=TaskResult())
        seen = []
        async def second(ctx):
            self.assertEqual(ctx.inputs, {"token": "saved"})
            self.assertEqual(ctx.run_id, run_id)
            seen.append(ctx.step_id)
            return TaskResult()
        async def last(ctx):
            seen.append(ctx.step_id)
            return TaskResult()
        browser = SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock(), pages=[])
        playwright = SimpleNamespace(firefox=SimpleNamespace(launch_persistent_context=AsyncMock(return_value=browser)))
        with ScheduleStore(self.database) as state:
            async def execute(item):
                if item == self.jobs[0]:
                    seen.append("other-job")
                    return TaskResult()
                return await run_workflow(playwright, [item.profile], "/brave", item.workflow,
                    {"first": first, "second": second, "last": last}, state, trace=False,
                    run_id=state.entry(item)["run_id"], resume=True)
            await self.scan(state, execute, NOW + timedelta(minutes=1), jobs=[self.jobs[0], job])
            self.assertEqual(state.entry(job)["run_id"], run_id)
        first.assert_not_awaited()
        self.assertEqual(seen, ["second", "last", "other-job"])
        history = read_history(self.database, run_id=run_id)
        self.assertEqual(history["status"], "success")
        self.assertEqual([step["attempts"] for step in history["steps"]], [1, 2, 1])
        self.assertEqual(len(read_history(self.database)), 1)

    async def test_restart_after_workflow_completion_reuses_result_without_browser(self):
        job = self.jobs[0]
        with ScheduleStore(self.database) as state:
            state.sync(job, NOW)
            state.start(job, NOW)
            run_id = state.entry(job)["run_id"]
            state.begin_run(run_id, job.workflow, [job.profile], self.root / "artifacts" / run_id)
            step = job.workflow.steps[0]
            state.finish_step(run_id, job.profile.name, step.id, "success")
            state.finish_profile(run_id, job.profile.name, "success")
            state.finish_run(run_id, "success")
        with ScheduleStore(self.database) as state:
            async def execute(item):
                return await run_workflow(None, [item.profile], "/brave", item.workflow, {}, state,
                    run_id=state.entry(item)["run_id"], resume=True)
            await self.scan(state, execute, NOW + timedelta(minutes=1), jobs=[job])
            self.assertEqual(state.entry(job)["status"], "success")
            self.assertEqual(state.entry(job)["run_id"], run_id)

    async def test_changed_workflow_discards_interrupted_checkpoint(self):
        job = self.jobs[0]
        with ScheduleStore(self.database) as state:
            state.sync(job, NOW)
            state.start(job, NOW)
            old_id = state.entry(job)["run_id"]
        updated = replace(job, workflow=Workflow("updated", (Step("new", "new"),)))
        with ScheduleStore(self.database) as state:
            async def execute(item):
                self.assertNotEqual(state.entry(item)["run_id"], old_id)
                return TaskResult()
            await self.scan(state, execute, NOW + timedelta(minutes=1), jobs=[updated])

    async def test_cancellation_records_state_and_stops_later_jobs(self):
        self.execute.side_effect = asyncio.CancelledError
        with ScheduleStore(self.database) as state:
            with self.assertRaises(asyncio.CancelledError):
                await run_scheduler(self.jobs, self.execute, state, once=True, clock=lambda: NOW, max_concurrent=1)
            self.execute.assert_awaited_once()
            self.assertEqual(state.entry(self.jobs[0])["status"], "cancelled")
            self.assertIsNone(state.entry(self.jobs[0])["last_success_at"])
            self.assertEqual(state.entry(self.jobs[1])["status"], "pending")

    async def test_continuous_loop_waits_and_rechecks_due_times(self):
        with ScheduleStore(self.database) as state, redirect_stdout(io.StringIO()):
            with patch("zepuppeteer.scheduler.asyncio.sleep", new_callable=AsyncMock,
                       side_effect=[None, asyncio.CancelledError]) as sleep:
                with self.assertRaises(asyncio.CancelledError):
                    await run_scheduler(self.jobs, self.execute, state, clock=lambda: NOW, poll_seconds=60)
            self.assertEqual(self.execute.await_count, 2)
            self.assertEqual(sleep.await_count, 2)
            sleep.assert_awaited_with(60)

    async def test_preview_reads_persisted_state_without_mutation(self):
        with ScheduleStore(self.database) as state:
            await self.scan(state, self.execute)
        before = self.database.read_bytes()
        plan = schedule_plan(self.jobs, self.database, now=NOW + timedelta(hours=1))
        self.assertFalse(any(item["due"] for item in plan))
        self.assertEqual(datetime.fromisoformat(plan[0]["next_run_at"]), NOW + timedelta(hours=6))
        self.assertEqual(self.database.read_bytes(), before)


class SchedulerConcurrencyTests(ScheduleFixture, unittest.IsolatedAsyncioTestCase):
    async def test_independent_profiles_overlap_and_same_profile_jobs_queue(self):
        one, two = self.load()
        jobs = [one, replace(one, id="another"), two]
        running, seen = set(), []
        both_started = asyncio.Event()

        async def execute(job):
            name = job.profile.name
            self.assertNotIn(name, running)
            running.add(name)
            seen.append((name, job.id))
            if len(running) == 2:
                both_started.set()
            await both_started.wait()
            running.remove(name)
            return TaskResult()

        with ScheduleStore(self.database) as state:
            failures = await asyncio.wait_for(run_scheduler(jobs, execute, state, once=True,
                                                            clock=lambda: NOW), 2)
            self.assertEqual(failures, 0)
            self.assertEqual([state.entry(job)["status"] for job in jobs], ["success"] * 3)
        self.assertEqual(seen, [("one", "notebook"), ("two", "notebook"), ("one", "another")])

    async def test_concurrency_limit_and_shared_browser_directory(self):
        one, two = self.load()
        three = replace(one, profile=replace(one.profile, name="three", user_data_dir=self.root / "three"))
        for limit, shared, expected in ((1, False, 1), (2, False, 2), (3, True, 1)):
            with self.subTest(limit=limit, shared=shared):
                jobs = [one, two, three]
                if shared:
                    jobs = [replace(job, profile=replace(job.profile, user_data_dir=one.profile.user_data_dir)) for job in jobs]
                running = maximum = 0

                async def execute(job):
                    nonlocal running, maximum
                    running += 1
                    maximum = max(maximum, running)
                    await asyncio.sleep(0)
                    running -= 1
                    return TaskResult()

                with ScheduleStore(self.root / f"limit-{limit}-{shared}.sqlite") as state:
                    await run_scheduler(jobs, execute, state, once=True, clock=lambda: NOW, max_concurrent=limit)
                self.assertEqual(maximum, expected)

    async def test_newly_due_work_starts_while_another_job_is_waiting(self):
        one, two = self.load()
        current = NOW
        other_started, finished = asyncio.Event(), asyncio.Event()
        with ScheduleStore(self.database) as state:
            for job in (one, two):
                state.sync(job, NOW)
            with state.connection:
                state.connection.execute("UPDATE schedule_entries SET next_run_at=? WHERE profile='two'",
                                         ((NOW + timedelta(minutes=1)).isoformat(),))

            async def execute(job):
                nonlocal current
                if job.profile.name == "one":
                    current += timedelta(minutes=1)
                    await other_started.wait()
                    finished.set()
                else:
                    other_started.set()
                return TaskResult()

            task = asyncio.create_task(run_scheduler([one, two], execute, state, clock=lambda: current,
                                                      poll_seconds=0.01))
            try:
                await asyncio.wait_for(finished.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(other_started.is_set())

    async def test_once_does_not_pick_up_future_occurrences_while_draining(self):
        one, two = self.load()
        current = NOW
        with ScheduleStore(self.database) as state:
            for job in (one, two):
                state.sync(job, NOW)
            with state.connection:
                state.connection.execute("UPDATE schedule_entries SET next_run_at=? WHERE profile='two'",
                                         ((NOW + timedelta(minutes=1)).isoformat(),))

            async def execute(job):
                nonlocal current
                current += timedelta(hours=1)
                return TaskResult()

            execute = AsyncMock(side_effect=execute)
            await run_scheduler([one, two], execute, state, once=True, clock=lambda: current)
            execute.assert_awaited_once_with(one)
            self.assertEqual(state.entry(two)["status"], "pending")

    async def test_cancellation_waits_for_all_active_profiles_and_leaves_queue_pending(self):
        one, two = self.load()
        jobs = [one, two, replace(one, id="later")]
        running, closed = set(), set()
        ready = asyncio.Event()

        async def execute(job):
            running.add(job.profile.name)
            if len(running) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.add(job.profile.name)

        with ScheduleStore(self.database) as state:
            task = asyncio.create_task(run_scheduler(jobs, execute, state, once=True, clock=lambda: NOW))
            try:
                await asyncio.wait_for(ready.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(closed, {"one", "two"})
            self.assertEqual([state.entry(job)["status"] for job in jobs], ["cancelled", "cancelled", "pending"])

    async def test_invalid_concurrency_does_not_claim_jobs(self):
        jobs = self.load()
        with ScheduleStore(self.database) as state:
            for limit in (0, -1, True, 1.5, "2"):
                with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "positive integer"):
                    await run_scheduler(jobs, AsyncMock(), state, once=True, max_concurrent=limit)
            self.assertEqual(state.connection.execute("SELECT count(*) FROM schedule_entries").fetchone()[0], 0)


class SchedulerCLITests(ScheduleFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("zepuppeteer.camoufox_browser._options", side_effect=lambda **options: options))
        super().setUp()
        self.enterContext(patch("zepuppeteer.camoufox_browser.profile_options", AsyncMock(return_value={})))
        async def direct_task(task, ctx):
            return await task(ctx)
        self.enterContext(patch("zepuppeteer.browser_safety.run_guarded_task", side_effect=direct_task))
        self.enterContext(patch("zepuppeteer.telegram.bot._telegram_credentials", return_value=("", "")))
        self.enterContext(patch.dict("os.environ", {"DISPLAY": ":1"}))
        self.enterContext(patch("zepuppeteer.profile_desktop.desktop_dependencies"))
        self.enterContext(patch("zepuppeteer.schedule_worker.profile_desktop", side_effect=lambda _: nullcontext()))
        self.enterContext(patch("zepuppeteer.schedule_worker.profile_runtime", side_effect=lambda *a, **k: nullcontext()))
        import zepuppeteer.cli as cli
        from zepuppeteer.schedule_worker import job_payload, run_payload
        self.enterContext(patch("zepuppeteer.schedule_worker.resolve_tasks", side_effect=lambda w: cli.resolve_tasks(w)))

        async def worker(job, state, args):
            # Exercise the real worker/runner against a separate DB connection;
            # process spawning and real desktop lifecycle have dedicated tests.
            payload = json.loads(json.dumps(job_payload(job, state, args), default=str))
            payload["profile"]["settings"]["execution"] = {"require_vpn": False}
            return SimpleNamespace(**(await run_payload(payload)))
        self.worker = self.enterContext(patch("zepuppeteer.schedule_worker.execute_scheduled_job", side_effect=worker))

    def test_browser_execution_requires_a_desktop_display(self):
        self.load()
        with patch.dict("os.environ", {}, clear=True), \
                patch("zepuppeteer.cli.find_camoufox", return_value="/brave"), \
                patch("zepuppeteer.cli.os.getuid", return_value=1000, create=True), \
                redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as failure:
                self.invoke("--once", "--no-install")
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("No desktop display found", error.getvalue())
        self.assertFalse(self.database.exists())

    def invoke(self, *arguments):
        return main(["schedule", "--schedule", str(self.path), "--profiles-dir", str(self.root / "profiles"),
                     "--state-db", str(self.database), "--artifacts-dir", str(self.root / "artifacts"), *arguments])

    def test_dry_run_has_no_browser_or_filesystem_side_effects(self):
        self.load()
        output = io.StringIO()
        with patch("zepuppeteer.cli.find_camoufox", return_value=None), \
                patch("zepuppeteer.cli.install_camoufox") as installer, redirect_stdout(output):
            self.invoke("--dry-run", "--profile", "two", "--max-concurrent", "4")
        plan = json.loads(output.getvalue())
        self.assertEqual([job["profile"] for job in plan["scheduled_tasks"]], ["two"])
        self.assertTrue(plan["scheduled_tasks"][0]["due"])
        self.assertEqual(plan["max_concurrent"], 4)
        self.assertEqual(plan["desktop_lifecycle"], "on-demand")
        self.assertIsNone(plan["scheduled_tasks"][0]["desktop_display"])
        self.assertFalse(list((self.root / "profiles").rglob(".desktop.json")))
        self.assertFalse(self.database.parent.exists())
        self.assertFalse((self.root / "artifacts").exists())
        installer.assert_not_called()

    def test_once_resumes_the_cancelled_workflow_after_restart(self):
        self.data["profiles"]["two"]["enabled"] = False
        job = self.load()[0]
        contexts = [SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock(), pages=[]) for _ in range(2)]
        launch = AsyncMock(side_effect=contexts)
        playwright = SimpleNamespace(firefox=SimpleNamespace(launch_persistent_context=launch))
        @asynccontextmanager
        async def factory():
            yield playwright
        module = ModuleType("playwright.async_api")
        module.async_playwright = factory
        task = AsyncMock(side_effect=[asyncio.CancelledError, TaskResult()])
        with patch.dict("sys.modules", {"playwright": ModuleType("playwright"), "playwright.async_api": module}), \
                patch("zepuppeteer.cli.find_camoufox", return_value="/brave"), \
                patch("zepuppeteer.cli.os.getuid", return_value=1000, create=True), \
                patch("zepuppeteer.cli.resolve_tasks", return_value={"kaggle.open_notebook": task}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(asyncio.CancelledError):
                self.invoke("--once", "--no-install", "--no-trace")
            with ScheduleStore(self.database) as state:
                run_id = state.entry(job)["run_id"]
                self.assertEqual(state.entry(job)["status"], "cancelled")
            self.invoke("--once", "--no-install", "--no-trace")
        with ScheduleStore(self.database) as state:
            self.assertEqual(state.entry(job)["run_id"], run_id)
            self.assertEqual(state.entry(job)["status"], "success")
        self.assertEqual(len(read_history(self.database)), 1)
        self.assertEqual(read_history(self.database, run_id=run_id)["steps"][0]["attempts"], 2)
        self.assertEqual(task.await_count, 2)
        for context in contexts:
            context.close.assert_awaited_once()

    def test_invalid_schedule_fails_before_browser_setup(self):
        self.data["profiles"]["one"]["scheme"] = "typo"
        self.path.write_text(json.dumps(self.data))
        with patch("zepuppeteer.cli.find_camoufox") as find, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                self.invoke("--dry-run")
        self.assertEqual(error.exception.code, 1)
        find.assert_not_called()
        self.assertFalse(self.database.parent.exists())

    def test_invalid_poll_interval_is_rejected(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke("--poll-seconds", value, "--dry-run")
            self.assertEqual(error.exception.code, 2)

    def test_invalid_concurrency_is_rejected(self):
        for value in ("0", "-1", "nan", "1.5", "true"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke("--max-concurrent", value, "--dry-run")
            self.assertEqual(error.exception.code, 2)

    def test_scheduler_lock_prevents_overlap_and_releases_on_exit(self):
        with scheduler_lock(self.database):
            with self.assertRaisesRegex(RuntimeError, "Another scheduler"):
                with scheduler_lock(self.database):
                    self.fail("A second scheduler acquired the lock")
        with scheduler_lock(self.database):
            pass

    def test_once_executes_real_runner_and_records_overrides_failures_and_history(self):
        self.data["schemes"]["standard"]["tasks"]["notebook"].update(
            retries=3, retry_safe=True, retry_delay_seconds=0)
        self.data["profiles"]["two"]["overrides"] = {"notebook": {"params": {"message": "second"}}}
        self.load()
        contexts = [SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock(), pages=[],
                                    tracing=SimpleNamespace(start=AsyncMock(), stop=AsyncMock())) for _ in range(2)]
        launch = AsyncMock(side_effect=contexts)
        playwright = SimpleNamespace(firefox=SimpleNamespace(launch_persistent_context=launch))
        @asynccontextmanager
        async def factory():
            yield playwright
        module = ModuleType("playwright.async_api")
        module.async_playwright = factory
        seen = []
        async def task(ctx):
            seen.append((ctx.profile.name, ctx.params))
            if ctx.profile.name == "one":
                raise RuntimeError("first profile failed")
            return TaskResult(outputs={"completed": True})
        with patch.dict("sys.modules", {"playwright": ModuleType("playwright"), "playwright.async_api": module}), \
                patch("zepuppeteer.cli.find_camoufox", return_value="/brave"), \
                patch("zepuppeteer.cli.os.getuid", return_value=1000, create=True), \
                patch("zepuppeteer.cli.resolve_tasks", return_value={"kaggle.open_notebook": task}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                self.invoke("--once", "--no-install")
            self.assertEqual(error.exception.code, 1)
            # The second pass must not launch any browsers for completed/failed occurrences.
            self.invoke("--once", "--no-install")
        self.assertEqual(seen, [("one", {}), ("two", {"message": "second"})])
        self.assertEqual(launch.await_count, 2)
        for context in contexts:
            context.close.assert_awaited_once()
        runs = read_history(self.database)
        self.assertEqual({run["status"] for run in runs}, {"failed", "success"})
        with ScheduleStore(self.database) as state:
            jobs = load_schedule(self.path, self.profiles)
            self.assertIsNone(state.entry(jobs[0])["last_success_at"])
            self.assertIsNotNone(state.entry(jobs[1])["last_success_at"])
