"""Persistent, sequential execution of configured scheduled jobs."""

import asyncio
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .schedule_config import ScheduledJob, utcnow
from .models import NeedsAttention, TaskResult, normalize_task_result
from .notifications import notify_scheduler_event
from .state import StateStore


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


class ScheduleStore(StateStore):
    def __init__(self, path: str | Path):
        super().__init__(path)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS schedule_entries (
                config TEXT NOT NULL, profile TEXT NOT NULL, task_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, next_run_at TEXT NOT NULL,
                last_attempt_at TEXT, last_success_at TEXT, status TEXT NOT NULL DEFAULT 'pending',
                run_id TEXT, error TEXT,
                PRIMARY KEY (config, profile, task_id)
            );
            CREATE TABLE IF NOT EXISTS scheduled_runs (
                id INTEGER PRIMARY KEY, config TEXT NOT NULL, profile TEXT NOT NULL,
                task_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
                status TEXT NOT NULL, error TEXT, run_id TEXT
            );
            CREATE TABLE IF NOT EXISTS telegram_offsets (bot TEXT PRIMARY KEY, offset INTEGER NOT NULL);
        """)

    def entry(self, job: ScheduledJob):
        return self.connection.execute(
            "SELECT * FROM schedule_entries WHERE config=? AND profile=? AND task_id=?", job.key).fetchone()

    def sync(self, job: ScheduledJob, now: datetime) -> None:
        row = self.entry(job)
        if row is None or row["fingerprint"] != job.fingerprint:
            with self.connection:
                self.connection.execute("""
                    INSERT INTO schedule_entries (config, profile, task_id, fingerprint, next_run_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(config, profile, task_id) DO UPDATE SET
                        fingerprint=excluded.fingerprint, next_run_at=excluded.next_run_at,
                        status='pending', run_id=NULL, error=NULL
                """, (*job.key, job.fingerprint, _timestamp(job.recurrence.next_run(now, initial=True))))

    def recover(self) -> None:
        # Called only while the exclusive scheduler lock is held.
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET status='interrupted',
                error='Scheduler stopped before recording completion' WHERE status='running'""")
            self.connection.execute("UPDATE schedule_entries SET status='failed' WHERE status='suspended'")
            self.connection.execute("""UPDATE scheduled_runs SET status='interrupted', finished_at=?,
                error='Scheduler stopped before recording completion' WHERE status='running'""", (_timestamp(utcnow()),))

    def suspend(self, job: ScheduledJob, error: str) -> None:
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET status='suspended', error=?
                WHERE config=? AND profile=? AND task_id=?""", (error, *job.key))

    def start(self, job: ScheduledJob, now: datetime) -> None:
        # Keep the workflow ID and sampled interval when resuming an occurrence.
        row = self.entry(job)
        resuming = row["status"] in ("interrupted", "cancelled")
        run_id = row["run_id"] if resuming else None
        run_id = run_id or uuid4().hex
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET next_run_at=?, last_attempt_at=?,
                status='running', run_id=?, error=NULL WHERE config=? AND profile=? AND task_id=?""",
                (row["next_run_at"] if resuming else _timestamp(job.recurrence.next_run(now)),
                 row["last_attempt_at"] if resuming else _timestamp(now), run_id, *job.key))
            self.connection.execute("""INSERT INTO scheduled_runs
                (config, profile, task_id, started_at, status, run_id) VALUES (?, ?, ?, ?, 'running', ?)""",
                (*job.key, _timestamp(now), run_id))

    def interrupt(self, job: ScheduledJob, now: datetime) -> None:
        """Save a clean shutdown without discarding the workflow checkpoint."""
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET status='cancelled', error='Cancelled'
                WHERE config=? AND profile=? AND task_id=?""", job.key)
            self.connection.execute("""UPDATE scheduled_runs SET status='cancelled', finished_at=?, error='Cancelled'
                WHERE config=? AND profile=? AND task_id=? AND status='running'""", (_timestamp(now), *job.key))

    def finish(self, job: ScheduledJob, now: datetime, status: str, *, run_id=None, error=None) -> None:
        if job.recurrence.type == "interval":
            row = self.entry(job)
            # Reuse the wait sampled and committed at start, anchoring it to
            # completion without drawing a second tolerance for this occurrence.
            delay = datetime.fromisoformat(row["next_run_at"]) - datetime.fromisoformat(row["last_attempt_at"])
            next_run = now + delay
        else:
            next_run = job.recurrence.next_run(now)
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET next_run_at=?, status=?, run_id=?, error=?,
                last_success_at=CASE WHEN ?='success' THEN ? ELSE last_success_at END
                WHERE config=? AND profile=? AND task_id=?""",
                (_timestamp(next_run), status, run_id, error, status, _timestamp(now), *job.key))
            self.connection.execute("""UPDATE scheduled_runs SET finished_at=?, status=?, run_id=?, error=?
                WHERE id=(SELECT id FROM scheduled_runs WHERE config=? AND profile=? AND task_id=?
                    AND status='running' ORDER BY id DESC LIMIT 1)""",
                (_timestamp(now), status, run_id, error, *job.key))


