"""Remove saved scheduling state so a configuration can be planned afresh."""

from contextlib import closing
from pathlib import Path
from datetime import date
import sqlite3


_SCHEDULING_TABLES = ("schedule_entries", "scheduler_notices", "scheduler_notice_delivery",
                      "telegram_schedule_definitions", "auto_schedule_messages")


def _tables(connection):
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _schedule_sources(connection, source, tables):
    sources = {source}
    if "auto_schedule_days" in tables:
        sources.update(row[0] for row in connection.execute(
            "SELECT execution_source FROM auto_schedule_days WHERE config=?", (source,)))
    # Also remove orphaned daily entries, without matching similarly named files.
    prefix = f"auto_scheduler:{source}:"
    for table in _SCHEDULING_TABLES:
        if table not in tables:
            continue
        for (candidate,) in connection.execute(
                f"SELECT DISTINCT config FROM {table} WHERE substr(config,1,?)=?", (len(prefix), prefix)):
            suffix = candidate[len(prefix):]
            try:
                if len(suffix) == 10 and date.fromisoformat(suffix).isoformat() == suffix:
                    sources.add(candidate)
            except ValueError:
                continue
    return sources


def _removal_counts(connection, source, sources, tables):
    counts = {}
    for table in _SCHEDULING_TABLES:
        counts[table] = (sum(connection.execute(f"SELECT COUNT(*) FROM {table} WHERE config=?", (item,)).fetchone()[0]
                             for item in sources) if table in tables else 0)
    for table in ("auto_schedule_days", "discontinued_schedules"):
        counts[table] = (connection.execute(f"SELECT COUNT(*) FROM {table} WHERE config=?", (source,)).fetchone()[0]
                         if table in tables else 0)
    return counts


def remove_saved_schedule(connection, schedule):
    """Delete scheduling state; caller holds the scheduler lock and write transaction."""
    source = str(Path(schedule).expanduser().resolve())
    tables = _tables(connection)
    sources = _schedule_sources(connection, source, tables)
    counts = _removal_counts(connection, source, sources, tables)
    for table in _SCHEDULING_TABLES:
        if table in tables:
            connection.executemany(f"DELETE FROM {table} WHERE config=?", [(item,) for item in sources])
    for table in ("auto_schedule_days", "discontinued_schedules"):
        if table in tables:
            connection.execute(f"DELETE FROM {table} WHERE config=?", (source,))
    return counts


def discontinued_schedules(connection):
    if connection is None or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='discontinued_schedules' AND type='table'").fetchone():
        return {}
    return dict(connection.execute("SELECT config,discontinued_at FROM discontinued_schedules"))


def read_schedule_status(path, schedule):
    """Read control state and saved-plan counts without creating any files."""
    path = Path(path).expanduser().resolve()
    source = str(Path(schedule).expanduser().resolve())
    result = {"schedule": source, "state_db": str(path), "discontinued_at": None,
              "registered_tasks": 0, "saved_days": [],
              "scheduling_records": {table: 0 for table in (*_SCHEDULING_TABLES, "auto_schedule_days", "discontinued_schedules")}}
    if path.is_file():
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            tables = _tables(db)
            sources = _schedule_sources(db, source, tables)
            if "discontinued_schedules" in tables:
                row = db.execute("SELECT discontinued_at FROM discontinued_schedules WHERE config=?", (source,)).fetchone()
                if row:
                    result["discontinued_at"] = row[0]
            if "auto_schedule_days" in tables:
                for (day,) in db.execute(
                        "SELECT day FROM auto_schedule_days WHERE config=? ORDER BY day", (source,)):
                    result["saved_days"].append(day)
            result["scheduling_records"] = _removal_counts(db, source, sources, tables)
            result["registered_tasks"] = result["scheduling_records"]["schedule_entries"]
    result["discontinued"] = result["discontinued_at"] is not None
    return result


def change_schedule_status(path, schedule, *, discontinue, dry_run=False):
    """Clear this configuration's saved plans atomically under the scheduler lock.

    The resume operation only removes disable markers created by older versions.
    Completed execution history and profile-wide state are retained.
    """
    from .session_scheduler import ScheduleStore, scheduler_lock

    result = read_schedule_status(path, schedule)
    source = result["schedule"]
    if not (Path(source).is_file() or any(result["scheduling_records"].values())):
        raise ValueError(f"No saved schedule or configuration file found at {source}.")
    result.update(action="discontinue" if discontinue else "resume", dry_run=dry_run)
    if dry_run:
        result["would_remove"] = (result["scheduling_records"] if discontinue
                                  else {"discontinued_schedules": result["scheduling_records"]["discontinued_schedules"]})
        return result
    try:
        with scheduler_lock(path):
            if Path(path).expanduser().is_file():
                with ScheduleStore(path) as state, state.connection:
                    state.connection.execute("BEGIN IMMEDIATE")
                    if discontinue:
                        result["removed"] = remove_saved_schedule(state.connection, source)
                    else:
                        deleted = state.connection.execute("DELETE FROM discontinued_schedules WHERE config=?", (source,))
                        result["removed"] = {"discontinued_schedules": deleted.rowcount}
            else:
                result["removed"] = (result["scheduling_records"] if discontinue else {"discontinued_schedules": 0})
            result.update(read_schedule_status(path, source))
            result["ready_for_new_schedule"] = not result["discontinued"] and not result["registered_tasks"] and not result["saved_days"]
    except RuntimeError as error:
        if "Another scheduler is already using" in str(error):
            raise RuntimeError("Stop the scheduler using this database before discontinuing or resuming a schedule.") from error
        raise
    return result
