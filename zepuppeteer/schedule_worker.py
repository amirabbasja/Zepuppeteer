"""One scheduled occurrence per process, with its own desktop environment."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
from datetime import datetime
import json
import hashlib
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace

from .models import NeedsAttention, Profile, SignInRequired, TaskResult
from .profile_desktop import assign_desktop, profile_desktop
from .profile_runtime import _private_directory, profile_runtime
from .execution_policy import ProfileBlocked, ProfileInUse, execution_policy
from .profile_transfer import atomic_write
from .profiles import load_profile
from .runner import run_workflow
from .schedule_config import utcnow
from .state import StateStore
from .workflows import parse_workflow, resolve_tasks, task_platform
from .vpn import vpn_required


def row_id(value):
    return hashlib.sha256(value.encode()).hexdigest()[:20]


async def _wait_worker(process):
    waiting = asyncio.create_task(process.wait())
    try:
        while not waiting.done():
            # Keep the supervisor responsive even on hosts where child-exit
            # notifications are delayed; never cancel the wait on a poll tick.
            await asyncio.wait({waiting}, timeout=1)
        return waiting.result()
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)


async def _stop_worker(process):
    if process.returncode is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
        await asyncio.wait_for(_wait_worker(process), 30)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        # A dedicated process group also contains this worker's desktop server
        # and window manager. Never signal the scheduler's/main desktop's group.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()


def job_payload(job, state, args):
    row = state.entry(job)
    return {"profile": asdict(job.profile), "workflow": asdict(job.workflow),
               "state_db": str(state.path), "artifacts_dir": str(Path(args.artifacts_dir).expanduser().resolve()),
               "executable": args.executable, "no_install": args.no_install, "no_trace": args.no_trace,
               "run_id": row["run_id"], "scheduled_at": row["occurrence_at"],
               "stop_at": row["stop_at"], "timezone": job.recurrence.zone.key,
               "scheduler": "auto_scheduler" if job.recurrence.type == "auto" else "session_scheduler",
               "retry_allowed": row["attempts"] < execution_policy(job.profile).max_attempts}


async def execute_scheduled_job(job, state, args):
    """Launch a worker without changing the scheduler's DISPLAY or other env."""
    display = assign_desktop(job.profile)
    payload = job_payload(job, state, args)
    request = (json.dumps(payload, default=str) + "\n").encode()
    from .profile_desktop import profile_folder
    log_directory = _private_directory(profile_folder(job.profile) / "logs")
    log_path = log_directory / f"{row_id(payload['run_id'])}-worker.log"
    descriptor = os.open(log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "ab") as log, tempfile.TemporaryDirectory(prefix="zep-worker-") as temporary:
        result_path = Path(temporary) / "result.json"
        # The worker sets its final DISPLAY only after starting/authenticating
        # the assigned X server. Imports in the parent never bind to that server.
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-m", "zepuppeteer.schedule_worker", str(result_path),
            stdin=asyncio.subprocess.PIPE, stdout=log, stderr=log, start_new_session=True))
        process = None
        try:
            process = await asyncio.shield(spawn)
            process.stdin.write(request)
            await process.stdin.drain()
            print(f"[{job.profile.name}] Worker {process.pid}; desktop {display}; log: {log_path}", flush=True)
            code = await _wait_worker(process)
            if result_path.exists():
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if result.get("cancelled"):
                    raise asyncio.CancelledError
                return SimpleNamespace(**result) if "results" in result else result
            raise RuntimeError(f"Profile worker exited with status {code} without a result.")
        finally:
            if process is None:
                process = await spawn
            cleanup = asyncio.create_task(_stop_worker(process))
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
                    continue
            cleanup.result()
            if process.stdin is not None:
                process.stdin.close()
            if cancelled:
                raise asyncio.CancelledError


