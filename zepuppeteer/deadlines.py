"""Resolve clock cutoffs against the original scheduled occurrence, including after reboot."""

from datetime import datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_stop_at_time(value) -> time | datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("stop_at_time must be HH:MM or an ISO timestamp with a timezone offset.")
    try:
        if re.fullmatch(r"\d{2}:\d{2}", value):
            return time.fromisoformat(value)
        result = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        if result.tzinfo is not None:
            return result
    except ValueError:
        pass
    raise ValueError("stop_at_time must be HH:MM or an ISO timestamp with a timezone offset.")


def resolve_stop_at_time(value, anchor: datetime, zone: str = "UTC") -> datetime:
    parsed = parse_stop_at_time(value)
    if isinstance(parsed, datetime):
        return parsed.astimezone(timezone.utc)
    local = anchor.astimezone(ZoneInfo(zone))
    day = local.date()
    candidate = datetime.combine(day, parsed, local.tzinfo)
    if candidate.astimezone(timezone.utc) <= anchor.astimezone(timezone.utc):
        candidate = datetime.combine(day + timedelta(days=1), parsed, local.tzinfo)
    return candidate.astimezone(timezone.utc)
