"""Session scheduling with persistent recurrence and bounded profile concurrency."""

import asyncio
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .schedule_config import ScheduledJob, utcnow
from .schedule_management import discontinued_schedules
from .models import NeedsAttention, SignInRequired, TaskResult, normalize_task_result
from .telegram.notifications import deliver_sign_in_notices, notify_scheduler_event
from .state import StateStore
from .execution_policy import ProfileInUse, execution_policy, restriction
from .workflows import task_platform


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


class ScheduleStore(StateStore):
    def __init__(self, path: str | Path | None = None):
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
            CREATE TABLE IF NOT EXISTS scheduler_notices (
                config TEXT NOT NULL, profile TEXT NOT NULL, task_id TEXT NOT NULL,
                occurrence_at TEXT NOT NULL, error TEXT NOT NULL,
                PRIMARY KEY (config, profile, task_id, occurrence_at)
            );
            CREATE TABLE IF NOT EXISTS scheduler_notice_delivery (
                config TEXT NOT NULL, profile TEXT NOT NULL, task_id TEXT NOT NULL,
                occurrence_at TEXT NOT NULL, delivered_at TEXT NOT NULL,
                PRIMARY KEY (config, profile, task_id, occurrence_at)
            );
            CREATE TABLE IF NOT EXISTS discontinued_schedules (
                config TEXT PRIMARY KEY, discontinued_at TEXT NOT NULL
            );
        """)
        # An install and a scheduler startup can encounter the same older schema.
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.connection.execute("PRAGMA table_info(schedule_entries)")}
            for column in ("occurrence_at", "stop_at"):
                if column not in columns:
                    self.connection.execute(f"ALTER TABLE schedule_entries ADD COLUMN {column} TEXT")
            if "attempts" not in columns:
                self.connection.execute("ALTER TABLE schedule_entries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "retry_at" not in columns:
                self.connection.execute("ALTER TABLE schedule_entries ADD COLUMN retry_at TEXT")
            self.connection.execute("CREATE TABLE IF NOT EXISTS execution_start_limits "
                                    "(resource TEXT PRIMARY KEY, next_start_at TEXT NOT NULL)")

    def discontinued_at(self, source):
        row = self.connection.execute("SELECT discontinued_at FROM discontinued_schedules WHERE config=?", (source,)).fetchone()
        if row is None and self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='auto_schedule_days' AND type='table'").fetchone():
            row = self.connection.execute("""SELECT d.discontinued_at FROM discontinued_schedules d
                JOIN auto_schedule_days a ON a.config=d.config WHERE a.execution_source=?""", (source,)).fetchone()
        return row[0] if row else None

    def entry(self, job: ScheduledJob):
        return self.connection.execute(
            "SELECT * FROM schedule_entries WHERE config=? AND profile=? AND task_id=?", job.key).fetchone()

    def rate_resources(self, job):
        policy = execution_policy(job.profile)
        return {"profile:" + str(job.profile.user_data_dir.resolve()): policy.min_profile_interval_seconds,
                **{"platform:" + task_platform(step.task): policy.min_platform_interval_seconds
                   for step in job.workflow.steps if step.task != "vpnCheck"}}

    def rate_wait(self, job, now):
        waits = [0]
        for resource in self.rate_resources(job):
            row = self.connection.execute("SELECT next_start_at FROM execution_start_limits WHERE resource=?", (resource,)).fetchone()
            if row:
                waits.append((datetime.fromisoformat(row[0]) - now).total_seconds())
        return max(waits)

    def reserve_rate_start(self, job, now):
        with self.connection:
            for resource, seconds in self.rate_resources(job).items():
                self.connection.execute("INSERT INTO execution_start_limits VALUES (?, ?) "
                                        "ON CONFLICT(resource) DO UPDATE SET next_start_at=excluded.next_start_at",
                                        (resource, _timestamp(now + timedelta(seconds=seconds))))

    def sync(self, job: ScheduledJob, now: datetime) -> None:
        row = self.entry(job)
        if row is None or row["fingerprint"] != job.fingerprint:
            with self.connection:
                self.connection.execute("""
                    INSERT INTO schedule_entries (config, profile, task_id, fingerprint, next_run_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(config, profile, task_id) DO UPDATE SET
                        fingerprint=excluded.fingerprint, next_run_at=excluded.next_run_at,
                        status='pending', run_id=NULL, error=NULL, occurrence_at=NULL, stop_at=NULL, attempts=0, retry_at=NULL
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
        occurrence = ((row["occurrence_at"] or row["last_attempt_at"] or row["next_run_at"])
                      if resuming else row["next_run_at"])
        stop_at = (row["stop_at"] if resuming else None)
        if stop_at is None:
            cutoff = job.recurrence.stop_for(datetime.fromisoformat(occurrence))
            stop_at = _timestamp(cutoff) if cutoff is not None else None
        with self.connection:
            self.connection.execute("""UPDATE schedule_entries SET next_run_at=?, last_attempt_at=?,
                status='running', run_id=?, error=NULL, occurrence_at=?, stop_at=?,
                attempts=CASE WHEN ? THEN attempts+1 ELSE 1 END, retry_at=NULL
                WHERE config=? AND profile=? AND task_id=?""",
                (row["next_run_at"] if resuming else _timestamp(job.recurrence.next_run(now)),
                 row["last_attempt_at"] if resuming else _timestamp(now), run_id, occurrence, stop_at, resuming, *job.key))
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

    def finish_sign_in_occurrence(self, job, now, reason, artifact_root, *, detected=False, attention=False):
        """Close this due occurrence and advance its timer, including after a crash."""
        run_id = self.entry(job)["run_id"]
        name, workflow = job.profile.name, job.workflow
        saved = self.workflow_checkpoint(run_id, workflow, [job.profile])
        if saved is not None and saved["status"] == "success":
            # The job finished before another run paused this profile.
            self.finish(job, now, "success", run_id=run_id)
            return "success"
        if saved is None:
            self.begin_run(run_id, workflow, [job.profile], Path(artifact_root).expanduser().resolve() / run_id)
        if detected and not self.sign_in_failure(run_id, name):
            # Direct task executors can report sign-in without using the workflow runner.
            step = workflow.steps[0]
            if attention:
                self.require_attention(run_id, name, workflow.name, step.id, step.task, reason)
            else:
                self.require_sign_in(run_id, name, workflow.name, step.id, step.task, reason)
        self.skip_sign_in_steps(run_id, name, workflow.name, reason)
        failed = self.connection.execute("SELECT 1 FROM step_runs WHERE run_id=? AND status='failed' LIMIT 1",
                                         (run_id,)).fetchone()
        status = "failed" if failed else "skipped"
        if saved is None or saved["status"] != status:
            self.finish_profile(run_id, name, status, reason)
            self.finish_run(run_id, status)
        self.finish(job, now, status, run_id=run_id, error=reason)
        return status

    def retry(self, job: ScheduledJob, now: datetime, error: str) -> None:
        row = self.entry(job)
        run_id = row["run_id"]
        retry_at = now + timedelta(seconds=execution_policy(job.profile).retry_delay(row["attempts"]))
        with self.connection:
            self.connection.execute("UPDATE schedule_entries SET status='interrupted', error=?, retry_at=? "
                                    "WHERE config=? AND profile=? AND task_id=?", (error, _timestamp(retry_at), *job.key))
            self.connection.execute("UPDATE scheduled_runs SET status='retrying', finished_at=?, error=? "
                                    "WHERE config=? AND profile=? AND task_id=? AND status='running'",
                                    (_timestamp(now), error, *job.key))
            self.connection.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id=?", (run_id,))
            self.connection.execute("UPDATE profile_runs SET status='pending', finished_at=NULL, error=NULL "
                                    "WHERE run_id=? AND status='failed'", (run_id,))
            self.connection.execute("UPDATE step_runs SET status='pending', finished_at=NULL, error=NULL "
                                    "WHERE run_id=? AND status='failed'", (run_id,))

    def defer_busy(self, job, now, reason):
        with self.connection:
            self.connection.execute("UPDATE schedule_entries SET status='interrupted', error=?, retry_at=?, "
                                    "attempts=MAX(0, attempts-1) WHERE config=? AND profile=? AND task_id=?",
                                    (reason, _timestamp(now + timedelta(seconds=5)), *job.key))
            self.connection.execute("UPDATE scheduled_runs SET status='deferred', finished_at=?, error=? "
                                    "WHERE config=? AND profile=? AND task_id=? AND status='running'",
                                    (_timestamp(now), reason, *job.key))

    def _queue_notice(self, job, occurrence, error):
        key = (*job.key, occurrence)
        self.connection.execute("INSERT OR IGNORE INTO scheduler_notices "
                                "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM scheduler_notice_delivery "
                                "WHERE config=? AND profile=? AND task_id=? AND occurrence_at=?)",
                                (*key, error, *key))

    def queue_notice(self, job, error):
        with self.connection:
            self._queue_notice(job, self.entry(job)["occurrence_at"], error)

    def finish(self, job: ScheduledJob, now: datetime, status: str, *, run_id=None, error=None, notice=None) -> None:
        row = self.entry(job)
        if job.recurrence.type == "interval":
            row = self.entry(job)
            # Reuse the wait sampled and committed at start, anchoring it to
            # completion without drawing a second tolerance for this occurrence.
            delay = datetime.fromisoformat(row["next_run_at"]) - datetime.fromisoformat(row["last_attempt_at"])
            next_run = now + delay
        else:
            next_run = job.recurrence.next_run(now)
            if status in ("unfinished", "completed_late") and job.recurrence.stop_time is not None:
                active = job.recurrence.next_run(now, initial=True)
                if active > datetime.fromisoformat(row["occurrence_at"]) and active <= now < job.recurrence.stop_for(active):
                    next_run = active
        with self.connection:
            if notice or status == "unfinished":
                self._queue_notice(job, row["occurrence_at"], notice or error)
            self.connection.execute("""UPDATE schedule_entries SET next_run_at=?, status=?, run_id=?, error=?,
                last_success_at=CASE WHEN ? IN ('success', 'completed_late') THEN ? ELSE last_success_at END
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


def schedule_plan(jobs: list[ScheduledJob], path: str | Path, *, now: datetime | None = None, fresh=False) -> list[dict]:
    """Read persisted due times without creating files, tables, or history."""
    now = now or utcnow()
    path = Path(path).expanduser().resolve()
    connection = None
    entries = {}
    try:
        if path.exists() and not fresh:
            connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedule_entries'").fetchone()
            if exists:
                entries = {(row["config"], row["profile"], row["task_id"]): row
                           for row in connection.execute("SELECT * FROM schedule_entries")}
        discontinued = discontinued_schedules(connection)
        result = []
        for job in jobs:
            row = entries.get(job.key)
            next_run = (datetime.fromisoformat(row["next_run_at"])
                        if row is not None and row["fingerprint"] == job.fingerprint
                        else job.recurrence.next_run(now, initial=True))
            matching = row is not None and row["fingerprint"] == job.fingerprint
            suspended = matching and row["status"] == "suspended"
            resuming = matching and row["status"] in ("running", "interrupted", "cancelled")
            occurrence = (datetime.fromisoformat(row["occurrence_at"])
                          if resuming and "occurrence_at" in row.keys() and row["occurrence_at"] else next_run)
            stop_at = job.recurrence.stop_for(occurrence)
            if resuming and "stop_at" in row.keys() and row["stop_at"]:
                stop_at = datetime.fromisoformat(row["stop_at"])
            result.append({"profile": job.profile.name, "scheme": job.scheme, "id": job.id,
                           "schedule": job.recurrence.as_dict(), "workflow": asdict(job.workflow),
                           "telegram_updates": asdict(job.telegram_updates),
                           "next_run_at": _timestamp(next_run), "due": (resuming or next_run <= now) and not suspended
                           and job.source not in discontinued,
                           "discontinued": job.source in discontinued,
                           "resuming": resuming,
                           "stop_at": _timestamp(stop_at) if stop_at is not None else None,
                           "expired": stop_at is not None and now >= stop_at,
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
    if summary.status not in ("success", "skipped") and not error:
        error = getattr(summary, "error", "") or f"Workflow failed; inspect history for run {run_id}."
    result = (TaskResult(status="skipped") if summary.status == "skipped"
              else TaskResult(success=summary.status == "success", error=error))
    result["unfinished"] = getattr(summary, "unfinished", False)
    return result, run_id, {result["task"] for result in failed}


async def _deliver_pending_notices(state, jobs):
    lookup = {job.key: job for job in jobs}
    for row in state.connection.execute("SELECT * FROM scheduler_notices").fetchall():
        key = row["config"], row["profile"], row["task_id"]
        job = lookup.get(key)
        if job is not None and await notify_scheduler_event(job.profile, job.id, "workflow_unfinished",
                                                            success=False, error=row["error"]):
            with state.connection:
                state.connection.execute("INSERT OR IGNORE INTO scheduler_notice_delivery VALUES (?, ?, ?, ?, ?)",
                                         (*key, row["occurrence_at"], _timestamp(utcnow())))
                state.connection.execute("DELETE FROM scheduler_notices WHERE config=? AND profile=? "
                                         "AND task_id=? AND occurrence_at=?", (*key, row["occurrence_at"]))


async def _run_scheduled_job(job, execute, state, suspended_tasks, clock, artifact_root, notices):
    """Run one claimed profile occurrence, preserving retries and checkpoints."""
    failures = 0
    pause = state.sign_in_reason(job.profile.name)
    blocked = next((suspended_tasks[(job.profile.name, step.task)] for step in job.workflow.steps
                    if (job.profile.name, step.task) in suspended_tasks), None)
    if blocked is not None and not pause:
        state.suspend(job, blocked)
        return failures
    now = clock()
    row = state.entry(job)
    state.start(job, now)
    active = state.entry(job)
    stop_at = datetime.fromisoformat(active["stop_at"]) if active["stop_at"] else None
    saved_run = state.connection.execute("SELECT status FROM runs WHERE id=?", (active["run_id"],)).fetchone()
    completed = saved_run is not None and saved_run["status"] in ("success", "skipped")
    sign_in_failure = state.sign_in_failure(active["run_id"], job.profile.name)
    if sign_in_failure or pause:
        status = state.finish_sign_in_occurrence(job, now, sign_in_failure or pause, artifact_root)
        failures += status == "failed"
        await deliver_sign_in_notices(state)
        return failures
    expired = stop_at is not None and now >= stop_at and not completed
    overdue_recovery = expired
    if overdue_recovery:
        state.queue_notice(job, f"Workflow {job.workflow.name!r} could not finalize properly before "
                           f"stop_time {stop_at.isoformat()}; the cutoff had passed when recovery began.")
        await notices()
    print(f"[{job.profile.name}] Scheduled task: {job.id}", flush=True)
    if job.telegram_updates.task_start and not expired:
        await notify_scheduler_event(job.profile, job.id, "task_start")
    try:
        summary = await execute(job)
        result, run_id, failed_tasks = _execution_result(summary, job)
        run_id = run_id or active["run_id"]
    except asyncio.CancelledError:
        state.interrupt(job, clock())
        raise
    except Exception as error:
        message = ((str(error) or type(error).__name__) if isinstance(error, NeedsAttention)
                   else f"{type(error).__name__}: {error}")
        result, run_id, failed_tasks = TaskResult(success=False, error=message), None, set()
        if isinstance(error, SignInRequired):
            result["sign_in_required"] = True
        result["needs_attention"] = isinstance(error, NeedsAttention) and not isinstance(error, ProfileInUse)
        result["profile_busy"] = isinstance(error, ProfileInUse)
    if result.get("profile_busy"):
        state.defer_busy(job, clock(), result.error)
        return 0
    blocked = restriction(result.error) if not result.success else None
    if result.get("needs_attention") or blocked is not None:
        state.pause_profile(job.profile.name, result.error, blocked.kind if blocked else "attention")
        state.finish_sign_in_occurrence(job, clock(), result.error, artifact_root, detected=True, attention=True)
        await deliver_sign_in_notices(state)
        if job.telegram_updates.task_errors:
            await notify_scheduler_event(job.profile, job.id, "task_errors", success=False, error=result.error)
        if job.telegram_updates.Task_finish:
            await notify_scheduler_event(job.profile, job.id, "Task_finish", success=False, error=result.error)
        return 1
    sign_in_failure = state.sign_in_failure(active["run_id"], job.profile.name)
    if sign_in_failure or result.get("sign_in_required"):
        state.finish_sign_in_occurrence(job, clock(), sign_in_failure or result.error, artifact_root,
                                        detected=True)
        failures += 1
        await deliver_sign_in_notices(state)
        return failures
    expired = expired or result.get("unfinished", False)
    if (not result.success and not expired and stop_at is not None
            and state.sign_in_reason(job.profile.name) is None
            and active["attempts"] < execution_policy(job.profile).max_attempts):
        failures += 1
        state.retry(job, clock(), result.error)
        print(f"[{job.profile.name}] {job.id}: retrying before stop_time {stop_at.isoformat()}: {result.error}",
              file=sys.stderr, flush=True)
        if job.telegram_updates.task_errors and row["error"] != result.error:
            await notify_scheduler_event(job.profile, job.id, "task_errors", success=False, error=result.error)
        return failures
    if expired:
        cutoff = stop_at.isoformat() if stop_at is not None else "the configured cutoff"
        reason = f"Workflow {job.workflow.name!r} could not finalize properly: stop_time {cutoff} has passed."
        if result.error and reason not in result.error:
            reason += f" {result.error}"
        if not overdue_recovery or not result.success:
            result = TaskResult(success=False, error=reason)
    status = ("completed_late" if overdue_recovery and result.success
              else "unfinished" if expired else result.status)
    state.finish(job, clock(), status, run_id=run_id, error=result.error or None,
                 notice=reason if expired else None)
    print(json.dumps({"profile": job.profile.name, "task": job.id,
                      "result": {"success": result.success, "error": result.error}}), flush=True)
    if expired:
        if not result.success:
            failures += 1
        await notices()
    elif not result.success:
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
    return failures


async def run_scheduler(jobs, execute, state: ScheduleStore, *, poll_seconds=30, once=False, clock=utcnow,
                        artifact_root="artifacts", max_concurrent=2) -> int:
    """Run independent profiles concurrently, with one active job per profile.

    One-shot mode drains the jobs due at startup, each at most once. Continuous
    mode keeps scanning while jobs run, and never retries a job twice per scan.
    """
    if type(max_concurrent) is not int or max_concurrent < 1:
        raise ValueError("max_concurrent must be a positive integer.")
    if not jobs:
        return 0
    jobs = [job for job in jobs if state.discontinued_at(job.source) is None]
    if not jobs:
        return 0
    state.recover()
    for job in jobs:
        state.sync(job, clock())
    jobs = sorted(jobs, key=lambda job: state.entry(job)["status"] not in ("interrupted", "cancelled"))
    def due(job):
        if state.discontinued_at(job.source) is not None:
            return False
        row = state.entry(job)
        if row["retry_at"] and datetime.fromisoformat(row["retry_at"]) > clock():
            return False
        return (row["status"] in ("interrupted", "cancelled")
                or datetime.fromisoformat(row["next_run_at"]) <= clock())
    once_due = {job.key for job in jobs if due(job)} if once else None
    suspended_tasks = {}
    active, held, attempted = {}, set(), set()
    failures = 0
    loop = asyncio.get_running_loop()
    next_poll = loop.time() + poll_seconds
    notice_lock = asyncio.Lock()

    async def notices():
        # Several finishing jobs can queue notices at once; send each once.
        async with notice_lock:
            await _deliver_pending_notices(state, jobs)

    async def run_job(job):
        try:
            return await _run_scheduled_job(job, execute, state, suspended_tasks, clock, artifact_root, notices)
        except asyncio.CancelledError:
            if state.entry(job)["status"] == "running":
                state.interrupt(job, clock())
            raise

    try:
        while True:
            for task in list(active):
                if task.done():
                    _, resources = active.pop(task)
                    held.difference_update(resources)
                    failures += task.result()
            if not active and all(state.discontinued_at(job.source) is not None for job in jobs):
                return failures
            await deliver_sign_in_notices(state)
            await notices()
            rate_waits = []
            for job in jobs:
                if len(active) >= max_concurrent:
                    break
                resources = {("profile", job.profile.name), ("browser_data", str(job.profile.user_data_dir.resolve()))}
                if job.key in attempted or held.intersection(resources):
                    continue
                if (once_due is not None and job.key not in once_due) or not due(job):
                    continue
                wait = state.rate_wait(job, clock())
                if wait > 0:
                    rate_waits.append(wait)
                    continue
                attempted.add(job.key)
                held.update(resources)
                state.reserve_rate_start(job, clock())
                task = asyncio.create_task(run_job(job), name=f"schedule:{job.profile.name}:{job.id}")
                active[task] = job, resources
            if active:
                timeout = (min(rate_waits) if rate_waits else None) if once else min([max(0, next_poll - loop.time()), *rate_waits])
                await asyncio.wait(active, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not once and loop.time() >= next_poll:
                    attempted = {job.key for job, _ in active.values()}
                    next_poll = loop.time() + poll_seconds
            elif once:
                if rate_waits:
                    await asyncio.sleep(min(rate_waits))
                    continue
                return failures
            else:
                await asyncio.sleep(min([poll_seconds, *rate_waits]))
                attempted.clear()
                next_poll = loop.time() + poll_seconds
    finally:
        for task in active:
            if not task.done():
                task.cancel()
        # Keep SQLite and the scheduler lock open until every worker has closed
        # its browser, VPN and desktop and recorded its cancellation.
        if active:
            cleanup = asyncio.gather(*active, return_exceptions=True)
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError
