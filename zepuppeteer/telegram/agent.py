"""Outbound HTTPS polling and allowlisted local systemd scheduler control."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
SERVICE = re.compile(r"[A-Za-z0-9_-]+\.service\Z")
ACTIONS = {"start", "stop", "restart", "status"}


def load_config(filename):
    path = Path(filename).expanduser().resolve()
    if path.stat().st_mode & 0o077:
        raise ValueError("Agent configuration contains an access key; set its permissions to 0600.")
    config = json.loads(path.read_text())
    parsed = urlsplit(config.get("worker_url", ""))
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
        raise ValueError("Agent worker_url must be an HTTPS root URL.")
    if not IDENTIFIER.fullmatch(config.get("machine_id", "")):
        raise ValueError("Invalid machine ID.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", config.get("access_key", "")):
        raise ValueError("Invalid machine access key.")
    interval = config.get("poll_seconds", 5)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 1 <= interval <= 30:
        raise ValueError("poll_seconds must be between 1 and 30.")
    definitions = config.get("schedulers", [])
    if not isinstance(definitions, list) or not 1 <= len(definitions) <= 16:
        raise ValueError("Configure between 1 and 16 schedulers.")
    seen = set()
    for definition in definitions:
        name = definition.get("id", "")
        if not IDENTIFIER.fullmatch(name) or name in seen or not SERVICE.fullmatch(definition.get("service", "")):
            raise ValueError("Invalid or duplicate scheduler ID/service.")
        if definition.get("scope", "user") not in {"user", "system"}:
            raise ValueError("Scheduler scope must be user or system.")
        if any(not isinstance(definition.get(field), str) or not Path(definition[field]).is_absolute()
               for field in ("schedule", "state_db")):
            raise ValueError("Scheduler schedule and state_db must be absolute local paths.")
        seen.add(name)
    config["worker_url"] = config["worker_url"].rstrip("/")
    config["poll_seconds"] = interval
    config["journal"] = str(path.with_suffix(".sqlite"))
    return config


def service_environment():
    environment = dict(os.environ)
    runtime = f"/run/user/{os.getuid()}"
    environment.setdefault("XDG_RUNTIME_DIR", runtime)
    environment.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return environment


def control_arguments(definition, action):
    if action not in ACTIONS or not SERVICE.fullmatch(definition["service"]):
        raise ValueError("Unconfigured service or action.")
    return ["systemctl", *(["--user"] if definition.get("scope", "user") == "user" else []), action, definition["service"]]


def service_status(definition):
    arguments = control_arguments(definition, "status")
    arguments[-2] = "show"
    arguments.extend(["--property=LoadState,ActiveState,SubState,UnitFileState,ExecMainStatus", "--no-pager"])
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=10, env=service_environment())
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    except (OSError, subprocess.TimeoutExpired):
        properties = {}
    return {"id": definition["id"], "active": properties.get("ActiveState", "unknown"),
            "substate": properties.get("SubState", "unreachable"),
            "enabled": properties.get("UnitFileState", "unknown"),
            "exit_status": properties.get("ExecMainStatus", "unknown")}


def saved_summary(definition):
    """Read only public scheduler summaries, never task parameters, credentials, or outputs."""
    database = Path(definition.get("state_db", "")).expanduser()
    targets = trainer_targets(definition)
    if not database.is_file():
        return {"schedules": [], "history": [], "trainer_targets": targets}
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    connection.row_factory = sqlite3.Row
    try:
        targets = trainer_targets(definition, connection)
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        source = str(Path(definition["schedule"]).expanduser().resolve())
        sources = [source]
        if "auto_schedule_days" in tables:
            sources.extend(row[0] for row in connection.execute(
                "SELECT execution_source FROM auto_schedule_days WHERE config=?", (source,)))
        placeholders = ",".join("?" for _ in sources)
        summary = {"schedules": [], "history": []}
        if "schedule_entries" in tables:
            summary["schedules"] = [dict(row) for row in connection.execute(
                f"SELECT profile,task_id AS task,status,next_run_at AS next_run FROM schedule_entries "
                f"WHERE config IN ({placeholders}) ORDER BY next_run_at LIMIT 20", sources)]
        if "scheduled_runs" in tables:
            summary["history"] = [dict(row) for row in connection.execute(
                f"SELECT profile,task_id AS task,status,started_at,finished_at FROM scheduled_runs "
                f"WHERE config IN ({placeholders}) ORDER BY id DESC LIMIT 20", sources)]
        summary["trainer_targets"] = targets
        return summary
    except sqlite3.Error:
        return {"schedules": [], "history": [], "trainer_targets": targets}
    finally:
        connection.close()


def trainer_targets(definition, connection=None):
    """Public profile/scheme/task identities and execution windows, never params."""
    source = str(Path(definition["schedule"]).expanduser().resolve())
    targets = {}
    try:
        data = json.loads(Path(source).read_text())
        schemes = data.get("schemes", {})
        for profile, assignment in data.get("profiles", {}).items():
            if assignment.get("enabled", True) is False:
                continue
            scheme = assignment.get("scheme")
            for task, base in schemes.get(scheme, {}).get("tasks", {}).items():
                override = assignment.get("overrides", {}).get(task, {})
                if override.get("enabled", base.get("enabled", True)) is False:
                    continue
                targets[(source, profile, task)] = {"profile": profile, "scheme": scheme, "task": task, "state": "configured"}
    except (OSError, ValueError, TypeError, AttributeError):
        return []
    if connection is None:
        return list(targets.values())[:200]
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "auto_schedule_days" in tables:
        # Saved plans define today's actual tasks even after the JSON is edited.
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        plans = connection.execute("SELECT execution_source,plan_json FROM auto_schedule_days "
            "WHERE config=? AND starts_at<=? AND ends_at>?", (source, stamp, stamp))
        for row in plans:
            try:
                plan = json.loads(row[1])
                saved_targets = {}
                for entry in plan["entries"]:
                    saved_targets[(row[0], entry["profile"]["name"], entry["id"])] = {
                        "profile": entry["profile"]["name"], "scheme": entry["scheme"],
                        "task": entry.get("task_id", entry["id"]), "state": "pending",
                        "started_at": entry["start_at"], "stop_at": entry["stop_at"]}
                targets = saved_targets
            except (ValueError, KeyError, TypeError):
                continue
    if "schedule_entries" in tables:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(schedule_entries)")}
        extra = [field for field in ("run_id", "occurrence_at", "last_attempt_at", "stop_at") if field in columns]
        sources = sorted({key[0] for key in targets})
        if not sources:
            return []
        rows = connection.execute("SELECT config,profile,task_id,status" + ("," + ",".join(extra) if extra else "")
            + " FROM schedule_entries WHERE config IN (" + ",".join("?" for _ in sources) + ")", sources)
        for row in rows:
            key = row["config"], row["profile"], row["task_id"]
            if key not in targets:
                continue
            target = targets[key]
            target["state"] = row["status"]
            for source_field, field in (("run_id", "run_id"), ("last_attempt_at", "started_at"), ("stop_at", "stop_at")):
                if source_field in extra and row[source_field]:
                    target[field] = row[source_field]
    return list(targets.values())[:200]


def post_poll(config, payload):
    request = Request(config["worker_url"] + "/api/agent/poll", data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "Zepuppeteer-Scheduler-Agent/0.1",
                 "Authorization": "Bearer " + config["access_key"], "X-Machine-Id": config["machine_id"]})
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Agent poll rejected (HTTP {error.code}).") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise RuntimeError("Agent poll could not reach the Worker.") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Agent poll returned an invalid response.")
    return result


class Journal:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        Path(path).chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS receipts (
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, claim_token TEXT NOT NULL,
            state TEXT NOT NULL, result_json TEXT, acknowledged INTEGER NOT NULL DEFAULT 0)""")
        with self.db:
            # A crash between recording intent and external execution is ambiguous.
            # Report interruption; never automatically replay a browser-affecting action.
            self.db.execute("UPDATE receipts SET state='done',result_json=? WHERE state='running'",
                (json.dumps({"ok": False, "message": "Agent stopped during this command; execution is uncertain. Check status and resend explicitly."}),))

    def begin(self, command):
        fingerprint = hashlib.sha256(json.dumps({k: command[k] for k in ("scheduler_id", "action")}, sort_keys=True).encode()).hexdigest()
        with self.lock, self.db:
            existing = self.db.execute("SELECT fingerprint FROM receipts WHERE id=?", (command["id"],)).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise ValueError("Command ID was reused with a different operation.")
                return False
            self.db.execute("INSERT INTO receipts (id,fingerprint,claim_token,state) VALUES (?,?,?,'running')",
                            (command["id"], fingerprint, command["claim_token"]))
        return True

    def finish(self, command, result):
        with self.lock, self.db:
            self.db.execute("UPDATE receipts SET state='done',result_json=? WHERE id=?",
                            (json.dumps(result), command["id"]))

    def pending(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM receipts WHERE state='done' AND acknowledged=0 LIMIT 20").fetchall()
        return [{"id": row["id"], "claim_token": row["claim_token"], **json.loads(row["result_json"])} for row in rows]

    def acknowledge(self, ids):
        with self.lock, self.db:
            self.db.executemany("UPDATE receipts SET acknowledged=1 WHERE id=?", [(value,) for value in ids])

    def close(self):
        self.db.close()


class Agent:
    def __init__(self, config):
        self.config = config
        self.schedulers = {entry["id"]: entry for entry in config["schedulers"]}
        self.journal = Journal(config["journal"])
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scheduler-control")
        self.current = None

    def execute(self, command):
        if not self.journal.begin(command):
            return
        try:
            definition = self.schedulers.get(command["scheduler_id"])
            if definition is None or command["action"] not in ACTIONS:
                raise ValueError("Command targets an unconfigured scheduler or action.")
            if command["expires_at"] <= time.time():
                result = {"ok": False, "message": "Command expired before execution."}
            else:
                code = 0
                if command["action"] != "status":
                    process = subprocess.run(control_arguments(definition, command["action"]),
                        capture_output=True, text=True, timeout=75, env=service_environment())
                    code = process.returncode
                status = service_status(definition)
                expected = "inactive" if command["action"] == "stop" else "active"
                ok = code == 0 and (command["action"] == "status" or status["active"] == expected)
                result = {"ok": ok, "message": f"Service: {status['active']} ({status['substate']}); "
                          f"exit status: {status['exit_status']}; control exit code: {code}."}
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            result = {"ok": False, "message": "Scheduler control failed or timed out. Inspect the local service status."}
        self.journal.finish(command, result)

    def cycle(self, *, once=False, accept_commands=True):
        reports = []
        for definition in self.schedulers.values():
            try:
                summary = saved_summary(definition)
            except (OSError, sqlite3.Error):
                summary = {"schedules": [], "history": []}
            reports.append({**service_status(definition), **summary})
        available = self.current is None or self.current.done()
        result = post_poll(self.config, {"schedulers": reports, "results": self.journal.pending(),
            "accept_commands": bool(accept_commands and available)})
        self.journal.acknowledge(result.get("acknowledged", []))
        command = result.get("command")
        if command and available:
            if not isinstance(command, dict) or not all(key in command for key in ("id", "scheduler_id", "action", "claim_token", "expires_at")):
                raise RuntimeError("Worker returned an invalid command.")
            if once:
                self.execute(command)
                self.cycle(accept_commands=False)
            else:
                self.current = self.executor.submit(self.execute, command)

    def close(self):
        self.executor.shutdown(wait=True)
        self.journal.close()


@contextmanager
def agent_lock(path):
    with Path(path).with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("This agent is already running. Inspect its service instead of starting a second consumer.") from None
        yield


def run_agent(filename, *, once=False):
    config = load_config(filename)
    with agent_lock(config["journal"]):
        agent = Agent(config)
        print(f"Scheduler agent: {config['machine_id']} → {config['worker_url']} (REST polling).", flush=True)
        delay = config["poll_seconds"]
        try:
            while True:
                try:
                    agent.cycle(once=once)
                    delay = config["poll_seconds"]
                except (RuntimeError, ValueError, sqlite3.Error) as error:
                    print(f"Agent connection/control unavailable ({type(error).__name__}); retrying.", flush=True)
                    if once:
                        raise RuntimeError("Agent one-shot check failed; check registration and network access.") from None
                    delay = min(60, max(config["poll_seconds"], delay * 2))
                if once:
                    return
                time.sleep(delay)
        except KeyboardInterrupt:
            pass
        finally:
            agent.close()