@contextmanager
def scheduler_lock(path: str | Path):
    """Only one scheduler process may execute against a particular state database."""
    import fcntl

    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".scheduler.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Another scheduler is already using {path}.") from error
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def schedule_plan(jobs: list[ScheduledJob], path: str | Path, *, now: datetime | None = None) -> list[dict]:
    """Read persisted due times without creating files, tables, or history."""
    now = now or utcnow()
    path = Path(path).expanduser().resolve()
    connection = None
    entries = {}
    try:
        if path.exists():
            connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedule_entries'").fetchone()
            if exists:
                entries = {(row["config"], row["profile"], row["task_id"]): row
                           for row in connection.execute("SELECT * FROM schedule_entries")}
        result = []
        for job in jobs:
            row = entries.get(job.key)
            next_run = (datetime.fromisoformat(row["next_run_at"])
                        if row is not None and row["fingerprint"] == job.fingerprint
                        else job.recurrence.next_run(now, initial=True))
            matching = row is not None and row["fingerprint"] == job.fingerprint
            suspended = matching and row["status"] == "suspended"
            resuming = matching and row["status"] in ("running", "interrupted", "cancelled")
            result.append({"profile": job.profile.name, "scheme": job.scheme, "id": job.id,
                           "schedule": job.recurrence.as_dict(), "workflow": asdict(job.workflow),
                           "telegram_updates": asdict(job.telegram_updates),
                           "next_run_at": _timestamp(next_run), "due": (resuming or next_run <= now) and not suspended,
                           "resuming": resuming,
                           "suspended": suspended,
                           "error": row["error"] if row is not None else None,
                           "last_success_at": row["last_success_at"] if row is not None else None,
                           "last_status": row["status"] if row is not None else None})
        return result
    finally:
        if connection is not None:
            connection.close()


def _execution_result(summary, job):
    """Reduce a workflow summary or a direct task dictionary to one job outcome."""
    if isinstance(summary, dict):
        return normalize_task_result(summary), summary.get("run_id"), set()
    run_id = summary.run_id
    failed = [result for result in getattr(summary, "results", {}).get(job.profile.name, {}).values()
              if result["status"] == "failed"]
    error = "; ".join(result["error"] for result in failed)
    if summary.status != "success" and not error:
        error = getattr(summary, "error", "") or f"Workflow failed; inspect history for run {run_id}."
    return (TaskResult(success=summary.status == "success", error=error), run_id,
            {result["task"] for result in failed})


async def run_scheduler(jobs, execute, state: ScheduleStore, *, poll_seconds=30, once=False, clock=utcnow) -> int:
    """Run each due job once per scan; a failure never prevents another job from running."""
    state.recover()
    for job in jobs:
        state.sync(job, clock())
    # Finish interrupted work before starting other due occurrences.
    jobs = sorted(jobs, key=lambda job: state.entry(job)["status"] not in ("interrupted", "cancelled"))
    suspended_tasks = {}
    failures = 0
    while True:
        for job in jobs:
            blocked = next((suspended_tasks[(job.profile.name, step.task)] for step in job.workflow.steps
                            if (job.profile.name, step.task) in suspended_tasks), None)
            if blocked is not None:
                state.suspend(job, blocked)
                continue
            now = clock()
            row = state.entry(job)
            if row["status"] not in ("interrupted", "cancelled") and datetime.fromisoformat(row["next_run_at"]) > now:
                continue
            state.start(job, now)
            print(f"[{job.profile.name}] Scheduled task: {job.id}", flush=True)
            if job.telegram_updates.task_start:
                await notify_scheduler_event(job.profile, job.id, "task_start")
            try:
                summary = await execute(job)
                result, run_id, failed_tasks = _execution_result(summary, job)
            except asyncio.CancelledError:
                state.interrupt(job, clock())
                raise
            except Exception as error:
                message = ((str(error) or type(error).__name__) if isinstance(error, NeedsAttention)
                           else f"{type(error).__name__}: {error}")
                result, run_id, failed_tasks = TaskResult(success=False, error=message), None, set()
            state.finish(job, clock(), result.status, run_id=run_id, error=result.error or None)
            print(json.dumps({"profile": job.profile.name, "task": job.id,
                              "result": {"success": result.success, "error": result.error}}), flush=True)
            if not result.success:
                failures += 1
                state.suspend(job, result.error)
                for task in failed_tasks or {step.task for step in job.workflow.steps}:
                    suspended_tasks[(job.profile.name, task)] = result.error
                print(f"[{job.profile.name}] {job.id}: {result.error} "
                      "(suspended until scheduler restart)", file=sys.stderr, flush=True)
                if job.telegram_updates.task_errors:
                    await notify_scheduler_event(job.profile, job.id, "task_errors", success=False, error=result.error)
            if job.telegram_updates.Task_finish:
                await notify_scheduler_event(job.profile, job.id, "Task_finish",
                                             success=result.success, error=result.error)
        if once:
            return failures
        await asyncio.sleep(poll_seconds)
