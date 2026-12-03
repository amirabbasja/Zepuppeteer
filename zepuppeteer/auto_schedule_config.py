"""Daily activity budgets assigned through schemes and per-profile overrides."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from .schedule_config import _definition, _load_schedule, _object


_OPTIONS = {"enabled", "workflow", "params", "daily_minutes", "start_time", "stop_time", "parts"}


@dataclass(frozen=True)
class DailyActivity:
    zone: ZoneInfo
    daily_minutes: tuple[int, int]
    start_time: time
    stop_time: time
    end_of_day: bool = False
    parts: int = 1

    def window(self, day):
        start = datetime.combine(day, self.start_time, self.zone).astimezone(timezone.utc)
        end_day = day + timedelta(days=1) if self.end_of_day else day
        stop = datetime.combine(end_day, self.stop_time, self.zone).astimezone(timezone.utc)
        # Reject nonexistent DST clocks rather than moving outside the window.
        local_start, local_stop = start.astimezone(self.zone), stop.astimezone(self.zone)
        if (local_start.date() != day or local_start.time() != self.start_time
                or local_stop.time() != self.stop_time
                or (not self.end_of_day and local_stop.date() != day)
                or stop <= start):
            raise ValueError(f"No usable activity window on {day} in {self.zone.key}.")
        return start, stop

    def as_dict(self):
        return {"type": "auto", "timezone": self.zone.key, "daily_minutes": list(self.daily_minutes),
                "parts": self.parts,
                "start_time": self.start_time.strftime("%H:%M"),
                "stop_time": "24:00" if self.end_of_day else self.stop_time.strftime("%H:%M")}


def _activity(task_id, raw, zone, config_dir):
    _object(raw, f"auto task {task_id}", _OPTIONS)
    bounds = raw.get("daily_minutes")
    if (not isinstance(bounds, list) or len(bounds) != 2
            or any(type(value) is not int for value in bounds)
            or not 1 <= bounds[0] <= bounds[1] <= 1440):
        raise ValueError(f"Task {task_id} daily_minutes must be an integer range [minimum, maximum] between 1 and 1440.")
    parts = raw.get("parts", 1)
    if type(parts) is not int or not 1 <= parts <= bounds[0]:
        raise ValueError(f"Task {task_id} parts must be a positive integer no greater than minimum daily_minutes "
                         "so every part has at least one minute.")
    if "workflow" not in raw:
        raise ValueError(f"Auto task {task_id} requires a session workflow with a wait_until_stop step.")
    converted = {key: value for key, value in raw.items() if key not in {"daily_minutes", "parts"}}
    end_of_day = converted.get("stop_time") == "24:00"
    if end_of_day:
        converted["stop_time"] = "00:00"
    converted["type"] = "daily"
    recurrence, workflow, enabled = _definition(task_id, converted, zone, config_dir)
    if not end_of_day and recurrence.at >= recurrence.stop_time:
        raise ValueError(f"Auto task {task_id} requires start_time before stop_time within the same day (24:00 is allowed).")
    start_minute = recurrence.at.hour * 60 + recurrence.at.minute
    end_minute = 1440 if end_of_day else recurrence.stop_time.hour * 60 + recurrence.stop_time.minute
    if bounds[1] > end_minute - start_minute:
        raise ValueError(f"Task {task_id} maximum daily_minutes exceeds its activity window.")
    if not any(step.wait_until_stop for step in workflow.steps):
        raise ValueError(f"Workflow {workflow.name} needs a wait_until_stop step to remain active for its daily budget.")
    return DailyActivity(zone, tuple(bounds), recurrence.at, recurrence.stop_time, end_of_day, parts), workflow, enabled


def load_auto_schedule(path, profiles, config_dir="config"):
    """Load the same scheme/override structure as session_scheduler, with budgets."""
    def definition(task_id, raw, zone, directory):
        # One shared timezone defines the calendar day for the whole plan.
        if zone.key != default_zone:
            raise ValueError("auto_scheduler requires every scheme to use the top-level timezone.")
        return _activity(task_id, raw, zone, directory)

    # The shared loader validates JSON, duplicate keys, all schemes and overrides.
    # This preliminary read only determines the day timezone for that validation.
    from pathlib import Path
    from .schedule_config import _unique_keys, _zone
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        _object(data, "auto schedule")
        default_zone = _zone(data.get("timezone", "UTC")).key
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read auto schedule {path}: {error}") from error
    return _load_schedule(path, profiles, config_dir, definition, _OPTIONS)
