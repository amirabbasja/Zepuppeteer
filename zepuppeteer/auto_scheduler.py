"""Plan daily activity once, persist it, and execute the saved sessions."""

import asyncio
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import random
import sqlite3
from zoneinfo import ZoneInfo

from .models import Profile
from .telegram.notifications import deliver_sign_in_notices, message_chunks, notify_daily_schedule
from .telegram.schedule_display import format_daily_schedule
from .schedule_config import ScheduledJob, TelegramUpdates, utcnow
from .schedule_management import discontinued_schedules, remove_saved_schedule
from .session_scheduler import ScheduleStore, _deliver_pending_notices, _run_scheduled_job, _timestamp
from .workflows import parse_workflow


@dataclass(frozen=True)
class PlannedSession:
    zone: ZoneInfo
    start: datetime
    stop: datetime
    minutes: int
    type: str = "auto"
    stop_time: None = None
    parts: int = 1

    def next_run(self, now, *, initial=False):
        return self.start if initial else self.stop

    def stop_for(self, occurrence):
        return self.stop

    def as_dict(self):
        return {"type": "auto", "timezone": self.zone.key, "minutes": self.minutes,
                "start_at": _timestamp(self.start), "stop_at": _timestamp(self.stop)}


def plan_day(requirements, day: date, *, max_concurrent=2, rng=None):
    """Split sampled daily budgets into full sessions on a UTC minute grid.

    Backtracking keeps flexible sessions from crowding out narrow windows. The
    profile and browser-data constraints match the executor's exclusive leases.
    Each part gets an equal share of the budget and its own slice of the window,
    with leftover whole minutes assigned to the earliest parts.
    """
    if type(max_concurrent) is not int or max_concurrent < 1:
        raise ValueError("max_concurrent must be a positive integer.")
    if not requirements:
        raise ValueError("No enabled auto_scheduler tasks.")
    rng = rng or random.SystemRandom()
    zone = requirements[0].recurrence.zone
    if any(job.recurrence.zone != zone or job.source != requirements[0].source for job in requirements):
        raise ValueError("A daily plan requires one configuration and timezone.")
    midnight = datetime.combine(day, time(), zone).astimezone(timezone.utc)
    tomorrow = datetime.combine(day + timedelta(days=1), time(), zone).astimezone(timezone.utc)
    day_minutes = int((tomorrow - midnight).total_seconds() // 60)
    entries = []
    resources = []
    windows = []
    durations = []
    sessions = []
    for job in requirements:
        start, stop = job.recurrence.window(day)
        minutes = rng.randint(*job.recurrence.daily_minutes)
        lower = int((start - midnight).total_seconds() // 60)
        upper = int((stop - midnight).total_seconds() // 60)
        if not 0 <= lower < upper <= day_minutes or minutes > upper - lower:
            raise ValueError(f"{job.profile.name}/{job.id}: {minutes} minutes do not fit the activity window on {day}.")
        parts = job.recurrence.parts
        if type(parts) is not int or not 1 <= parts <= minutes:
            raise ValueError(f"{job.profile.name}/{job.id}: parts must leave at least one minute per session.")
        window_minutes, window_remainder = divmod(upper - lower, parts)
        part_minutes, minute_remainder = divmod(minutes, parts)
        for part in range(parts):
            part_lower = lower + part * window_minutes + min(part, window_remainder)
            part_upper = part_lower + window_minutes + (part < window_remainder)
            windows.append((part_lower, part_upper))
            durations.append(part_minutes + (part < minute_remainder))
            resources.append({("profile", job.profile.name), ("browser", str(job.profile.user_data_dir.resolve()))})
            sessions.append((job, part + 1, parts))

    # Detect overload before searching, including groups sharing browser data.
    groups = [(list(range(len(sessions))), max_concurrent)]
    for resource in set().union(*resources):
        groups.append(([i for i, held in enumerate(resources) if resource in held], 1))
    for indices, capacity in groups:
        by_start = {}
        for index in indices:
            by_start.setdefault(windows[index][0], []).append(index)
        by_stop = {}
        for lower in sorted(by_start, reverse=True):
            for index in by_start[lower]:
                upper = windows[index][1]
                by_stop[upper] = by_stop.get(upper, 0) + durations[index]
            demand = 0
            for upper in sorted(by_stop):
                demand += by_stop[upper]
                if demand > (upper - lower) * capacity:
                    raise ValueError(f"Daily budgets cannot fit the activity windows on {day}; reduce minutes or widen windows.")

    usage = [0] * day_minutes
    resource_usage = {resource: [0] * day_minutes for resource in set().union(*resources)}
    allocations = {}
    nodes = 0

    def candidates(index):
        lower, upper = windows[index]
        duration = durations[index]
        blocked = [0]
        occupied = [resource_usage[resource] for resource in resources[index]]
        for minute in range(lower, upper):
            conflict = usage[minute] >= max_concurrent or any(counts[minute] for counts in occupied)
            blocked.append(blocked[-1] + int(conflict))
        return [start for start in range(lower, upper - duration + 1)
                if blocked[start + duration - lower] == blocked[start - lower]]

    def choose(remaining):
        nonlocal nodes
        nodes += 1
        if nodes > 100_000:
            raise ValueError("Daily planning search limit reached; use wider activity windows or fewer assignments.")
        index, starts = min(((i, candidates(i)) for i in remaining), key=lambda choice: len(choice[1]))
        rng.shuffle(starts)
        return index, iter(starts), [i for i in remaining if i != index]

    def occupy(index, start, change):
        for minute in range(start, start + durations[index]):
            usage[minute] += change
            for resource in resources[index]:
                resource_usage[resource][minute] += change

    # An explicit search stack also handles hundreds of parts without hitting
    # Python's recursion limit, including one-minute parts throughout a full day.
    search = [choose(list(range(len(sessions))))]
    while search:
        index, starts, remaining = search[-1]
        if index in allocations:
            occupy(index, allocations.pop(index), -1)
        start = next(starts, None)
        if start is None:
            search.pop()
            continue
        allocations[index] = start
        occupy(index, start, 1)
        if not remaining:
            break
        search.append(choose(remaining))
    else:
        raise ValueError(f"Sampled daily budgets cannot fit the activity windows on {day}.")
    source = requirements[0].source
    execution_source = f"auto_scheduler:{source}:{day.isoformat()}"
    for index, (job, part, parts) in enumerate(sessions):
        start = midnight + timedelta(minutes=allocations[index])
        # ':' cannot occur in configured task IDs, keeping generated IDs distinct
        # from other assignments as well as from this assignment's other parts.
        session_id = job.id if parts == 1 else f"{job.id}:part-{part}"
        entries.append({"profile": asdict(job.profile), "id": session_id, "task_id": job.id,
                        "part": part, "parts": parts, "scheme": job.scheme,
                        "workflow": asdict(job.workflow), "telegram_updates": asdict(job.telegram_updates),
                        "requirement": job.recurrence.as_dict(), "minutes": durations[index],
                        "start_at": _timestamp(start), "stop_at": _timestamp(start + timedelta(minutes=durations[index]))})
    entries.sort(key=lambda entry: (entry["start_at"], entry["profile"]["name"], entry["id"]))
    return {"version": 1, "config": source, "execution_source": execution_source, "day": day.isoformat(),
            "timezone": zone.key, "starts_at": _timestamp(midnight), "ends_at": _timestamp(tomorrow),
            "max_concurrent": max_concurrent, "entries": entries}


def planned_jobs(plan):
    jobs = []
    for entry in plan["entries"]:
        data = dict(entry["profile"])
        data["user_data_dir"] = Path(data["user_data_dir"])
        data["manifest_path"] = Path(data["manifest_path"]) if data.get("manifest_path") else None
        data["tags"] = tuple(data.get("tags", ()))
        recurrence = PlannedSession(ZoneInfo(plan["timezone"]), datetime.fromisoformat(entry["start_at"]),
                                    datetime.fromisoformat(entry["stop_at"]), entry["minutes"], parts=entry.get("parts", 1))
        workflow = dict(entry["workflow"])
        workflow["steps"] = list(workflow["steps"])
        jobs.append(ScheduledJob(plan["execution_source"], Profile(**data), entry["scheme"], entry["id"],
                                 recurrence, parse_workflow(workflow), TelegramUpdates(**entry["telegram_updates"])))
    return jobs


def _saved_day(connection, source, now):
    now = now.astimezone(timezone.utc)
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_schedule_days'").fetchone()
    if not exists:
        return None
    row = connection.execute("SELECT plan_json FROM auto_schedule_days WHERE config=? AND starts_at<=? AND ends_at>?",
                             (source, _timestamp(now), _timestamp(now))).fetchone()
    return json.loads(row[0]) if row else None


class AutoScheduleStore(ScheduleStore):
    def __init__(self, path=None):
        super().__init__(path)
        self.connection.execute("""CREATE TABLE IF NOT EXISTS auto_schedule_days (
            config TEXT NOT NULL, day TEXT NOT NULL, starts_at TEXT NOT NULL, ends_at TEXT NOT NULL,
            execution_source TEXT NOT NULL UNIQUE, plan_json TEXT NOT NULL,
            PRIMARY KEY (config, day))""")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS auto_schedule_messages (
            config TEXT NOT NULL, profiles TEXT NOT NULL, part INTEGER NOT NULL,
            message TEXT NOT NULL, delivered_at TEXT, retry_at TEXT NOT NULL,
            PRIMARY KEY (config, profiles, part))""")

    def queue_day_summary(self, plan, selected_profiles, now):
        """Snapshot one summary per saved plan and selected set of profiles."""
        names = sorted({entry["profile"]["name"] for entry in plan["entries"]
                        if selected_profiles is None or entry["profile"]["name"] in selected_profiles})
        if not names:
            return None
        scope = json.dumps(names, ensure_ascii=True)
        exists = self.connection.execute("SELECT 1 FROM auto_schedule_messages WHERE config=? AND profiles=?",
                                         (plan["execution_source"], scope)).fetchone()
        if not exists:
            statuses = {(row["profile"], row["task_id"]): row["status"] for row in self.connection.execute(
                "SELECT profile,task_id,status FROM schedule_entries WHERE config=?", (plan["execution_source"],))}
            paused = {name for name in names if self.sign_in_reason(name)}
            message = format_daily_schedule(plan, selected_profiles=names, statuses=statuses,
                                            paused_profiles=paused, now=now)
            with self.connection:
                self.connection.executemany("INSERT OR IGNORE INTO auto_schedule_messages "
                    "(config,profiles,part,message,retry_at) VALUES (?, ?, ?, ?, ?)",
                    [(plan["execution_source"], scope, index, chunk, _timestamp(now))
                     for index, chunk in enumerate(message_chunks(message))])
        return scope

    def _insert_day(self, plan):
        self.connection.execute("INSERT INTO auto_schedule_days VALUES (?, ?, ?, ?, ?, ?)",
            (plan["config"], plan["day"], plan["starts_at"], plan["ends_at"], plan["execution_source"],
             json.dumps(plan, default=str)))

    def overrun_day(self, requirements, now, *, max_concurrent=2, rng=None):
        """Validate a replacement before atomically replacing the old saved schedule."""
        day = now.astimezone(requirements[0].recurrence.zone).date()
        plan = plan_day(requirements, day, max_concurrent=max_concurrent, rng=rng)
        planned_jobs(plan)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            removed = remove_saved_schedule(self.connection, requirements[0].source)
            self._insert_day(plan)
        return removed

    def ensure_day(self, requirements, now, *, max_concurrent=2, rng=None):
        source = requirements[0].source
        if self.discontinued_at(source) is not None:
            raise ValueError(f"Schedule is discontinued: {source}. Use resume-schedule to re-enable it.")
        plan = _saved_day(self.connection, source, now)
        if plan is None:
            day = now.astimezone(requirements[0].recurrence.zone).date()
            plan = plan_day(requirements, day, max_concurrent=max_concurrent, rng=rng)
            # Save the entire immutable plan before registering or starting work.
            with self.connection:
                self._insert_day(plan)
        for job in planned_jobs(plan):
            self.sync(job, now)
        return plan

    def unfinished_days(self, source):
        rows = self.connection.execute("""SELECT plan_json FROM auto_schedule_days d WHERE config=? AND EXISTS (
            SELECT 1 FROM schedule_entries e WHERE e.config=d.execution_source
            AND e.status IN ('pending', 'running', 'interrupted', 'cancelled'))""", (source,))
        return [json.loads(row[0]) for row in rows]

    def miss(self, job, now):
        error = "Saved session ended while the scheduler was unavailable or the profile was busy; activity was not moved."
        with self.connection:
            self.connection.execute("UPDATE schedule_entries SET status='missed', error=?, next_run_at=? "
                                    "WHERE config=? AND profile=? AND task_id=?",
                                    (error, _timestamp(job.recurrence.stop), *job.key))
            self.connection.execute("INSERT INTO scheduled_runs (config, profile, task_id, started_at, finished_at, status, error) "
                                    "VALUES (?, ?, ?, ?, ?, 'missed', ?)",
                                    (*job.key, _timestamp(now), _timestamp(now), error))


def auto_schedule_plan(requirements, path, *, now=None, max_concurrent=2, rng=None, fresh=False):
    """Read today's saved plan, or make an explicitly unsaved preview."""
    now = now or utcnow()
    connection = None
    saved = None
    statuses = {}
    path = Path(path).expanduser().resolve()
    try:
        if path.exists() and not fresh:
            connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            saved = _saved_day(connection, requirements[0].source, now)
            if saved:
                connection.row_factory = sqlite3.Row
                statuses = {(row["profile"], row["task_id"]): dict(row) for row in connection.execute(
                    "SELECT * FROM schedule_entries WHERE config=?", (saved["execution_source"],))}
        plan = saved or plan_day(requirements, now.astimezone(requirements[0].recurrence.zone).date(),
                                 max_concurrent=max_concurrent, rng=rng)
        # Only expose identity and timing, not the saved profile settings.
        return {**{key: value for key, value in plan.items() if key != "entries"}, "persisted": saved is not None,
                "discontinued": requirements[0].source in discontinued_schedules(connection),
                "entries": [{**{key: value for key, value in entry.items() if key != "profile"},
                             "profile": entry["profile"]["name"],
                             "status": statuses.get((entry["profile"]["name"], entry["id"]), {}).get("status", "pending")}
                            for entry in plan["entries"]]}
    finally:
        if connection is not None:
            connection.close()


async def _deliver_day_summary(state, plan, selected_profiles, now):
    scope = state.queue_day_summary(plan, selected_profiles, now)
    if scope is None:
        return
    pending = state.connection.execute("SELECT part,message,retry_at FROM auto_schedule_messages "
        "WHERE config=? AND profiles=? AND delivered_at IS NULL ORDER BY part",
        (plan["execution_source"], scope)).fetchall()
    for row in pending:
        if datetime.fromisoformat(row["retry_at"]) > now:
            break
        delivered = await notify_daily_schedule(row["message"])
        with state.connection:
            state.connection.execute("UPDATE auto_schedule_messages SET delivered_at=?,retry_at=? "
                "WHERE config=? AND profiles=? AND part=?",
                (_timestamp(now) if delivered else None, _timestamp(now + timedelta(minutes=5)),
                 plan["execution_source"], scope, row["part"]))
        if not delivered:
            break


async def run_auto_scheduler(requirements, execute, state, *, poll_seconds=30, once=False, clock=utcnow,
                             artifact_root="artifacts", max_concurrent=2, selected_profiles=None, live_jobs=None):
    """Keep immutable plans across restarts and roll over at local midnight."""
    if type(max_concurrent) is not int or max_concurrent < 1:
        raise ValueError("max_concurrent must be a positive integer.")
    if not requirements:
        raise ValueError("No enabled auto_scheduler tasks.")
    if state.discontinued_at(requirements[0].source) is not None:
        return 0
    state.recover()
    active, held, attempted = {}, set(), set()
    suspended_tasks = {}
    failures = 0
    once_keys = None
    jobs = [] if live_jobs is None else live_jobs
    notice_lock = asyncio.Lock()
    summary_task = None

    async def notices():
        async with notice_lock:
            await _deliver_pending_notices(state, jobs)

    async def run_job(job):
        # A failed session must not suppress a later part's independent workflow.
        scope = job.key if job.recurrence.parts > 1 else job.source
        return await _run_scheduled_job(job, execute, state, suspended_tasks.setdefault(scope, {}),
                                        clock, artifact_root, notices)

    try:
        while True:
            for task in list(active):
                if task.done():
                    job, resources = active.pop(task)
                    held.difference_update(resources)
                    failures += task.result()
            if state.discontinued_at(requirements[0].source) is not None:
                if not active:
                    return failures
                await asyncio.wait(active, timeout=poll_seconds, return_when=asyncio.FIRST_COMPLETED)
                continue
            now = clock()
            plan = state.ensure_day(requirements, now, max_concurrent=max_concurrent)
            lookup = {job.key: job for old in state.unfinished_days(requirements[0].source) for job in planned_jobs(old)
                      if state.entry(job)["status"] in ("pending", "running", "interrupted", "cancelled")}
            lookup.update({job.key: job for job in planned_jobs(plan)})
            jobs[:] = sorted((job for job in lookup.values()
                             if selected_profiles is None or job.profile.name in selected_profiles),
                             key=lambda job: (job.recurrence.start, job.profile.name, job.id))
            # Telegram may need multiple requests or time out. Let profile work
            # start on time while the summary is delivered in the background.
            if summary_task is None or summary_task.done():
                if summary_task is not None:
                    summary_task.result()
                summary_task = asyncio.create_task(_deliver_day_summary(state, plan, selected_profiles, now),
                                                   name="auto_scheduler:daily_summary")
            await deliver_sign_in_notices(state)
            await notices()
            if once and once_keys is None:
                once_keys = {job.key for job in jobs if job.recurrence.start <= now}
            waits = [poll_seconds]
            delayed_due = False
            for job in jobs:
                row = state.entry(job)
                if row["status"] not in ("pending", "running", "interrupted", "cancelled"):
                    continue
                if job.key in attempted or (once_keys is not None and job.key not in once_keys):
                    continue
                resources = {("profile", job.profile.name), ("browser", str(job.profile.user_data_dir.resolve()))}
                if job.recurrence.start > now:
                    waits.append((job.recurrence.start - now).total_seconds())
                    continue
                if held & resources or len(active) >= min(max_concurrent, plan["max_concurrent"]):
                    continue
                # A never-started expired session must not start browser work.
                if now >= job.recurrence.stop:
                    began = row["run_id"] and state.connection.execute(
                        "SELECT 1 FROM runs WHERE id=?", (row["run_id"],)).fetchone()
                    if not began:
                        state.miss(job, now)
                        continue
                if row["retry_at"] and datetime.fromisoformat(row["retry_at"]) > now and now < job.recurrence.stop:
                    waits.append((datetime.fromisoformat(row["retry_at"]) - now).total_seconds())
                    continue
                wait = state.rate_wait(job, now)
                if wait > 0:
                    waits.append(wait)
                    delayed_due = True
                    continue
                attempted.add(job.key)
                held.update(resources)
                state.reserve_rate_start(job, now)
                task = asyncio.create_task(run_job(job), name=f"auto_scheduler:{job.profile.name}:{job.id}")
                active[task] = job, resources
            if active:
                await asyncio.wait(active, timeout=min(waits), return_when=asyncio.FIRST_COMPLETED)
            elif once:
                if delayed_due:
                    await asyncio.sleep(min(waits))
                    continue
                await summary_task
                return failures
            else:
                midnight = datetime.fromisoformat(plan["ends_at"])
                await asyncio.sleep(max(0.01, min(*waits, (midnight - clock()).total_seconds())))
            if not once:
                attempted = {job.key for job, _ in active.values()}
    finally:
        pending = [*active, *([summary_task] if summary_task is not None else [])]
        for task in pending:
            task.cancel()
        if pending:
            cleanup = asyncio.gather(*pending, return_exceptions=True)
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
