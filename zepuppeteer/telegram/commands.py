"""Durable, sequential workflow requests from the configured Telegram chat."""

import asyncio
from datetime import datetime
import hashlib
from pathlib import Path
import re
import shlex
import sys
from uuid import uuid4

from .notifications import _send_telegram
from ..profiles import load_profile
from ..schedule_config import utcnow
from ..workflows import load_workflow, workflow_backend


def initialize(state):
    state.connection.executescript("""
        CREATE TABLE IF NOT EXISTS telegram_requests (
            id TEXT PRIMARY KEY, bot TEXT NOT NULL, update_id INTEGER NOT NULL,
            workflow TEXT NOT NULL, profile TEXT NOT NULL, created_at TEXT NOT NULL,
            status TEXT NOT NULL, finished_at TEXT, UNIQUE(bot, update_id)
        );
        CREATE TABLE IF NOT EXISTS telegram_control_receipts (
            bot TEXT NOT NULL, update_id INTEGER NOT NULL, reply TEXT NOT NULL,
            PRIMARY KEY (bot, update_id)
        );
        CREATE TABLE IF NOT EXISTS telegram_sessions (
            id TEXT PRIMARY KEY, command TEXT NOT NULL, profiles_json TEXT NOT NULL,
            started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, stopped_at TEXT
        );
        CREATE TABLE IF NOT EXISTS telegram_schedule_definitions (
            config TEXT NOT NULL, profile TEXT NOT NULL, task_id TEXT NOT NULL,
            timing_json TEXT NOT NULL, PRIMARY KEY(config, profile, task_id)
        );
    """)


def request_reply(text, state, token, update_id, **options):
    if not isinstance(text, str) or not text.startswith("/"):
        return None
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
    if command not in {"/run", "/stop", "/requests"}:
        return None
    bot = hashlib.sha256(token.encode()).hexdigest()
    with state.connection:
        existing = state.connection.execute("SELECT reply FROM telegram_control_receipts WHERE bot=? AND update_id=?",
                                             (bot, update_id)).fetchone()
        if existing:
            return existing["reply"]
        reply = _request_reply(text, state, token, update_id, **options)
        state.connection.execute("INSERT INTO telegram_control_receipts VALUES (?, ?, ?)", (bot, update_id, reply))
    return reply


def _request_reply(text, state, token, update_id, *, sent_at=None, profiles_dir="./profiles", config_dir="./config"):
    if not isinstance(text, str) or not text.startswith("/"):
        return None
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
    if command not in {"/run", "/stop", "/requests"}:
        return None
    bot = hashlib.sha256(token.encode()).hexdigest()
    if command != "/requests" and sent_at is not None and utcnow().timestamp() - sent_at > 300:
        return "This start/stop command is over five minutes old and was not executed. Send it again."
    try:
        parts = shlex.split(text)
    except ValueError:
        return "Invalid quoting. Use /run WORKFLOW PROFILE or /stop REQUEST_ID."
    if command == "/requests":
        rows = state.connection.execute("SELECT * FROM telegram_requests WHERE bot=? ORDER BY created_at DESC LIMIT 10",
                                         (bot,)).fetchall()
        return "Workflow requests:\n" + "\n".join(
            f"{r['id']}: {r['workflow']} / {r['profile']} — {r['status']}" for r in rows) if rows else "No workflow requests yet."
    if command == "/stop":
        if len(parts) > 2:
            return "Use /stop REQUEST_ID, or /stop for the current Telegram workflow."
        row = state.connection.execute("""SELECT * FROM telegram_requests WHERE bot=?
            AND status IN ('running','pending','stop_requested') AND (? IS NULL OR id=?)
            ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, created_at LIMIT 1""",
            (bot, parts[1] if len(parts) == 2 else None, parts[1] if len(parts) == 2 else None)).fetchone()
        if row is None:
            return "No matching active Telegram workflow request. Use /requests to list requests."
        state.connection.execute("UPDATE telegram_requests SET status=? WHERE id=?",
            ("cancelled" if row["status"] == "pending" else "stop_requested", row["id"]))
        return f"Stop requested: {row['id']}."
    if len(parts) != 3:
        return 'Use /run WORKFLOW PROFILE (quote a profile name containing spaces).'
    workflow, profile = parts[1:]
    existing = state.connection.execute("SELECT id FROM telegram_requests WHERE bot=? AND update_id=?",
                                         (bot, update_id)).fetchone()
    if existing:
        return f"Workflow request already accepted: {existing['id']}. Use /requests for status."
    if not re.fullmatch(r"[A-Za-z0-9_-]+", workflow) or profile.startswith(".") or any(c in profile for c in "/\\\0"):
        return "Use a configured workflow name and a profile folder name; file paths are not accepted."
    try:
        root = Path(profiles_dir).expanduser().resolve()
        folder = root / profile
        plan = load_workflow(Path(config_dir).expanduser().resolve() / "workflows" / (workflow + ".toml"))
        # Keep rejecting workflows that mix human and driver tasks.
        workflow_backend(plan)
        browser = "camoufox"
        if not folder.is_dir() or folder.is_symlink() or not load_profile(
                folder, browser=browser, defer_browser=bool(state.sign_in_reason(profile))).enabled:
            raise ValueError("Profile is unavailable")
    except Exception as error:
        return f"Cannot use that workflow/profile ({type(error).__name__}). Check its configuration locally."
    identifier = uuid4().hex[:12]
    state.connection.execute("INSERT INTO telegram_requests VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL)",
        (identifier, bot, update_id, workflow, profile, utcnow().isoformat()))
    return f"Queued workflow request {identifier}: {workflow} / {profile}. Use /stop {identifier} to cancel."


async def _stop_process(process):
    if process.returncode is None:
        try:
            process.terminate()  # CLI SIGTERM handler cancels tasks and closes Camoufox.
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), 15)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


async def run_requests(state, token, chat_id, *, profiles_dir="./profiles", config_dir="./config"):
    bot = hashlib.sha256(token.encode()).hexdigest()
    # A terminated controller cannot prove completion; never replay browser actions.
    with state.connection:
        state.connection.execute("""UPDATE telegram_requests SET status='interrupted', finished_at=?
            WHERE bot=? AND status IN ('running','stop_requested')""", (utcnow().isoformat(), bot))
    while True:
        row = state.connection.execute("SELECT * FROM telegram_requests WHERE bot=? AND status='pending' ORDER BY created_at LIMIT 1",
                                         (bot,)).fetchone()
        if row is None:
            await asyncio.sleep(0.5)
            continue
        process = None
        status = "failed"
        try:
            if (utcnow() - datetime.fromisoformat(row["created_at"])).total_seconds() > 300:
                status = "expired"
            else:
                with state.connection:
                    state.connection.execute("UPDATE telegram_requests SET status='running' WHERE id=?", (row["id"],))
                log_dir = state.path.parent / "telegram-requests"
                log_dir.mkdir(parents=True, exist_ok=True)
                with (log_dir / (row["id"] + ".log")).open("ab") as log:
                    process = await asyncio.create_subprocess_exec(
                        sys.executable, "-m", "zepuppeteer", "run", "--workflow", row["workflow"],
                        "--profile", row["profile"], "--profiles-dir", str(Path(profiles_dir).resolve()),
                        "--config-dir", str(Path(config_dir).resolve()), "--state-db", str(state.path),
                        "--no-install", stdout=log, stderr=log)
                    waiting = asyncio.create_task(process.wait())
                    try:
                        while not waiting.done():
                            current = state.connection.execute("SELECT status FROM telegram_requests WHERE id=?", (row["id"],)).fetchone()
                            if current["status"] == "stop_requested":
                                await _stop_process(process)
                                status = "cancelled"
                                break
                            await asyncio.wait({waiting}, timeout=0.25)
                        if status != "cancelled":
                            status = "success" if await waiting == 0 else "failed"
                    finally:
                        if process.returncode is None:
                            await _stop_process(process)
                        await waiting
        except asyncio.CancelledError:
            if process is not None:
                await _stop_process(process)
            status = "interrupted"
            raise
        except Exception:
            status = "failed"
        finally:
            with state.connection:
                state.connection.execute("UPDATE telegram_requests SET status=?, finished_at=? WHERE id=?",
                                         (status, utcnow().isoformat(), row["id"]))
        try:
            await asyncio.to_thread(_send_telegram, token, chat_id,
                                    f"Workflow request {row['id']}: {status}. Use /history for saved results.")
        except Exception:
            pass  # Status remains available through /requests after delivery failures.
