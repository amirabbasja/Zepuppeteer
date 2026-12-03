"""Plain-language schedule summaries shared by live and saved Telegram replies."""

from datetime import datetime, time, timezone
import math
from zoneinfo import ZoneInfo


_STATUSES = {"pending": "Scheduled", "running": "Running", "success": "Completed",
             "completed_late": "Completed after cutoff", "skipped": "Skipped", "failed": "Failed",
             "interrupted": "Interrupted", "cancelled": "Cancelled", "missed": "Missed",
             "suspended": "Paused until scheduler restart", "discontinued": "Discontinued"}


def _duration(seconds):
    seconds = float(seconds)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Invalid duration")
    remaining = round(seconds)
    parts = []
    for divisor, unit in ((3600, "hour"), (60, "minute"), (1, "second")):
        count, remaining = divmod(remaining, divisor)
        if count:
            parts.append(f"{count} {unit}{'s' if count != 1 else ''}")
    return " ".join(parts) or "0 minutes"


def _zone(timing):
    try:
        return ZoneInfo(timing.get("timezone", "UTC"))
    except (ValueError, TypeError, KeyError):
        return ZoneInfo("UTC")


def _instant(value, zone):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(zone)


def _day(value):
    return value.strftime("%d %b %Y").lstrip("0")


def _clock(value):
    return time.fromisoformat(value).strftime("%H:%M")


