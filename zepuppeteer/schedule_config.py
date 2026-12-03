"""JSON schemes, profile overrides, and timezone-aware recurrence calculations."""

from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import json_text
from .colab_names import fingerprint_workflow
from .models import Profile, Workflow
from .workflows import _duration, load_workflow, parse_workflow, workflow_path


_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_INTERVAL_UNITS = {"every_hours": 3600, "every_minutes": 60}
_TOLERANCE_UNITS = {"tolerance_hours": 3600, "tolerance_minutes": 60}
_WINDOW = {"start_time", "stop_time", "start_day", "stop_day"}
_TIMING = {"at", "days"} | _WINDOW | _INTERVAL_UNITS.keys() | _TOLERANCE_UNITS.keys()
_STEP_OPTIONS = {"params", "timeout_seconds", "retries", "retry_safe", "retry_delay_seconds"}
_TASK_OPTIONS = _TIMING | _STEP_OPTIONS | {"enabled", "type", "task", "workflow"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _interval_delta(unit: str, value: float) -> timedelta:
    return timedelta(hours=value) if unit == "every_hours" else timedelta(minutes=value)


@dataclass(frozen=True)
class Recurrence:
    type: str
    zone: ZoneInfo
    at: time | None = None
    days: tuple[int, ...] = ()
    every_hours: float | None = None
    tolerance_hours: tuple[float, float] | None = None
    every_minutes: float | None = None
    tolerance_minutes: tuple[float, float] | None = None
    stop_time: time | None = None
    stop_day: int | None = None

    def stop_for(self, occurrence: datetime) -> datetime | None:
        if self.stop_time is None:
            return None
        local = occurrence.astimezone(self.zone)
        offset = (self.stop_day - local.weekday()) % 7 if self.type == "weekly" else 0
        day = local.date() + timedelta(days=offset)
        candidate = datetime.combine(day, self.stop_time, self.zone).astimezone(timezone.utc)
        if candidate <= occurrence:
            day += timedelta(days=7 if self.type == "weekly" else 1)
            candidate = datetime.combine(day, self.stop_time, self.zone).astimezone(timezone.utc)
        return candidate

    def next_run(self, now: datetime, *, initial: bool = False) -> datetime:
        """Catch up today's first occurrence; subsequent occurrences are in the future."""
        now = now.astimezone(timezone.utc)
        if self.type == "interval":
            if initial:
                return now
            unit = "every_minutes" if self.every_minutes is not None else "every_hours"
            interval = getattr(self, unit)
            for tolerance_unit, seconds in _TOLERANCE_UNITS.items():
                bounds = getattr(self, tolerance_unit)
                if bounds is not None:
                    interval += random.uniform(*bounds) * (seconds / _INTERVAL_UNITS[unit])
            return now + _interval_delta(unit, interval)
        today = now.astimezone(self.zone).date()
        if initial and self.stop_time is not None:
            for offset in range(8):
                day = today - timedelta(days=offset)
                if self.type == "weekly" and day.weekday() not in self.days:
                    continue
                candidate = datetime.combine(day, self.at, self.zone).astimezone(timezone.utc)
                if candidate <= now < self.stop_for(candidate):
                    return candidate
        for offset in range(8):
            day = today + timedelta(days=offset)
            if self.type == "weekly" and day.weekday() not in self.days:
                continue
            # fold=0 selects the first occurrence on a repeated DST clock time.
            # A nonexistent local time normalizes forward by the DST gap in UTC.
            candidate = datetime.combine(day, self.at, self.zone).astimezone(timezone.utc)
            if (initial and offset == 0) or candidate > now:
                return candidate
        raise ValueError("Cannot find the next scheduled occurrence.")

    def as_dict(self) -> dict:
        result = {"type": self.type, "timezone": self.zone.key}
        if self.stop_time is not None:
            result.update(start_time=self.at.strftime("%H:%M"), stop_time=self.stop_time.strftime("%H:%M"))
            if self.type == "weekly":
                result.update(start_day=_DAYS[self.days[0]], stop_day=_DAYS[self.stop_day])
            return result
        if self.at is not None:
            result["at"] = self.at.strftime("%H:%M")
        if self.type == "weekly":
            result["days"] = [_DAYS[day] for day in self.days]
        if self.every_hours is not None:
            result["every_hours"] = self.every_hours
        if self.tolerance_hours is not None:
            result["tolerance_hours"] = list(self.tolerance_hours)
        if self.every_minutes is not None:
            result["every_minutes"] = self.every_minutes
        if self.tolerance_minutes is not None:
            result["tolerance_minutes"] = list(self.tolerance_minutes)
        return result


@dataclass(frozen=True)
class TelegramUpdates:
    task_errors: bool = True
    task_start: bool = False
    Task_finish: bool = False


def _telegram_updates(value) -> TelegramUpdates:
    options = _object(value, "telegram_updates", {"task_errors", "task_start", "Task_finish"})
    if any(type(enabled) is not bool for enabled in options.values()):
        raise ValueError("telegram_updates values must be booleans.")
    return TelegramUpdates(**options)


@dataclass(frozen=True)
class ScheduledJob:
    source: str
    profile: Profile
    scheme: str
    id: str
    recurrence: Recurrence
    workflow: Workflow
    telegram_updates: TelegramUpdates = field(default_factory=TelegramUpdates)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.source, self.profile.name, self.id

    @property
    def fingerprint(self) -> str:
        definition = {"schedule": self.recurrence.as_dict(), "workflow": fingerprint_workflow(self.workflow)}
        return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


def _object(value, label: str, allowed: set | None = None) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    if allowed is not None and (unknown := set(value) - allowed):
        raise ValueError(f"Unknown {label} options: {', '.join(sorted(unknown))}")
    return value


def _enabled(data: dict, label: str) -> bool:
    enabled = data.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError(f"enabled for {label} must be a boolean.")
    return enabled


def _zone(value) -> ZoneInfo:
    if not isinstance(value, str) or not value:
        raise ValueError("timezone must be an IANA timezone name, for example UTC or Europe/London.")
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError(f"Unknown timezone: {value!r}") from error


def _tolerance(value, label: str) -> tuple[float, float]:
    if (not isinstance(value, list) or len(value) != 2
            or any(type(bound) not in (int, float) for bound in value)):
        raise ValueError(f"{label} must be a two-number range [minimum, maximum].")
    try:
        lower, upper = (float(bound) for bound in value)
    except OverflowError as error:
        raise ValueError(f"{label} bounds must be finite numbers.") from error
    if not math.isfinite(lower) or not math.isfinite(upper):
        raise ValueError(f"{label} bounds must be finite numbers.")
    if lower > upper:
        raise ValueError(f"{label} minimum must not exceed its maximum.")
    return lower, upper


def _interval_definition(raw: dict) -> dict:
    units = set(raw) & _INTERVAL_UNITS.keys()
    if len(units) != 1:
        raise ValueError("Interval tasks require exactly one of every_hours or every_minutes.")
    tolerance_units = set(raw) & _TOLERANCE_UNITS.keys()
    if len(tolerance_units) > 1:
        raise ValueError("Use only one of tolerance_hours or tolerance_minutes.")
    unit = units.pop()
    value = _duration(raw[unit], unit)
    definition = {unit: value}
    intervals = [(value, unit)]
    if tolerance_units:
        tolerance_unit = tolerance_units.pop()
        bounds = _tolerance(raw[tolerance_unit], tolerance_unit)
        definition[tolerance_unit] = bounds
        multiplier = _TOLERANCE_UNITS[tolerance_unit] / _INTERVAL_UNITS[unit]
        intervals.extend((value + bound * multiplier, f"{unit} + {tolerance_unit}") for bound in bounds)
    for interval, label in intervals:
        _duration(interval, label)
        try:
            delta = _interval_delta(unit, interval)
            if delta <= timedelta(0):
                raise ValueError(f"{label} is too small.")
            utcnow() + delta
        except OverflowError as error:
            raise ValueError(f"{label} is too large.") from error
    return definition


def _definition(task_id: str, raw: dict, zone: ZoneInfo, config_dir: str | Path):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", task_id):
        raise ValueError(f"Invalid scheduled task id: {task_id!r}")
    _object(raw, f"task {task_id}", _TASK_OPTIONS)
    enabled = _enabled(raw, task_id)
    kind = raw.get("type")
    if kind not in ("daily", "weekly", "interval"):
        raise ValueError(f"Task {task_id} type must be daily, weekly, or interval.")
    timing = {"daily": {"at", "start_time", "stop_time"}, "weekly": {"at", "days"} | _WINDOW,
              "interval": _INTERVAL_UNITS.keys() | _TOLERANCE_UNITS.keys()}[kind]
    if incompatible := (set(raw) & _TIMING) - timing:
        raise ValueError(f"Task {task_id} has incompatible {kind} fields: {', '.join(sorted(incompatible))}")
    at, days, interval, stop_clock, stop_day = None, (), {}, None, None
    if kind == "interval":
        interval = _interval_definition(raw)
    else:
        windowed = "workflow" in raw or bool(set(raw) & _WINDOW)
        if windowed:
            required = {"start_time", "stop_time"} | ({"start_day", "stop_day"} if kind == "weekly" else set())
            if missing := required - set(raw):
                raise ValueError(f"Task {task_id} requires {', '.join(sorted(missing))} for a {kind} workflow window.")
            if set(raw) & {"at", "days"}:
                raise ValueError(f"Task {task_id}: use start_time/stop_time and start_day/stop_day instead of at/days.")
            try:
                if not isinstance(raw["stop_time"], str) or not re.fullmatch(r"\d{2}:\d{2}", raw["stop_time"]):
                    raise ValueError
                stop_clock = time.fromisoformat(raw["stop_time"])
            except ValueError as error:
                raise ValueError(f"Task {task_id} stop_time must be a valid 24-hour HH:MM clock time.") from error
        value = raw.get("start_time") if windowed else raw.get("at")
        if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
            raise ValueError(f"Task {task_id} {'start_time' if windowed else 'at'} must use 24-hour HH:MM format.")
        try:
            at = time.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"Task {task_id} has an invalid clock time: {value!r}") from error
        if kind == "weekly":
            if windowed:
                for field in ("start_day", "stop_day"):
                    if not isinstance(raw[field], str) or raw[field].lower() not in _DAYS:
                        raise ValueError(f"Task {task_id} {field} must be a weekday name.")
                values = [raw["start_day"]]
                stop_day = _DAYS.index(raw["stop_day"].lower())
            else:
                values = raw.get("days")
            if (not isinstance(values, list) or not values
                    or any(not isinstance(day, str) or day.lower() not in _DAYS for day in values)):
                raise ValueError(f"Task {task_id} days must be a nonempty array of weekday names.")
            days = tuple(sorted({_DAYS.index(day.lower()) for day in values}))
    if "workflow" in raw:
        if set(raw) & ((_STEP_OPTIONS - {"params"}) | {"task"}):
            raise ValueError(f"Task {task_id}: put task and retry options in the workflow TOML.")
        value = raw["workflow"]
        if not isinstance(value, str) or not value:
            raise ValueError(f"Task {task_id} workflow must be a name or TOML path.")
        params = _object(raw.get("params", {}), f"workflow params for {task_id}")
        workflow = load_workflow(workflow_path(value, config_dir), params=params)
        if any(step.wait_until_stop for step in workflow.steps) and stop_clock is None:
            raise ValueError(f"Workflow {workflow.name} requires a daily or weekly start/stop window.")
    else:
        step = {key: raw[key] for key in _STEP_OPTIONS if key in raw}
        step.update(id=task_id, task=raw.get("task", task_id))
        workflow = parse_workflow({"name": f"schedule.{task_id}", "steps": [step]})
    return Recurrence(kind, zone, at, days, **interval, stop_time=stop_clock, stop_day=stop_day), workflow, enabled


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def load_schedule(path: str | Path, profiles: list[Profile], config_dir: str | Path = "config") -> list[ScheduledJob]:
    """Validate the whole file before returning jobs for enabled assigned profiles."""
    return _load_schedule(path, profiles, config_dir, _definition, _TASK_OPTIONS)


