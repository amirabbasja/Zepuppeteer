"""Read-only Telegram commands for the active scheduler, with chat authorization."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .notifications import _send_telegram, _telegram_credentials
from .schedule_config import utcnow


HELP = ("Scheduler commands:\n/schedules [profile] — configured task schedules\n"
        "/history [profile] — last 10 completed attempts\n"
        "/upcoming [profile] — next due time for each task\n"
        "/status [profile] — running, waiting, and suspended tasks\n/help — this list")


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
    if command in ("/start", "/help"):
        return HELP
    if command not in ("/schedules", "/history", "/upcoming", "/status"):
        return "Unknown command.\n" + HELP
    selected = [job for job in jobs if len(parts) == 1 or job.profile.name == parts[1]]
    if not selected:
        return "No scheduled tasks match that profile. Use /schedules to list profiles."
    now = now or utcnow()
    if command == "/history":
        attempts = []
        for job in selected:
            attempts.extend((row, job) for row in state.connection.execute("""
                SELECT * FROM scheduled_runs WHERE config=? AND profile=? AND task_id=?
                    AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 10""", job.key))
        attempts.sort(key=lambda item: item[0]["id"], reverse=True)
        lines = ["Recent completed attempts (newest first):"]
        for row, job in attempts[:10]:
            lines.append(f"{job.profile.name} / {job.id}: {row['status']}\n"
                         f"  Started: {_time(row['started_at'], job)}\n"
                         f"  Finished: {_time(row['finished_at'], job)}"
                         + (f"\n  Error: {row['error']}" if row["error"] else ""))
        return "\n".join(lines) if attempts else "No completed scheduler attempts recorded yet."
    rows = [(job, state.entry(job)) for job in selected]
    if command == "/upcoming":
        rows.sort(key=lambda item: item[1]["next_run_at"] if item[1] else "")
    lines = [{"/schedules": "Configured schedules:", "/upcoming": "Upcoming tasks:",
              "/status": "Scheduler status:"}[command]]
    for job, row in rows:
        prefix = f"{job.profile.name} / {job.id}"
        if command == "/schedules":
            timing = job.recurrence.as_dict()
            lines.append(f"{prefix} (scheme: {job.scheme})\n  " + json.dumps(timing))
            continue
        if row is None:
            lines.append(f"{prefix}: initializing")
            continue
        if row["status"] == "suspended":
            lines.append(f"{prefix}: SUSPENDED until scheduler restart\n  Error: {row['error'] or ''}")
        elif row["status"] == "running":
            lines.append(f"{prefix}: RUNNING since {_time(row['last_attempt_at'], job)}\n"
                         "  Next due time will be finalized on completion.")
        else:
            due = datetime.fromisoformat(row["next_run_at"]) <= now
            lines.append(f"{prefix}: {'due / waiting in queue' if due else 'waiting'}\n"
                         f"  Next: {_time(row['next_run_at'], job)}\n  Last status: {row['status']}")
    return "\n".join(lines)


def message_chunks(text, limit=3500):
    """Split full replies at Telegram's UTF-16 size limit without dropping results."""
    chunk, size = [], 0
    for char in text:
        units = len(char.encode("utf-16-le")) // 2
        if size + units > limit:
            yield "".join(chunk)
            chunk, size = [], 0
        chunk.append(char)
        size += units
    if chunk:
        yield "".join(chunk)


async def poll_commands(jobs, state, token, chat_id, *, poll_seconds=3):
    bot = hashlib.sha256(token.encode()).hexdigest()
    row = state.connection.execute("SELECT offset FROM telegram_offsets WHERE bot=?", (bot,)).fetchone()
    offset = row["offset"] if row else 0
    while True:
        try:
            updates = await asyncio.to_thread(_fetch_updates, token, offset)
            for update in updates:
                message = update.get("message", {})
                # Other chats must never receive scheduler data or replies.
                if str(message.get("chat", {}).get("id")) == chat_id and not message.get("from", {}).get("is_bot"):
                    reply = command_reply(message.get("text", ""), jobs, state)
                    if reply:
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


@asynccontextmanager
async def telegram_scheduler_bot(jobs, state, *, enabled=True):
    worker = None
    if enabled:
        try:
            token, chat_id = _telegram_credentials()
            if token and chat_id:
                int(chat_id)  # Commands require the numeric ID received in Telegram updates.
                worker = asyncio.create_task(poll_commands(jobs, state, token, chat_id))
        except Exception as error:
            print(f"Telegram commands unavailable ({type(error).__name__}); check bot credentials and numeric chat ID.",
                  file=sys.stderr, flush=True)
    try:
        yield
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
