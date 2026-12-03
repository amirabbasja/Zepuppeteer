"""Read-only daily schedule queries for profiles and tasks."""

from datetime import date, timezone
import json
from pathlib import Path
import shlex

from .schedule_display import _day, format_daily_schedule


def _task_names(entry):
    workflow = entry.get("workflow", {})
    task_id = entry.get("task_id", entry["id"].partition(":part-")[0])
    names = {entry["id"], task_id, workflow.get("name")}
    names.update(step.get("task") for step in workflow.get("steps", []) if isinstance(step, dict))
    return names


def daily_schedule_reply(command, arguments, state, now, *, scheduler_active=False):
    """Use committed daily plans, including when only the standalone bot is online."""
    profile_query = command == "/profile_schedule"
    noun = "profile" if profile_query else "task"
    usage = (f"Usage: {command} {noun.upper()} [YYYY-MM-DD]\n"
             "Omit the date for today. Put names containing spaces in quotes.")
    try:
        parts = shlex.split(arguments)
        if len(parts) not in (1, 2):
            return usage
        target = parts[0]
        if not target:
            return usage
        day = None
        if len(parts) == 2 and parts[1].lower() != "today":
            day = date.fromisoformat(parts[1])
            if day.isoformat() != parts[1]:
                raise ValueError
    except ValueError:
        return "Use a valid date in YYYY-MM-DD format and close any quotes.\n" + usage

    heading = f"Schedule for {noun}: {target}"
    when = f"on {_day(day)}" if day else "today (in each schedule's timezone)"
    missing = (f"No saved schedules for {noun} {target!r} {when}.\n"
               "Only already-planned days can be shown. Use /active_schedules to check configured tasks.")
    exists = state.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='auto_schedule_days' AND type='table'").fetchone()
    if not exists:
        return missing
    if day is not None:
        rows = state.connection.execute("SELECT * FROM auto_schedule_days WHERE day=? ORDER BY config", (day.isoformat(),))
    else:
        stamp = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
        rows = state.connection.execute("SELECT * FROM auto_schedule_days WHERE starts_at<=? AND ends_at>? ORDER BY config",
                                        (stamp, stamp))
    summaries = []
    unreadable = False
    for row in rows.fetchall():
        try:
            plan = json.loads(row["plan_json"])
            entries = [entry for entry in plan["entries"]
                       if (entry["profile"]["name"] == target if profile_query else target in _task_names(entry))]
            if not entries:
                continue
            statuses = {(item["profile"], item["task_id"]): item["status"] for item in state.connection.execute(
                "SELECT profile,task_id,status FROM schedule_entries WHERE config=?", (row["execution_source"],))}
            if state.discontinued_at(row["execution_source"]) is not None:
                statuses.update({(entry["profile"]["name"], entry["id"]): "discontinued" for entry in entries})
            paused = {entry["profile"]["name"] for entry in entries if state.sign_in_reason(entry["profile"]["name"])}
            summary = format_daily_schedule({**plan, "day": row["day"], "entries": entries},
                                            statuses=statuses, paused_profiles=paused, now=now)
            summaries.append(f"Schedule: {Path(row['config']).name}\n{summary}")
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # A bad saved plan must not poison Telegram polling or expose JSON.
            unreadable = True
    if not summaries:
        return missing + ("\nSome saved schedule details could not be read." if unreadable else "")
    lines = [heading]
    if not scheduler_active:
        lines.append("Scheduler is offline. Showing saved plans.")
    lines.extend(summaries)
    if unreadable:
        lines.append("Some saved schedule details could not be read.")
    return "\n\n".join(lines)
