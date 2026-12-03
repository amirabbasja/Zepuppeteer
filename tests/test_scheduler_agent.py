from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError

from scripts.install_agent_service import render_service, install_startup_hook
from zepuppeteer.telegram import agent


class SchedulerAgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.definition = {"id": "daily", "service": "daily.service", "scope": "user",
            "schedule": str(self.root / "daily.json"), "state_db": str(self.root / "app.sqlite")}
        self.config = {"machine_id": "alpha", "worker_url": "https://worker.example",
            "access_key": "k" * 64, "poll_seconds": 5, "schedulers": [self.definition],
            "journal": str(self.root / "agent.sqlite")}
        self.command = {"id": "tg-1", "scheduler_id": "daily", "action": "restart", "claim_token": "lease-1",
                        "expires_at": int(time.time()) + 300}

    def make_agent(self):
        instance = agent.Agent(self.config)
        self.addCleanup(instance.close)
        return instance

    def test_configuration_rejects_insecure_urls_or_shell_like_service_names(self):
        path = self.root / "agent.json"
        for change in ({"worker_url": "http://worker.example"},
                       {"worker_url": "https://user:secret@worker.example"},
                       {"schedulers": [{**self.definition, "service": "--help"}]},
                       {"schedulers": [{**self.definition, "service": "daily.service;touch x"}]},
                       {"machine_id": "../other"}):
            path.write_text(json.dumps({**self.config, **change}))
            path.chmod(0o600)
            with self.subTest(change=change), self.assertRaises(ValueError):
                agent.load_config(path)
        path.write_text(json.dumps(self.config))
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            agent.load_config(path)
        path.chmod(0o600)
        self.assertEqual(agent.load_config(path)["machine_id"], "alpha")

    def test_duplicate_delivery_does_not_repeat_scheduler_restart(self):
        instance = self.make_agent()
        status = {"active": "active", "substate": "running", "exit_status": "0"}
        with patch.object(agent, "service_status", return_value=status), \
                patch.object(agent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            instance.execute(self.command)
            instance.execute(self.command)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "restart", "daily.service"])
        self.assertTrue(instance.journal.pending()[0]["ok"])

    def test_start_stop_and_status_only_operate_on_the_configured_unit(self):
        instance = self.make_agent()
        for action, active in (("start", "active"), ("stop", "inactive"), ("status", "inactive")):
            with self.subTest(action=action), \
                    patch.object(agent, "service_status", return_value={"active": active, "substate": "running", "exit_status": "0"}), \
                    patch.object(agent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                instance.execute({**self.command, "id": action, "action": action})
                if action == "status":
                    run.assert_not_called()
                else:
                    self.assertEqual(run.call_args.args[0], ["systemctl", "--user", action, "daily.service"])
        self.assertTrue(all(result["ok"] for result in instance.journal.pending()))
        self.assertEqual(agent.control_arguments({**self.definition, "scope": "system"}, "start"),
                         ["systemctl", "start", "daily.service"])

    def test_start_does_not_report_success_for_a_service_in_a_restart_loop(self):
        instance = self.make_agent()
        with patch.object(agent, "service_status", return_value={"active": "activating", "substate": "auto-restart", "exit_status": "1"}), \
                patch.object(agent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            instance.execute({**self.command, "action": "start"})
        result = instance.journal.pending()[0]
        self.assertFalse(result["ok"])
        self.assertIn("auto-restart", result["message"])

    def test_crash_recovery_reports_uncertainty_and_never_replays_the_operation(self):
        path = self.root / "journal.sqlite"
        journal = agent.Journal(path)
        self.assertTrue(journal.begin(self.command))
        journal.close()
        reopened = agent.Journal(path)
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.begin(self.command))
        result = reopened.pending()[0]
        self.assertFalse(result["ok"])
        self.assertIn("uncertain", result["message"])
        reopened.acknowledge([self.command["id"]])
        self.assertEqual(reopened.pending(), [])
        with self.assertRaisesRegex(ValueError, "different operation"):
            reopened.begin({**self.command, "action": "stop"})

    def test_unconfigured_and_expired_commands_never_reach_systemctl(self):
        instance = self.make_agent()
        with patch.object(agent.subprocess, "run") as run:
            instance.execute({**self.command, "id": "unknown", "scheduler_id": "other"})
            instance.execute({**self.command, "id": "expired", "expires_at": 1})
        run.assert_not_called()
        self.assertTrue(all(not result["ok"] for result in instance.journal.pending()))

    def test_lost_completion_ack_is_retried_from_the_journal_without_restarting(self):
        instance = self.make_agent()
        status = {"id": "daily", "active": "active", "substate": "running", "exit_status": "0"}
        first_response = {"ok": True, "acknowledged": [], "command": self.command}
        with patch.object(agent, "service_status", return_value=status), \
                patch.object(agent, "saved_summary", return_value={"schedules": [], "history": []}), \
                patch.object(agent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(agent, "post_poll", side_effect=[first_response, RuntimeError("lost response")]):
            with self.assertRaises(RuntimeError):
                instance.cycle(once=True)
            self.assertEqual(len(instance.journal.pending()), 1)
            with patch.object(agent, "post_poll", side_effect=[first_response,
                    {"ok": True, "acknowledged": [self.command["id"]], "command": None}]) as post:
                instance.cycle(once=True)
            self.assertFalse(post.call_args.args[1]["accept_commands"])
        run.assert_called_once()
        self.assertEqual(instance.journal.pending(), [])

    def test_summary_is_read_only_filtered_and_omits_parameters_and_error_text(self):
        database = Path(self.definition["state_db"])
        connection = sqlite3.connect(database)
        connection.executescript("""
            CREATE TABLE schedule_entries (config TEXT,profile TEXT,task_id TEXT,status TEXT,next_run_at TEXT,error TEXT);
            CREATE TABLE scheduled_runs (id INTEGER,config TEXT,profile TEXT,task_id TEXT,status TEXT,started_at TEXT,finished_at TEXT,error TEXT);
        """)
        connection.execute("INSERT INTO schedule_entries VALUES (?,?,?,?,?,?)",
            (self.definition["schedule"], "account", "notebook", "pending", "2026-12-03", "SECRET"))
        connection.execute("INSERT INTO schedule_entries VALUES ('other','private','other','pending','later','SECRET')")
        connection.commit()
        connection.close()
        before = database.read_bytes()
        summary = agent.saved_summary(self.definition)
        self.assertEqual(len(summary["schedules"]), 1)
        self.assertNotIn("SECRET", json.dumps(summary))
        self.assertNotIn("private", json.dumps(summary))
        self.assertEqual(before, database.read_bytes())

    def test_transport_errors_do_not_expose_access_keys(self):
        with patch.object(agent, "urlopen", side_effect=URLError("Bearer " + self.config["access_key"])):
            with self.assertRaises(RuntimeError) as error:
                agent.post_poll(self.config, {})
        self.assertNotIn(self.config["access_key"], str(error.exception))

    def test_trainer_targets_include_scheme_and_execution_without_uploading_params(self):
        schedule = Path(self.definition["schedule"])
        schedule.write_text(json.dumps({"schemes": {"daily": {"tasks": {
            "notebook": {"params": {"token": "SECRET"}}, "disabled": {"enabled": False}}}},
            "profiles": {"account": {"scheme": "daily"}}}))
        database = Path(self.definition["state_db"])
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE schedule_entries (config TEXT,profile TEXT,task_id TEXT,status TEXT,run_id TEXT,last_attempt_at TEXT,stop_at TEXT)")
        connection.execute("INSERT INTO schedule_entries VALUES (?,?,?,?,?,?,?)",
            (str(schedule), "account", "notebook", "running", "run-one", "2026-12-03T19:00:00+00:00", "2026-12-03T20:00:00+00:00"))
        connection.commit()
        connection.close()
        before = database.read_bytes()
        targets = agent.saved_summary(self.definition)["trainer_targets"]
        self.assertEqual(targets, [{"profile": "account", "scheme": "daily", "task": "notebook",
            "state": "running", "run_id": "run-one", "started_at": "2026-12-03T19:00:00+00:00", "stop_at": "2026-12-03T20:00:00+00:00"}])
        self.assertNotIn("SECRET", json.dumps(targets))
        self.assertEqual(before, database.read_bytes())

    def test_trainer_targets_use_the_saved_day_after_configuration_edits(self):
        from datetime import datetime, timedelta, timezone
        schedule = Path(self.definition["schedule"])
        schedule.write_text(json.dumps({"schemes": {"edited": {"tasks": {"different": {}}}},
                                        "profiles": {"account": {"scheme": "edited"}}}))
        now = datetime.now(timezone.utc)
        connection = sqlite3.connect(self.definition["state_db"])
        connection.execute("CREATE TABLE auto_schedule_days (config TEXT,execution_source TEXT,starts_at TEXT,ends_at TEXT,plan_json TEXT)")
        connection.execute("INSERT INTO auto_schedule_days VALUES (?,?,?,?,?)", (str(schedule), "saved-day",
            (now - timedelta(hours=1)).isoformat(), (now + timedelta(hours=1)).isoformat(), json.dumps({"entries": [
                {"profile": {"name": "account", "settings": {"secret": "SECRET"}}, "scheme": "original",
                 "id": "notebook:part-1", "task_id": "notebook", "start_at": now.isoformat(), "stop_at": (now + timedelta(minutes=30)).isoformat()}]})))
        connection.commit()
        connection.close()
        targets = agent.saved_summary(self.definition)["trainer_targets"]
        self.assertEqual([(row["scheme"], row["task"]) for row in targets], [("original", "notebook")])
        self.assertNotIn("SECRET", json.dumps(targets))

    def test_service_runs_agent_independently_and_startup_hook_is_idempotent(self):
        from types import SimpleNamespace
        unit = render_service(self.root, self.root / "agent.json")
        self.assertIn('"agent" "--config"', unit)
        self.assertIn("Restart=always", unit)
        self.assertNotIn("Requires=", unit)
        self.assertNotIn(self.config["access_key"], unit)
        hook = self.root / ".lightning_studio/on_start.sh"
        hook.parent.mkdir()
        hook.write_text("#!/bin/bash\necho existing-startup\n")
        account = SimpleNamespace(pw_dir=str(self.root), pw_uid=1000, pw_name="test-user")
        with redirect_stdout(io.StringIO()):
            for _ in range(2):
                install_startup_hook(self.root, self.root / "agent.json", account, "zepuppeteer-agent.service")
        content = hook.read_text()
        self.assertEqual(content.count("# BEGIN Zepuppeteer agent"), 1)
        self.assertIn("echo existing-startup", content)
        self.assertIn("if [ -L", content)
        self.assertIn("--start-only", content)


if __name__ == "__main__":
    unittest.main()