def _auto_session_tasks(workflow, tasks, stop_at):
    """Overdue recovery may finalize a session but must not restart activity."""
    steps = {step.id: step for step in workflow.steps}

    def bounded(task):
        async def run(ctx):
            if not steps[ctx.step_id].always_run and utcnow() >= stop_at:
                return TaskResult(success=False, error=f"Auto session activity cutoff {stop_at.isoformat()} has passed.")
            return await task(ctx)
        return run

    return {name: bounded(task) for name, task in tasks.items()}


async def run_payload(payload):
    """Execute one occurrence plan; never recover scheduler claims."""
    from .cli import _browser_session

    data = dict(payload["profile"])
    data["user_data_dir"] = Path(data["user_data_dir"])
    data["manifest_path"] = Path(data["manifest_path"]) if data.get("manifest_path") else None
    data["tags"] = tuple(data.get("tags", ()))
    profile = Profile(**data)
    if profile.manifest_path is not None:
        # A profile that was paused at scheduler startup may now be resumed.
        profile = load_profile(profile.manifest_path.parent, browser="camoufox")
    workflow = parse_workflow(payload["workflow"])
    tasks = resolve_tasks(workflow)
    if payload.get("scheduler") == "auto_scheduler" and payload["stop_at"]:
        tasks = _auto_session_tasks(workflow, tasks, datetime.fromisoformat(payload["stop_at"]))
    args = SimpleNamespace(executable=payload["executable"], no_install=payload["no_install"])
    with profile_runtime(profile, payload["run_id"]), StateStore(payload["state_db"]) as state:
        async with AsyncExitStack() as resources:
            sessions = {}
            desktop_started = False

            async def browser_for(backend, current):
                nonlocal desktop_started
                if execution_policy(current).require_vpn and not vpn_required(current, {task_platform(step.task) for step in workflow.steps}):
                    raise ProfileBlocked("Scheduled browser jobs require a configured VPN. Enable profile.use_vpn, "
                                         "or explicitly set settings.execution.require_vpn=false for offline/local work.", "vpn")
                if not desktop_started:
                    await resources.enter_async_context(profile_desktop(current))
                    desktop_started = True
                if backend not in sessions:
                    sessions[backend] = await _browser_session(backend, args, resources)
                playwright, executable = sessions[backend]
                return playwright, executable, current

            result = await run_workflow(None, [profile], None, workflow, tasks, state,
                payload["artifacts_dir"], trace=not payload["no_trace"], retry_tasks=False,
                attention_notifications=False, browser_for=browser_for, run_id=payload["run_id"], resume=True,
                retry_window_enabled=payload.get("retry_allowed", True),
                scheduled_at=datetime.fromisoformat(payload["scheduled_at"]), schedule_timezone=payload["timezone"],
                scheduled_stop_at=datetime.fromisoformat(payload["stop_at"]) if payload["stop_at"] else None)
        # The result is published only after browser, VPN and desktop teardown.
        return {"run_id": result.run_id, "status": result.status, "results": result.results,
                "error": result.error, "unfinished": result.unfinished}


async def _main(result_path):
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    owner = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, owner.cancel)
    watcher = None
    try:
        payload = json.loads(await reader.readline())

        async def watch_parent():
            # The scheduler retains stdin until completion. EOF means it exited
            # unexpectedly, so close this profile's resources as on SIGINT.
            await reader.read()
            owner.cancel()

        watcher = asyncio.create_task(watch_parent())
        try:
            result = await run_payload(payload)
        except asyncio.CancelledError:
            result = {"cancelled": True}
        except Exception as error:
            message = (str(error) or type(error).__name__) if isinstance(error, NeedsAttention) else f"{type(error).__name__}: {error}"
            result = TaskResult(success=False, error=message)
            result["needs_attention"] = isinstance(error, NeedsAttention) and not isinstance(error, ProfileInUse)
            result["profile_busy"] = isinstance(error, ProfileInUse)
            if isinstance(error, SignInRequired):
                result["sign_in_required"] = True
        atomic_write(result_path, json.dumps(result).encode())
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        transport.close()


if __name__ == "__main__":
    asyncio.run(_main(Path(sys.argv[1])))
