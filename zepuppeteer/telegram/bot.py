"""Authorized Telegram queries, shared listener ownership, and offline recovery."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import sys
from uuid import uuid4
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .notifications import _send_telegram, _telegram_credentials, deliver_sign_in_notices, message_chunks
from ..schedule_config import utcnow
from .schedule_display import format_schedule
from .schedule_queries import daily_schedule_reply
from ..state import default_state_db
from .commands import initialize, request_reply, run_requests
from .cloudflare import cloudflare_url


HELP = ("Zepuppeteer bot\n\n"
        "📅 Daily schedules\n"
        "/profile_schedule PROFILE [DATE]\n"
        "  A profile's saved sessions, parts and times for that day.\n"
        "/task_schedule TASK [DATE]\n"
        "  Which profiles run that task, and when.\n\n"
        "📋 Status and history\n"
        "/active_schedules [PROFILE]\n"
        "  Configured schedules, timezones and statuses.\n"
        "/schedules [PROFILE]\n"
        "  Same as /active_schedules.\n"
        "/upcoming [PROFILE]\n"
        "  The next saved time for each task.\n"
        "/status [PROFILE]\n"
        "  Active processes and saved scheduler status.\n"
        "/history [PROFILE]\n"
        "  The last 10 completed attempts.\n\n"
        "▶️ Workflow controls\n"
        "/run WORKFLOW PROFILE\n"
        "  Queue a workflow for one profile.\n"
        "/stop [REQUEST_ID]\n"
        "  Stop a Telegram workflow; omit the ID for the current request.\n"
        "/requests\n"
        "  Recent Telegram requests, with IDs and statuses.\n\n"
        "ℹ️ Help and connection\n"
        "/ping — check that the listener is online.\n"
        "/help — show this guide.\n"
        "/start, /helpp — also show this guide.\n\n"
        "Names in brackets are optional. DATE is YYYY-MM-DD; omit it for today\n"
        "in each schedule's timezone. Daily queries read saved auto-scheduler plans.\n"
        "TASK can be a scheduled task ID, workflow name or exact step task name.\n"
        "Put names containing spaces in quotes.\n\n"
        "Examples\n"
        "/profile_schedule acc5\n"
        "/task_schedule notebook 2026-12-03\n"
        '/profile_schedule "account one" 2026-12-03\n'
        '/run colab_human "account one"')

BOT_LOCK_DIR = default_state_db().parent


def _has_table(state, name):
    return state.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _active_sessions(state, now):
    if not _has_table(state, "telegram_sessions"):
        return []
    return state.connection.execute("SELECT * FROM telegram_sessions WHERE stopped_at IS NULL AND heartbeat_at >= ?",
                                    ((now - timedelta(seconds=15)).isoformat(),)).fetchall()


def _runtime_status(state, profile, now):
    sessions = [row for row in _active_sessions(state, now) if row["command"] != "bot"
                and (not profile or profile in json.loads(row["profiles_json"]))]
    if not sessions:
        return "No active Zepuppeteer job process. The Telegram listener is online."
    return "Active Zepuppeteer processes:\n" + "\n".join(
        f"{row['command']} ({', '.join(json.loads(row['profiles_json'])) or 'all selected profiles'})"
        f" — started {row['started_at']}" for row in sessions)


def _json_object(value):
    try:
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _saved_timing(state, row):
    if _has_table(state, "auto_schedule_days"):
        saved = state.connection.execute("SELECT plan_json FROM auto_schedule_days WHERE execution_source=?",
                                         (row["config"],)).fetchone()
        plan = _json_object(saved[0]) if saved else {}
        entries = plan.get("entries", [])
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            profile = entry.get("profile")
            name = profile.get("name") if isinstance(profile, dict) else profile
            if name == row["profile"] and entry.get("id") == row["task_id"]:
                return {"type": "auto", "timezone": plan.get("timezone", "UTC"),
                        **{key: entry.get(key) for key in ("minutes", "start_at", "stop_at")}}
    if _has_table(state, "telegram_schedule_definitions"):
        saved = state.connection.execute("SELECT timing_json FROM telegram_schedule_definitions "
            "WHERE config=? AND profile=? AND task_id=?", (row["config"], row["profile"], row["task_id"])).fetchone()
        timing = _json_object(saved[0]) if saved else {}
        if timing:
            return timing
    if row["occurrence_at"] and row["stop_at"]:
        return {"start_at": row["occurrence_at"], "stop_at": row["stop_at"], "timezone": "UTC"}
    return {}


def _saved_reply(command, profile, state, now):
    """Query saved state without recovering, starting, or rescheduling any jobs."""
    if command == "/history":
        attempts = [dict(row) for row in state.connection.execute("""
            SELECT profile, task_id AS name, status, started_at, finished_at, error
            FROM scheduled_runs WHERE finished_at IS NOT NULL AND (? IS NULL OR profile=?)
            ORDER BY id DESC LIMIT 10""", (profile, profile))]
        attempts += [dict(row) for row in state.connection.execute("""
            SELECT p.profile, r.workflow AS name, p.status, p.started_at, p.finished_at, p.error
            FROM profile_runs p JOIN runs r ON r.id=p.run_id
            WHERE p.finished_at IS NOT NULL AND (? IS NULL OR p.profile=?)
              AND NOT EXISTS (SELECT 1 FROM scheduled_runs s WHERE s.run_id=r.id)
            ORDER BY p.finished_at DESC LIMIT 10""", (profile, profile))]
        attempts.sort(key=lambda row: row["finished_at"], reverse=True)
        return "Recent completed attempts:\n" + "\n".join(
            f"{r['profile']} / {r['name']}: {r['status']}\n  Started: {r['started_at']}"
            f"\n  Finished: {r['finished_at']}" + (f"\n  Error: {r['error']}" if r["error"] else "")
            for r in attempts[:10]) if attempts else "No completed attempts recorded yet."
    rows = state.connection.execute("""SELECT * FROM schedule_entries
        WHERE (? IS NULL OR profile=?) ORDER BY next_run_at, profile, task_id""", (profile, profile)).fetchall()
    if not rows:
        return "No saved schedules match. Start the scheduler once to register its configuration."
    active = any(row["command"] in ("schedule", "session_scheduler", "auto_scheduler")
                 for row in _active_sessions(state, now))
    lines = ["Saved schedules:" if command == "/schedules" else "Saved scheduler state:"]
    if not active:
        lines.append("Scheduler is offline. Showing last saved information." if command == "/schedules" else
                     "Scheduler is offline. These are last recorded values, not live execution or eligible due times.")
    if command == "/schedules":
        for row in rows:
            status = "discontinued" if state.discontinued_at(row["config"]) is not None else row["status"]
            lines.append(format_schedule(row["profile"], row["task_id"], _saved_timing(state, row),
                status=status, next_run=row["next_run_at"], error=row["error"],
                paused_reason=state.sign_in_reason(row["profile"])))
        return "\n\n".join(lines)
    for row in rows:
        status = "discontinued" if state.discontinued_at(row["config"]) is not None else row["status"]
        lines.append(f"{row['profile']} / {row['task_id']}: {status}\n"
                     f"  Saved next time: {row['next_run_at']}")
        if row["error"]:
            lines.append("  Error: " + row["error"])
    return "\n".join(lines)


def _fetch_updates(token, offset):
    request = Request(f"https://api.telegram.org/bot{token}/getUpdates",
                      data=json.dumps({"offset": offset, "timeout": 0,
                                       "allowed_updates": ["message"]}).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=10) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        raise RuntimeError("Telegram did not accept getUpdates.")
    return result["result"]


def _time(value, job):
    return datetime.fromisoformat(value).astimezone(job.recurrence.zone).strftime("%Y-%m-%d %H:%M:%S %Z")


def command_reply(text, jobs, state, *, now=None):
    """Return only schedule identities, timings, statuses, and errors; never task settings."""
    if not isinstance(text, str):
        return None
    parts = text.split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return None
    command = parts[0].split("@", 1)[0].lower()
    if command == "/active_schedules":
        command = "/schedules"
    if command in ("/start", "/help", "/helpp"):
        return HELP
    if command == "/ping":
        return "Zepuppeteer Telegram listener is online."
    if command in ("/profile_schedule", "/task_schedule"):
        now = now or utcnow()
        active = any(job.recurrence.type == "auto" for job in jobs) or any(
            row["command"] == "auto_scheduler" for row in _active_sessions(state, now))
        return daily_schedule_reply(command, parts[1] if len(parts) > 1 else "", state, now, scheduler_active=active)
    if command not in ("/schedules", "/history", "/upcoming", "/status"):
        return "Unknown command.\n" + HELP
    now = now or utcnow()
    profile = parts[1] if len(parts) > 1 else None
    if command == "/history":
        return _saved_reply(command, profile, state, now)
    if not jobs:
        reply = _saved_reply(command, profile, state, now)
        return _runtime_status(state, profile, now) + "\n\n" + reply if command == "/status" else reply
    selected = [job for job in jobs if profile is None or job.profile.name == profile]
    if not selected:
        reply = "No scheduled tasks match that profile. Use /active_schedules to list profiles."
        return _runtime_status(state, profile, now) + "\n\n" + reply if command == "/status" else reply
    rows = [(job, state.entry(job)) for job in selected]
    if command == "/upcoming":
        rows.sort(key=lambda item: item[1]["next_run_at"] if item[1] else "")
    lines = [{"/schedules": "Configured schedules:", "/upcoming": "Upcoming tasks:",
              "/status": "Scheduler status:"}[command]]
    if command == "/schedules":
        for job, row in rows:
            status = "discontinued" if state.discontinued_at(job.source) is not None else row["status"] if row else None
            lines.append(format_schedule(job.profile.name, job.id, job.recurrence.as_dict(), status=status,
                next_run=row["next_run_at"] if row else None, error=row["error"] if row else None,
                paused_reason=state.sign_in_reason(job.profile.name)))
        return "\n\n".join(lines)
    for job, row in rows:
        prefix = f"{job.profile.name} / {job.id}"
        if state.discontinued_at(job.source) is not None:
            lines.append(f"{prefix}: DISCONTINUED")
            continue
        if row is None:
            lines.append(f"{prefix}: initializing")
            continue
        if job.recurrence.type == "auto" and row["status"] not in ("pending", "running", "interrupted", "cancelled"):
            lines.append(f"{prefix}: {row['status']}\n  Saved session ended: {_time(job.recurrence.stop.isoformat(), job)}")
        elif row["status"] == "suspended":
            lines.append(f"{prefix}: SUSPENDED until scheduler restart\n  Error: {row['error'] or ''}")
        elif row["status"] == "running":
            lines.append(f"{prefix}: RUNNING since {_time(row['last_attempt_at'], job)}\n"
                         "  Next due time will be finalized on completion.")
        else:
            due = datetime.fromisoformat(row["next_run_at"]) <= now
            lines.append(f"{prefix}: {'due / waiting in queue' if due else 'waiting'}\n"
                         f"  Next: {_time(row['next_run_at'], job)}\n  Last status: {row['status']}")
    reply = "\n".join(lines)
    if command == "/status":
        reply = _runtime_status(state, profile, now) + "\n\n" + reply
    return reply


async def poll_commands(jobs, state, token, chat_id, *, poll_seconds=3,
                        profiles_dir="./profiles", config_dir="./config"):
    bot = hashlib.sha256(token.encode()).hexdigest()
    row = state.connection.execute("SELECT offset FROM telegram_offsets WHERE bot=?", (bot,)).fetchone()
    offset = row["offset"] if row else 0
    started_at = utcnow().timestamp()
    while True:
        try:
            # Keep ownership until the bounded HTTP request exits on cancellation;
            # cancelling to_thread alone would leave a getUpdates call in flight.
            fetch = asyncio.create_task(asyncio.to_thread(_fetch_updates, token, offset))
            try:
                updates = await asyncio.shield(fetch)
            except asyncio.CancelledError:
                await asyncio.gather(fetch, return_exceptions=True)
                raise
            for update in updates:
                if update["update_id"] < offset:
                    continue
                message = update.get("message", {})
                # Other chats must never receive scheduler data or replies.
                if str(message.get("chat", {}).get("id")) == chat_id and not message.get("from", {}).get("is_bot"):
                    reply = request_reply(message.get("text", ""), state, token, update["update_id"],
                                          sent_at=message.get("date"), profiles_dir=profiles_dir, config_dir=config_dir)
                    if reply is None:
                        reply = command_reply(message.get("text", ""), jobs, state)
                    if reply:
                        if message.get("date", started_at) < started_at - 15:
                            reply = "Delayed command received after listener downtime; answering with current state.\n\n" + reply
                        for chunk in message_chunks(reply):
                            await asyncio.to_thread(_send_telegram, token, chat_id, chunk)
                offset = update["update_id"] + 1
                with state.connection:
                    state.connection.execute("INSERT INTO telegram_offsets VALUES (?, ?) "
                        "ON CONFLICT(bot) DO UPDATE SET offset=excluded.offset", (bot, offset))
        except Exception as error:
            # Transport exceptions can contain the bot token in the URL.
            detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
            print(f"Telegram command polling failed ({detail}); retrying.", file=sys.stderr, flush=True)
        await asyncio.sleep(poll_seconds)


@contextmanager
def listener_lock(token):
    """Use one local getUpdates consumer per token, even across state databases."""
    import fcntl

    BOT_LOCK_DIR.mkdir(parents=True, exist_ok=True)
    path = BOT_LOCK_DIR / (".telegram-" + hashlib.sha256(token.encode()).hexdigest() + ".lock")
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


async def _listener(jobs, state, token, chat_id, *, profiles_dir, config_dir):
    while True:
        with listener_lock(token) as owner:
            if owner:
                executor = asyncio.create_task(run_requests(state, token, chat_id,
                    profiles_dir=profiles_dir, config_dir=config_dir))
                poller = asyncio.create_task(poll_commands(jobs, state, token, chat_id,
                    profiles_dir=profiles_dir, config_dir=config_dir))
                try:
                    done, _ = await asyncio.wait({executor, poller}, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                except Exception as error:
                    print(f"Telegram listener failed ({type(error).__name__}); retrying.", file=sys.stderr, flush=True)
                finally:
                    executor.cancel()
                    poller.cancel()
                    await asyncio.gather(executor, poller, return_exceptions=True)
        await asyncio.sleep(3)


async def _heartbeat(state, session):
    while True:
        with state.connection:
            state.connection.execute("UPDATE telegram_sessions SET heartbeat_at=? WHERE id=?",
                                     (utcnow().isoformat(), session))
        await asyncio.sleep(3)


async def _retry_sign_in_notices(state):
    while True:
        await deliver_sign_in_notices(state)
        await asyncio.sleep(30)


@asynccontextmanager
async def telegram_scheduler_bot(jobs, state, *, enabled=True, command="session_scheduler", profiles=(), required=False,
                                 profiles_dir="./profiles", config_dir="./config"):
    workers = []
    session = None
    if enabled:
        try:
            token, chat_id = _telegram_credentials()
            if token and cloudflare_url(token):
                if required:
                    raise ValueError("This Telegram bot is hosted on Cloudflare. Use /help in Telegram; "
                                     "the local polling listener must stay stopped while its webhook is active.")
            elif not token or not chat_id:
                if required:
                    raise ValueError("Configure telegram_bot_token and numeric telegram_chat_id in .env first.")
            else:
                int(chat_id)
                initialize(state)
                session = uuid4().hex
                now = utcnow().isoformat()
                with state.connection:
                    state.connection.execute("INSERT INTO telegram_sessions VALUES (?, ?, ?, ?, ?, NULL)",
                        (session, command, json.dumps(list(profiles) or sorted({j.profile.name for j in jobs})), now, now))
                    for job in jobs:
                        state.connection.execute("INSERT OR REPLACE INTO telegram_schedule_definitions VALUES (?, ?, ?, ?)",
                                                 (*job.key, json.dumps(job.recurrence.as_dict())))
                workers = [asyncio.create_task(_listener(jobs, state, token, chat_id,
                                                       profiles_dir=profiles_dir, config_dir=config_dir)),
                           asyncio.create_task(_heartbeat(state, session))]
                if command == "bot":
                    workers.append(asyncio.create_task(_retry_sign_in_notices(state)))
        except Exception as error:
            if required:
                raise
            print(f"Telegram commands unavailable ({type(error).__name__}); check bot credentials and numeric chat ID.",
                  file=sys.stderr, flush=True)
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if session is not None:
            with state.connection:
                state.connection.execute("UPDATE telegram_sessions SET stopped_at=? WHERE id=?",
                                         (utcnow().isoformat(), session))


@asynccontextmanager
async def telegram_app_bot(command, *, state_db=None, profiles=(), required=False,
                           profiles_dir="./profiles", config_dir="./config"):
    # Avoid creating a database for ordinary commands without bot credentials.
    if not required:
        try:
            token, chat_id = _telegram_credentials()
        except Exception:
            print("Telegram commands unavailable; check bot credentials.", file=sys.stderr, flush=True)
            token, chat_id = "", ""
        if not token or not chat_id:
            yield
            return
    from ..session_scheduler import ScheduleStore
    with ScheduleStore(state_db) as state:
        async with telegram_scheduler_bot([], state, command=command, profiles=profiles, required=required,
                                           profiles_dir=profiles_dir, config_dir=config_dir):
            yield