def _timing_lines(timing, zone):
    if timing.get("start_at") and timing.get("stop_at"):
        start, stop = (_instant(timing[key], zone) for key in ("start_at", "stop_at"))
        if stop.astimezone(timezone.utc) <= start.astimezone(timezone.utc):
            raise ValueError("Invalid session window")
        day = _day(start) if start.date() == stop.date() else f"{_day(start)} → {_day(stop)}"
        clocks = [value.strftime("%H:%M") for value in (start, stop)]
        if start.utcoffset() != stop.utcoffset():
            clocks = [f"{clock} (UTC{value.strftime('%z')[:3]}:{value.strftime('%z')[3:]})"
                      for clock, value in zip(clocks, (start, stop))]
        seconds = (stop.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()
        return [f"Date: {day}", f"Time: {clocks[0]}–{clocks[1]} {zone.key}", f"Duration: {_duration(seconds)}"]
    kind = timing.get("type")
    if kind == "interval":
        seconds = (float(timing["every_minutes"]) * 60 if "every_minutes" in timing
                   else float(timing["every_hours"]) * 3600)
        interval = _duration(seconds)
        for name, multiplier in (("tolerance_minutes", 60), ("tolerance_hours", 3600)):
            if name in timing:
                low, high = (seconds + float(value) * multiplier for value in timing[name])
                interval = f"{_duration(low)} to {_duration(high)}"
        return [f"Repeats: Every {interval}", f"Timezone: {zone.key}"]
    if kind in ("daily", "weekly"):
        if "start_time" in timing and "stop_time" in timing:
            start, stop = (_clock(timing[key]) for key in ("start_time", "stop_time"))
            if kind == "weekly":
                start_day, stop_day = (timing[key].capitalize() for key in ("start_day", "stop_day"))
                suffix = " (following week)" if start_day == stop_day and stop <= start else ""
                return [f"Schedule: Every {start_day} {start} → {stop_day} {stop} {zone.key}{suffix}"]
            suffix = " (ends next day)" if stop <= start else ""
            return [f"Schedule: Every day, {start}–{stop} {zone.key}{suffix}"]
        at = _clock(timing["at"])
        days = ", ".join(day.capitalize() for day in timing["days"]) if kind == "weekly" else "day"
        return [f"Schedule: Every {days} at {at} {zone.key}"]
    if kind == "auto" and "daily_minutes" in timing:
        low, high = timing["daily_minutes"]
        duration = _duration(low * 60) if low == high else f"{_duration(low * 60)} to {_duration(high * 60)}"
        return [f"Duration: {duration} per day",
                f"Allowed time: {_clock(timing['start_time'])}–{timing['stop_time']} {zone.key}"]
    return []


def format_schedule(profile, task, timing, *, status=None, next_run=None, error=None, paused_reason=None):
    """Render only identity, timing and state; never dump arbitrary saved JSON."""
    timing = timing if isinstance(timing, dict) else {}
    zone = _zone(timing)
    label = _STATUSES.get(status, str(status).replace("_", " ").capitalize()) if status else "Not registered yet"
    if paused_reason and status in (None, "pending", "interrupted", "cancelled"):
        label = "Paused — manual attention required"
    lines = [f"{profile} / {task}", f"Status: {label}"]
    try:
        details = _timing_lines(timing, zone)
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        details = []
    lines.extend(details)
    if next_run and not any(line.startswith("Date:") for line in details):
        try:
            value = _instant(next_run, zone)
            lines.append(f"Next: {_day(value)}, {value:%H:%M} {zone.key}")
        except (ValueError, TypeError, AttributeError):
            lines.append("Next: Unavailable")
    if not details:
        lines.append("Schedule details unavailable.")
    if paused_reason:
        lines.append(f"Profile paused: {paused_reason}")
    if error and error != paused_reason:
        lines.append(f"Reason: {error}")
    return "\n".join(lines)


def format_daily_schedule(plan, *, selected_profiles=None, statuses=None, paused_profiles=(), now=None):
    """Describe a saved auto plan using only profile identity, workflow names and times."""
    zone = ZoneInfo(plan["timezone"])
    day = datetime.fromisoformat(plan["day"]).date()
    statuses = statuses or {}
    profiles = {}
    for entry in sorted(plan["entries"], key=lambda item: (item["start_at"], item["id"])):
        name = entry["profile"]["name"]
        if selected_profiles is None or name in selected_profiles:
            profiles.setdefault(name, []).append(entry)
    count = sum(len(entries) for entries in profiles.values())
    total = sum(entry["minutes"] for entries in profiles.values() for entry in entries)
    lines = [f"Daily schedule — {day:%A}, {_day(day)}", f"Timezone: {zone.key}",
             f"{len(profiles)} profile{'s' if len(profiles) != 1 else ''} · "
             f"{count} session{'s' if count != 1 else ''} · {_duration(total * 60)} total activity"]
    if not count:
        return "\n".join([*lines, "No sessions scheduled."])
    for name, entries in sorted(profiles.items()):
        minutes = sum(entry["minutes"] for entry in entries)
        lines.extend(["", f"Profile: {name} — {_duration(minutes * 60)} total"])
        if name in paused_profiles:
            lines.append("Paused — manual attention required before sessions can run.")
        previous_workflow = None
        for entry in entries:
            task = entry.get("task_id", entry["id"])
            workflow = entry["workflow"]["name"], task
            if workflow != previous_workflow:
                lines.append(f"Workflow: {workflow[0]} (task: {task})")
                previous_workflow = workflow
            start, stop = (_instant(entry[key], zone) for key in ("start_at", "stop_at"))
            show_offsets = start.utcoffset() != stop.utcoffset()

            def clock(value):
                text = value.strftime("%H:%M")
                if value.date() != day:
                    text = f"{_day(value)}, {text}"
                if show_offsets:
                    offset = value.strftime("%z")
                    text += f" (UTC{offset[:3]}:{offset[3:]})"
                return text

            status = statuses.get((name, entry["id"]), "pending")
            if status == "pending" and now is not None and stop <= now:
                status = "missed"
            label = _STATUSES.get(status, status.replace("_", " ").capitalize())
            part = f"Part {entry['part']} of {entry['parts']}: " if entry.get("parts", 1) > 1 else ""
            lines.append(f"{part}{clock(start)}–{clock(stop)} · {_duration(entry['minutes'] * 60)} · {label}")
    return "\n".join(lines)
