"""Durable execution history. Reading history never creates a database."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

from .config import json_text
from .colab_names import driver_name
from .models import Workflow


def default_state_db() -> Path:
    """Locate this installation's SQLite file independently of the working directory."""
    root = Path(__file__).resolve().parents[1]
    if (root / "pyproject.toml").is_file() and (root / "scripts/install_scheduler_service.py").is_file():
        return root / "data/runs.sqlite"
    # A wheel's site-packages directory can be read-only or replaced on upgrade.
    state_home = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state_home.is_absolute():
        state_home = Path.home() / ".local/state"
    return state_home / "zepuppeteer/runs.sqlite"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _task_result(row) -> dict:
    return {"success": row["status"] in ("success", "skipped"), "error": row["error"] or "",
            "task": row["task"], "status": row["status"], "message": row["message"],
            "outputs": json.loads(row["outputs_json"])}


class StateStore:
    def __init__(self, path: str | Path | None = None):
        self.path = default_state_db() if path is None else Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, workflow TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, finished_at TEXT, artifact_dir TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profile_runs (
                run_id TEXT NOT NULL REFERENCES runs(id), profile TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT, finished_at TEXT, error TEXT,
                PRIMARY KEY (run_id, profile)
            );
            CREATE TABLE IF NOT EXISTS step_runs (
                run_id TEXT NOT NULL, profile TEXT NOT NULL, step_id TEXT NOT NULL,
                task TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                started_at TEXT, finished_at TEXT, outputs_json TEXT NOT NULL DEFAULT '{}',
                message TEXT NOT NULL DEFAULT '', error TEXT, artifact_dir TEXT,
                PRIMARY KEY (run_id, profile, step_id),
                FOREIGN KEY (run_id, profile) REFERENCES profile_runs(run_id, profile)
            );
            CREATE TABLE IF NOT EXISTS profile_sign_in_pauses (
                profile TEXT PRIMARY KEY, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profile_attention_pauses (
                profile TEXT PRIMARY KEY, kind TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sign_in_notices (
                run_id TEXT NOT NULL, profile TEXT NOT NULL, step_id TEXT NOT NULL,
                workflow TEXT NOT NULL, task TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
                delivered_at TEXT, claimed_until REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (run_id, profile, step_id)
            );
            CREATE INDEX IF NOT EXISTS pending_sign_in_notices ON sign_in_notices(claimed_until)
                WHERE delivered_at IS NULL;
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def begin_run(self, run_id: str, workflow: Workflow, profiles, artifact_dir: Path) -> None:
        with self.connection:
            self.connection.execute("INSERT INTO runs VALUES (?, ?, 'running', ?, NULL, ?)",
                                    (run_id, workflow.name, now(), str(artifact_dir)))
            for profile in profiles:
                self.connection.execute("INSERT INTO profile_runs (run_id, profile, status) VALUES (?, ?, 'pending')",
                                        (run_id, profile.name))
                self.connection.executemany(
                    "INSERT INTO step_runs (run_id, profile, step_id, task, status) VALUES (?, ?, ?, ?, 'pending')",
                    [(run_id, profile.name, step.id, step.task) for step in workflow.steps])

    def start_profile(self, run_id: str, profile: str) -> None:
        with self.connection:
            self.connection.execute("""UPDATE profile_runs SET status='running', started_at=COALESCE(started_at, ?),
                finished_at=NULL, error=NULL WHERE run_id=? AND profile=?""",
                                    (now(), run_id, profile))

    def sign_in_reason(self, profile: str) -> str | None:
        row = self.connection.execute(
            "SELECT reason FROM profile_sign_in_pauses WHERE profile=? UNION ALL "
            "SELECT reason FROM profile_attention_pauses WHERE profile=? LIMIT 1", (profile, profile)).fetchone()
        return row["reason"] if row else None

    def pause_profile(self, profile, reason, kind="attention"):
        with self.connection:
            self.connection.execute("INSERT INTO profile_attention_pauses VALUES (?, ?, ?) "
                                    "ON CONFLICT(profile) DO UPDATE SET kind=excluded.kind, reason=excluded.reason",
                                    (profile, kind, reason))

    def resume_profile(self, profile: str) -> bool:
        with self.connection:
            count = self.connection.execute("DELETE FROM profile_sign_in_pauses WHERE profile=?", (profile,)).rowcount
            count += self.connection.execute("DELETE FROM profile_attention_pauses WHERE profile=?", (profile,)).rowcount
            return count > 0

    def sign_in_failure(self, run_id: str, profile: str) -> str | None:
        row = self.connection.execute("SELECT reason FROM sign_in_notices "
            "WHERE run_id=? AND profile=? AND kind IN ('required', 'attention')", (run_id, profile)).fetchone()
        return row["reason"] if row else None

    def require_attention(self, run_id, profile, workflow, step_id, task, reason, kind="attention"):
        with self.connection:
            self.connection.execute("INSERT INTO profile_attention_pauses VALUES (?, ?, ?) "
                                    "ON CONFLICT(profile) DO UPDATE SET kind=excluded.kind, reason=excluded.reason",
                                    (profile, kind, reason))
            self.connection.execute("INSERT OR IGNORE INTO sign_in_notices "
                                    "(run_id, profile, step_id, workflow, task, kind, reason) VALUES (?, ?, ?, ?, ?, 'attention', ?)",
                                    (run_id, profile, step_id, workflow, task, reason))
            self.connection.execute("UPDATE step_runs SET status='failed', finished_at=?, error=?, attempts=MAX(attempts,1) "
                                    "WHERE run_id=? AND profile=? AND step_id=?", (now(), reason, run_id, profile, step_id))
            self._skip_sign_in_steps(run_id, profile, workflow, reason)

    def require_sign_in(self, run_id, profile, workflow, step_id, task, reason):
        """Commit the detecting failure, profile pause, skips and messages together."""
        with self.connection:
            self.connection.execute("INSERT OR IGNORE INTO profile_sign_in_pauses VALUES (?, ?)", (profile, reason))
            self.connection.execute("""INSERT OR IGNORE INTO sign_in_notices
                (run_id, profile, step_id, workflow, task, kind, reason) VALUES (?, ?, ?, ?, ?, 'required', ?)""",
                (run_id, profile, step_id, workflow, task, reason))
            detected_at = now()
            self.connection.execute("""UPDATE step_runs SET status='failed', finished_at=?, error=?,
                started_at=COALESCE(started_at, ?), attempts=MAX(attempts, 1)
                WHERE run_id=? AND profile=? AND step_id=?""", (detected_at, reason, detected_at, run_id, profile, step_id))
            self._skip_sign_in_steps(run_id, profile, workflow, reason)

    def _skip_sign_in_steps(self, run_id, profile, workflow, reason):
        attention = self.connection.execute("SELECT 1 FROM profile_attention_pauses WHERE profile=?", (profile,)).fetchone()
        kind = "attention_skipped" if attention else "skipped"
        # An interrupted step is eligible for replay. Skip it as well as future steps,
        # but keep successful steps and the original failed attempt in history.
        self.connection.execute("""INSERT OR IGNORE INTO sign_in_notices
            (run_id, profile, step_id, workflow, task, kind, reason)
            SELECT run_id, profile, step_id, ?, task, ?, ? FROM step_runs
            WHERE run_id=? AND profile=? AND status IN ('pending', 'running', 'cancelled') ORDER BY rowid""",
            (workflow, kind, reason, run_id, profile))
        self.connection.execute("""UPDATE step_runs SET status='skipped', finished_at=?, message=?, error=NULL
            WHERE run_id=? AND profile=? AND status IN ('pending', 'running', 'cancelled')""",
            (now(), f"Skipped because {'manual attention' if attention else 'sign-in'} is required. {reason}", run_id, profile))

    def skip_sign_in_steps(self, run_id, profile, workflow, reason):
        with self.connection:
            self._skip_sign_in_steps(run_id, profile, workflow, reason)

    def skip_legacy_task_if_paused(self, run_id, profile, task):
        # Legacy file tasks have no workflow/step history of their own.
        with self.connection:
            return self.connection.execute("""INSERT INTO sign_in_notices
                (run_id, profile, step_id, workflow, task, kind, reason)
                SELECT ?, profile, ?, 'legacy', ?, kind, reason
                FROM (SELECT profile, reason, 'skipped' AS kind FROM profile_sign_in_pauses UNION ALL
                      SELECT profile, reason, 'attention_skipped' AS kind FROM profile_attention_pauses) WHERE profile=?""",
                (run_id, task, task, profile)).rowcount == 1

    def expire_run(self, run_id: str, error: str) -> None:
        """Close only the expired occurrence; other workflows keep their checkpoints."""
        with self.connection:
            self.connection.execute("UPDATE step_runs SET status='skipped', finished_at=?, message=? "
                                    "WHERE run_id=? AND status IN ('pending', 'running', 'cancelled')",
                                    (now(), error, run_id))
            self.connection.execute("UPDATE profile_runs SET status='failed', finished_at=?, error=? "
                                    "WHERE run_id=? AND status NOT IN ('success', 'skipped')", (now(), error, run_id))
            self.connection.execute("UPDATE runs SET status='failed', finished_at=? WHERE id=?", (now(), run_id))

    def resume_unfinished_run(self, run_id: str) -> None:
        """Recover a crash between recording an attempt failure and scheduling its retry."""
        with self.connection:
            self.connection.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id=?", (run_id,))
            self.connection.execute("UPDATE profile_runs SET status='pending', finished_at=NULL, error=NULL "
                                    "WHERE run_id=? AND status='failed'", (run_id,))
            self.connection.execute("UPDATE step_runs SET status='pending', finished_at=NULL, error=NULL, message='' "
                                    "WHERE run_id=? AND (status='failed' OR "
                                    "(status='skipped' AND message LIKE 'Workflow unfinished:%'))", (run_id,))

    def workflow_checkpoint(self, run_id: str, workflow: Workflow, profiles):
        """Validate the identity of a persisted workflow before reusing its steps."""
        row = self.connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        actual_profiles = {item[0] for item in self.connection.execute(
            "SELECT profile FROM profile_runs WHERE run_id=?", (run_id,))}
        actual_steps = {tuple(item) for item in self.connection.execute(
            "SELECT profile, step_id, task FROM step_runs WHERE run_id=?", (run_id,))}
        expected_steps = {(profile.name, step.id, step.task) for profile in profiles for step in workflow.steps}
        def identity(step):
            return step[0], driver_name(step[1]), driver_name(step[2])
        expected = {identity(step): step for step in expected_steps}
        actual = {identity(step): step for step in actual_steps}
        if (driver_name(row["workflow"]) != driver_name(workflow.name)
                or actual_profiles != {profile.name for profile in profiles}
                or actual.keys() != expected.keys() or len(actual) != len(actual_steps)
                or len(expected) != len(expected_steps)):
            raise ValueError(f"Workflow checkpoint does not match the current workflow: {run_id}")
        if row["workflow"] != workflow.name or actual_steps != expected_steps:
            # Only namespace-equivalent identities reach this branch. Preserve all
            # attempts, outputs, states, and times so completed work is not replayed.
            with self.connection:
                self.connection.execute("UPDATE runs SET workflow=? WHERE id=?", (workflow.name, run_id))
                for key, (profile, step_id, task) in actual.items():
                    _, new_id, new_task = expected[key]
                    self.connection.execute("UPDATE step_runs SET step_id=?, task=? "
                                            "WHERE run_id=? AND profile=? AND step_id=?",
                                            (new_id, new_task, run_id, profile, step_id))
            row = self.connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return row

    def finish_profile(self, run_id: str, profile: str, status: str, error: str | None = None) -> None:
        with self.connection:
            self.connection.execute("UPDATE profile_runs SET status=?, finished_at=?, error=? WHERE run_id=? AND profile=?",
                                    (status, now(), error, run_id, profile))

    def start_step(self, run_id: str, profile: str, step_id: str, artifact_dir: Path) -> str | None:
        with self.connection:
            started = self.connection.execute("""UPDATE step_runs SET status='running', attempts=attempts+1,
                started_at=?, finished_at=NULL, error=NULL, artifact_dir=?
                WHERE run_id=? AND profile=? AND step_id=? AND NOT EXISTS
                (SELECT 1 FROM profile_sign_in_pauses WHERE profile=?)""",
                (now(), str(artifact_dir), run_id, profile, step_id, profile))
            return None if started.rowcount else self.sign_in_reason(profile)

    def finish_step(self, run_id: str, profile: str, step_id: str, status: str, *,
                    outputs: dict | None = None, message: str = "", error: str | None = None) -> None:
        encoded = json_text(outputs if outputs is not None else {})
        with self.connection:
            self.connection.execute("""UPDATE step_runs SET status=?, finished_at=?, outputs_json=?, message=?, error=?
                WHERE run_id=? AND profile=? AND step_id=?""",
                (status, now(), encoded, message, error, run_id, profile, step_id))

    def skip_pending(self, run_id: str, profile: str, reason: str) -> None:
        with self.connection:
            self.connection.execute("""UPDATE step_runs SET status='skipped', finished_at=?, message=?
                WHERE run_id=? AND profile=? AND status='pending'""", (now(), reason, run_id, profile))

    def cancel_running(self, run_id: str, profile: str) -> None:
        with self.connection:
            self.connection.execute("""UPDATE step_runs SET status='cancelled', finished_at=?, error='Cancelled'
                WHERE run_id=? AND profile=? AND status='running'""", (now(), run_id, profile))

    def fail_running(self, run_id: str, profile: str, error: str) -> None:
        with self.connection:
            self.connection.execute("""UPDATE step_runs SET status='failed', finished_at=?, error=?
                WHERE run_id=? AND profile=? AND status='running'""", (now(), error, run_id, profile))

    def finish_run(self, run_id: str, status: str, *, preserve_pending: bool = False) -> None:
        with self.connection:
            self.connection.execute("UPDATE runs SET status=?, finished_at=? WHERE id=?", (status, now(), run_id))
            if preserve_pending:
                return
            self.connection.execute("""UPDATE profile_runs SET status='skipped', finished_at=?, error='Run stopped before this profile'
                WHERE run_id=? AND status='pending'""", (now(), run_id))
            self.connection.execute("""UPDATE step_runs SET status='skipped', finished_at=?, message='Run stopped before this step'
                WHERE run_id=? AND status='pending'""", (now(), run_id))

    def task_results(self, run_id: str) -> dict:
        results = {}
        for row in self.connection.execute("SELECT * FROM step_runs WHERE run_id=? ORDER BY rowid", (run_id,)):
            results.setdefault(row["profile"], {})[row["step_id"]] = _task_result(row)
        return results

    def failure_text(self, run_id: str) -> str:
        return "; ".join(row["error"] for row in self.connection.execute(
            "SELECT error FROM profile_runs WHERE run_id=? AND status='failed' AND error IS NOT NULL ORDER BY rowid",
            (run_id,)))


def read_sign_in_pauses(path: str | Path) -> dict[str, str]:
    """Read current pauses without creating a database or migrating an older one."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        return {}
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        pauses = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='profile_sign_in_pauses'").fetchone():
            pauses.update(db.execute("SELECT profile, reason FROM profile_sign_in_pauses"))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='profile_attention_pauses'").fetchone():
            pauses.update(db.execute("SELECT profile, reason FROM profile_attention_pauses"))
        return pauses
    finally:
        db.close()


def read_history(path: str | Path, *, limit: int = 20, run_id: str | None = None):
    if not 1 <= limit <= 1000:
        raise ValueError("History limit must be between 1 and 1000.")
    path = Path(path).expanduser().resolve()
    if not path.exists():
        if run_id:
            raise ValueError(f"Unknown run: {run_id}")
        return []
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if run_id is None:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,))]
        row = connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown run: {run_id}")
        result = dict(row)
        result["profiles"] = [dict(item) for item in connection.execute(
            "SELECT * FROM profile_runs WHERE run_id=? ORDER BY rowid", (run_id,))]
        result["steps"] = []
        for row in connection.execute("SELECT * FROM step_runs WHERE run_id=? ORDER BY rowid", (run_id,)):
            step = dict(row)
            step["result"] = _task_result(row)
            step["outputs"] = json.loads(step.pop("outputs_json"))
            result["steps"].append(step)
        return result
    finally:
        connection.close()
