"""Best-effort Telegram alerts for workflow prerequisites requiring attention."""

import asyncio
import json
import os
from pathlib import Path
import shlex
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ..models import Profile


ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def _telegram_credentials() -> tuple[str, str]:
    values = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.strip().removeprefix("export ").partition("=")
            key = key.strip().lower()
            if separator and key in {"telegram_bot_token", "telegram_chat_id"}:
                parts = shlex.split(value, comments=True)
                if len(parts) > 1:
                    raise ValueError("Telegram .env values containing spaces must be quoted.")
                values[key] = parts[0] if parts else ""

    def setting(name):
        return (os.environ.get(name.upper()) or os.environ.get(name) or values.get(name, "")).strip()

    return setting("telegram_bot_token"), setting("telegram_chat_id")


def _send_telegram(token: str, chat_id: str, message: str) -> int | None:
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": message,
                         "link_preview_options": {"is_disabled": True}}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        raise RuntimeError("Telegram did not accept the notification.")
    return result.get("result", {}).get("message_id")


def _profile_name(profile: Profile) -> str:
    name = profile.name
    if profile.browser_display_name:
        name += f" ({profile.browser_display_name})"
    return name


async def notify_attention(profile: Profile, platform: str, description: str) -> bool:
    """Send one plain-text alert; never replace the underlying workflow failure."""
    return await _notify(profile.name, f"🔴 Attention needed\nProfile: {_profile_name(profile)}\n"
                         f"Platform: {platform}\nDescription: {description}")


async def notify_scheduler_event(profile: Profile, task: str, event: str, *, success=None, error="") -> bool:
    headers = {"task_start": "Task started", "Task_finish": "Task finished", "task_errors": "Task error",
               "workflow_unfinished": "Workflow could not finalize properly"}
    message = f"{headers[event]}\nProfile: {_profile_name(profile)}\nTask: {task}"
    if success is not None:
        message += f"\nSuccess: {str(success).lower()}"
    if error:
        message += f"\nError: {error}"
    return await _notify(profile.name, message)


async def notify_daily_schedule(message: str) -> bool:
    """Send one already-sized part of a readable daily schedule."""
    return await _notify("auto_scheduler", message)


def message_chunks(text, limit=3500):
    """Split Telegram text by UTF-16 units without dropping content."""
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


async def warn_scheduler_pauses(jobs, pauses, *, scheduler):
    """Report each selected paused profile once at startup, keeping its pause."""
    profiles = {job.profile.name: job.profile for job in jobs}
    paused = [(profiles[name], pauses[name]) for name in sorted(profiles) if name in pauses]
    if not paused:
        return
    lines = [f"WARNING: {scheduler} started with {len(paused)} paused profile(s)."]
    for profile, reason in paused:
        lines.extend([f"Profile: {_profile_name(profile)}", f"Reason: {reason}"])
    lines.extend(["Scheduled tasks for these profiles will be skipped until their pauses are cleared.",
                  "After resolving each issue, run: ./zep resume-profile PROFILE"])
    message = "\n".join(lines)
    print(message, file=sys.stderr, flush=True)
    for chunk in message_chunks(message):
        if not await _notify(scheduler, chunk):
            break


async def deliver_sign_in_notices(state) -> None:
    """Claim each committed notice before sending so concurrent runners cannot both send it."""
    db = state.connection
    pending = db.execute("""SELECT rowid, * FROM sign_in_notices
        WHERE delivered_at IS NULL AND claimed_until <= ? ORDER BY rowid""", (time.time(),)).fetchall()
    for row in pending:
        now = time.time()
        lease = now + 60
        with db:
            claimed = db.execute("""UPDATE sign_in_notices SET claimed_until=?
                WHERE rowid=? AND delivered_at IS NULL AND claimed_until <= ?""", (lease, row["rowid"], now))
        if not claimed.rowcount:
            continue
        title = "Task skipped because sign-in is required" if row["kind"] == "skipped" else "Profile paused for sign-in"
        if row["kind"] == "attention_skipped":
            title = "Task skipped because manual attention is required"
        elif row["kind"] == "attention":
            title = "Profile paused for manual attention"
        message = (f"{title}\nProfile: {row['profile']}\nWorkflow: {row['workflow']}\n"
                   f"Step: {row['step_id']}\nTask: {row['task']}\nRun: {row['run_id']}\nReason: {row['reason']}")
        delivered = await _notify(row["profile"], message)
        with db:
            db.execute("""UPDATE sign_in_notices SET claimed_until=0,
                delivered_at=CASE WHEN ? THEN CURRENT_TIMESTAMP END WHERE rowid=? AND claimed_until=?""",
                (delivered, row["rowid"], lease))


async def _notify(profile_name: str, message: str) -> bool:
    try:
        token, chat_id = _telegram_credentials()
        if not token or not chat_id:
            print("Telegram alert not sent: configure telegram_bot_token and telegram_chat_id in .env "
                  "or TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the environment.", file=sys.stderr, flush=True)
            return False
        # Telegram's message limit is 4096 characters. Count UTF-16 units as
        # well so emoji cannot exceed the limit; do not send profile credentials.
        encoded = message.encode("utf-16-le")
        if len(encoded) > 4096 * 2:
            message = encoded[:4095 * 2].decode("utf-16-le", errors="ignore") + "…"
        message_id = await asyncio.to_thread(_send_telegram, token, chat_id, message)
    except Exception as error:
        # HTTP/transport exceptions can contain the URL, including the bot token.
        detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
        print(f"Telegram alert not sent ({detail}); the original task failure is preserved.",
              file=sys.stderr, flush=True)
        return False
    print(f"[{profile_name}] Telegram alert accepted (message ID: {message_id}).", flush=True)
    return True