def _load_schedule(path, profiles, config_dir, definition, task_options):
    """Shared scheme assignments and overrides for both scheduler formats."""
    path = Path(path).expanduser().resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        json_text(data)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read JSON schedule {path}: {error}") from error
    _object(data, "schedule", {"timezone", "schemes", "profiles", "telegram_updates"})
    telegram_updates = _telegram_updates(data.get("telegram_updates", {}))
    default_zone = _zone(data.get("timezone", "UTC"))
    schemes = _object(data.get("schemes"), "schemes")
    assignments = _object(data.get("profiles"), "profiles")
    if not schemes or not assignments:
        raise ValueError("A schedule requires at least one scheme and profile assignment.")
    known = {profile.name for profile in profiles}
    if missing := set(assignments) - known:
        raise ValueError(f"Unknown scheduled profiles: {', '.join(sorted(missing))}")
    for name, scheme in schemes.items():
        _object(scheme, f"scheme {name}", {"timezone", "tasks"})
        zone = _zone(scheme.get("timezone", default_zone.key))
        tasks = _object(scheme.get("tasks"), f"tasks in scheme {name}")
        if not tasks:
            raise ValueError(f"Scheme {name} requires at least one task.")
        for task_id, raw in tasks.items():
            definition(task_id, raw, zone, config_dir)
    jobs = []
    for profile in profiles:
        if profile.name not in assignments:
            continue
        assignment = _object(assignments[profile.name], f"profile {profile.name}",
                             {"scheme", "overrides", "enabled"})
        enabled = _enabled(assignment, profile.name)
        name = assignment.get("scheme")
        if not isinstance(name, str) or name not in schemes:
            raise ValueError(f"Unknown scheme {name!r} for profile {profile.name}.")
        scheme = schemes[name]
        zone = _zone(scheme.get("timezone", default_zone.key))
        overrides = _object(assignment.get("overrides", {}), f"overrides for {profile.name}")
        if missing := set(overrides) - set(scheme["tasks"]):
            raise ValueError(f"Unknown task overrides for {profile.name}: {', '.join(sorted(missing))}")
        for task_id, base in scheme["tasks"].items():
            override = _object(overrides.get(task_id, {}), f"override {task_id}", task_options)
            merged = dict(base)
            if "type" in override and override["type"] != base.get("type"):
                for key in _TIMING:
                    merged.pop(key, None)
            # A single replacement unit supersedes the inherited counterpart;
            # two explicitly provided units remain a configuration error.
            for units in (_INTERVAL_UNITS, _TOLERANCE_UNITS):
                replacements = set(override) & units.keys()
                if len(replacements) == 1:
                    for key in units.keys() - replacements:
                        merged.pop(key, None)
            merged.update(override)
            if "workflow" in merged and "params" in override:
                base_params = _object(base.get("params", {}), f"workflow params for {task_id}")
                override_params = _object(override["params"], f"workflow params override for {task_id}")
                merged["params"] = {**base_params, **override_params}
            recurrence, workflow, task_enabled = definition(task_id, merged, zone, config_dir)
            if enabled and profile.enabled and task_enabled:
                jobs.append(ScheduledJob(str(path), profile, name, task_id, recurrence, workflow, telegram_updates))
    return jobs
