"""Own browser lifecycle and execute sequential workflows with bounded attempts."""

import asyncio
from dataclasses import asdict
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

from .brave import profile_network
from .camoufox_browser import launch_context, prepare_profile
from .config import json_text
from .deadlines import resolve_stop_at_time, utcnow
from .models import NeedsAttention, RunSummary, SignInRequired, TaskContext, TaskResult, normalize_task_result
from .telegram.notifications import deliver_sign_in_notices, notify_attention
from .state import StateStore
from .workflows import task_platform, workflow_backend
from .execution_policy import ProfileInUse, execution_policy, restriction


class _ReportedTaskError(RuntimeError):
    """A task returned a final failure instead of raising an exception."""


class _WorkflowExpired(RuntimeError):
    pass


class _ProfilePaused(RuntimeError):
    """A different task already reported that this profile needs sign-in."""


def _expired_message(stop_at):
    return f"Workflow unfinished: stop_time {stop_at.isoformat()} passed before this workflow could finalize properly."


@asynccontextmanager
async def _legacy_browser(playwright, profile, executable):
    print(f"Opening profile: {profile.name}", flush=True)
    prepare_profile(profile)
    async with profile_network(profile, executable, browser_args=[]) as (browser_executable, route):
        context = await launch_context(playwright, executable, profile,
                                       routed_executable=browser_executable, route=route)
        context._zepuppeteer_vpn_route = route
        try:
            if route is not None:
                from .browser_safety import verify_browser_route
                await verify_browser_route(profile, browser=context, route=route)
            yield context
        finally:
            await context.close()


async def run_profiles(playwright, profiles, executable, task=None, *, state_db=None, task_name=None,
                       browser_for=None):
    """Run a file task, or open profiles interactively for manual sign-in."""
    if task is None:
        for profile in profiles:
            async with _legacy_browser(playwright, profile, executable) as context:
                closed = asyncio.Event()
                context.on("close", lambda *_: closed.set())
                print("Close this browser to continue to the next profile. Ctrl+C stops the runner.", flush=True)
                if context.browser is not None and not context.browser.is_connected():
                    closed.set()
                await closed.wait()
        return
    name = task_name or getattr(task, "__name__", "task")
    failures = []
    attention_failures = []
    with StateStore(state_db) as state:
        await deliver_sign_in_notices(state)
        for profile in profiles:
            run_id = uuid4().hex
            if state.skip_legacy_task_if_paused(run_id, profile.name, name):
                await deliver_sign_in_notices(state)
                continue
            if browser_for is not None:
                playwright, executable, profile = await browser_for("driver", profile)
            async with _legacy_browser(playwright, profile, executable) as context:
                try:
                    result = normalize_task_result(await task(context=context, profile=profile))
                    if result.get("sign_in_required"):
                        raise SignInRequired(result.error)
                    if not result.success:
                        if blocked := restriction(result.error):
                            raise blocked
                        if result.get("needs_attention"):
                            raise NeedsAttention(result.error)
                        raise RuntimeError(result.error)
                    print(f"Completed profile: {profile.name}", flush=True)
                except SignInRequired as error:
                    state.require_sign_in(run_id, profile.name, "legacy", name, name, str(error))
                    await deliver_sign_in_notices(state)
                    failures.append(str(error))
                except NeedsAttention as error:
                    state.require_attention(run_id, profile.name, "legacy", name, name, str(error),
                                            getattr(error, "kind", "attention"))
                    await deliver_sign_in_notices(state)
                    attention_failures.append(str(error))
    if failures:
        raise SignInRequired("; ".join(failures))
    if attention_failures:
        raise NeedsAttention("; ".join(attention_failures))


def _component(value: str) -> str:
    readable = re.sub(r"[^A-Za-z0-9_.-]", "-", value).strip(".-")[:64] or "item"
    return f"{readable}-{hashlib.sha256(value.encode()).hexdigest()[:8]}"


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


async def _evidence(browser, directory: Path, error: str) -> None:
    """Evidence collection is best effort and must preserve the original failure."""
    try:
        pages = []
        if browser is not None and hasattr(browser, "capture"):
            details = {"source": "desktop"}
            try:
                await browser.capture(directory / "desktop.png")
                details["screenshot"] = "desktop.png"
            except Exception as failure:
                details["screenshot_error"] = _error_text(failure)
            pages.append(details)
        for index, page in enumerate(getattr(browser, "pages", [])[:5] if browser is not None else []):
            details = {"url": page.url}
            try:
                filename = f"page-{index + 1}.png"
                await page.screenshot(path=str(directory / filename), timeout=5000)
                details["screenshot"] = filename
            except Exception as failure:
                details["screenshot_error"] = _error_text(failure)
            pages.append(details)
        (directory / "failure.json").write_text(
            json.dumps({"error": error, "pages": pages}, indent=2), encoding="utf-8")
    except Exception as failure:
        print(f"Could not save failure evidence: {failure}", file=sys.stderr, flush=True)


async def _stop_trace(browser, started: bool, path: Path | None = None) -> None:
    if started:
        try:
            if path is None:
                await browser.tracing.stop()
            else:
                await browser.tracing.stop(path=str(path))
        except Exception as error:
            print(f"Could not finish browser trace: {error}", file=sys.stderr, flush=True)


async def _run_task(task, ctx: TaskContext, timeout: float, wait_until_stop=False, overdue_recovery=False):
    if ctx.stop_at is not None:
        remaining = (ctx.stop_at - utcnow()).total_seconds()
        if remaining <= 0:
            if overdue_recovery and wait_until_stop:
                return TaskResult(outputs={"stop_at_time_reached": True, "actions_performed": 0})
            raise _WorkflowExpired(_expired_message(ctx.stop_at))
        timeout = min(timeout, remaining)
    try:
        from .browser_safety import run_guarded_task
        return await asyncio.wait_for(run_guarded_task(task, ctx), timeout=timeout)
    except asyncio.TimeoutError:
        if ctx.stop_at is not None and utcnow() >= ctx.stop_at:
            if wait_until_stop:
                return TaskResult(outputs={"stop_at_time_reached": True})
            raise _WorkflowExpired(_expired_message(ctx.stop_at))
        raise


async def _steps(browser, profile, workflow, tasks, state, run_id, directory, trace, retry_tasks,
                 attention_notifications, scheduled_at, schedule_timezone, scheduled_stop_at, workflow_resuming,
                 retry_within_window, overdue_recovery) -> str | None:
    results = {}
    errors = []
    saved = {row["step_id"]: row for row in state.connection.execute(
        "SELECT * FROM step_runs WHERE run_id=? AND profile=?", (run_id, profile.name))}
    for step in workflow.steps:
        checkpoint = saved[step.id]
        if checkpoint["status"] in ("success", "skipped"):
            results[step.id] = TaskResult(status=checkpoint["status"], outputs=json.loads(checkpoint["outputs_json"]),
                                          message=checkpoint["message"])
            if checkpoint["message"].startswith("Workflow unfinished:"):
                errors.append(checkpoint["message"])
            continue
        if checkpoint["status"] == "failed":
            errors.append(f"{step.id}: {checkpoint['error']}")
            continue
        if reason := state.sign_in_reason(profile.name):
            raise _ProfilePaused(reason)
        if errors and retry_within_window and scheduled_stop_at is not None and utcnow() < scheduled_stop_at:
            # Keep later work and shutdown pending while this occurrence can retry.
            continue
        stop_at = scheduled_stop_at
        if stop_at is None and "stop_at_time" in step.params:
            stop_at = resolve_stop_at_time(step.params["stop_at_time"], scheduled_at, schedule_timezone)
        if not overdue_recovery and not step.always_run and stop_at is not None and utcnow() >= stop_at:
            message = _expired_message(stop_at)
            errors.append(message)
            result = TaskResult(status="skipped", message=message)
            state.finish_step(run_id, profile.name, step.id, result.status, message=message)
            results[step.id] = result
            continue
        if errors and not step.always_run:
            result = TaskResult(status="skipped", message=errors[0])
            state.finish_step(run_id, profile.name, step.id, result.status, message=result.message)
            results[step.id] = result
            continue
        source = results.get(step.input_from, TaskResult(status="skipped"))
        if step.input_from and source.status != "success" and not step.always_run:
            result = TaskResult(status="skipped", message=f"Input step {step.input_from} was skipped.")
            state.finish_step(run_id, profile.name, step.id, result.status, message=result.message)
            results[step.id] = result
            continue
        policy = execution_policy(profile)
        remaining = policy.max_attempts - checkpoint["attempts"]
        if remaining <= 0:
            message = f"Attempt limit reached for {step.id} ({policy.max_attempts})."
            state.finish_step(run_id, profile.name, step.id, "failed", error=message)
            errors.append(message)
            continue
        for attempt in range(1, min(step.retries + 1, remaining) + 1):
            attempt_number = checkpoint["attempts"] + attempt
            attempt_dir = directory / _component(step.id) / f"attempt-{attempt_number}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            if reason := state.start_step(run_id, profile.name, step.id, attempt_dir):
                raise _ProfilePaused(reason)
            print(f"[{profile.name}] {step.id} (attempt {attempt_number})", flush=True)
            tracing = False
            try:
                if trace and workflow_backend(workflow) != "desktop":
                    try:
                        await browser.tracing.start(screenshots=True, snapshots=True)
                        tracing = True
                    except Exception as error:
                        print(f"Could not start browser trace: {error}", file=sys.stderr, flush=True)
                # A task cannot mutate the next profile's params or an earlier result.
                inputs = source.outputs if step.input_from else {}
                ctx = TaskContext(browser, profile, json.loads(json_text(step.params)),
                                  json.loads(json_text(inputs)), attempt_dir, run_id, step.id,
                                  stop_at=(None if step.always_run or (overdue_recovery and not step.wait_until_stop)
                                           else stop_at),
                                  resuming=workflow_resuming or checkpoint["attempts"] > 0)
                result = normalize_task_result(await _run_task(tasks[step.task], ctx, step.timeout_seconds,
                                                              step.wait_until_stop, overdue_recovery))
                json_text(result.outputs)
                if not result.success:
                    if result.get("sign_in_required"):
                        raise SignInRequired(result.error)
                    blocked = restriction(result.error)
                    if blocked is not None:
                        raise blocked
                    if result.get("needs_attention", False):
                        raise NeedsAttention(result.error)
                    raise _ReportedTaskError(result.error)
            except asyncio.CancelledError:
                state.finish_step(run_id, profile.name, step.id, "cancelled", error="Cancelled")
                await _stop_trace(browser, tracing, attempt_dir / "trace.zip")
                raise
            except Exception as error:
                message = (f"TimeoutError: step exceeded {step.timeout_seconds:g} seconds"
                           if isinstance(error, asyncio.TimeoutError)
                           else str(error) if isinstance(error, (NeedsAttention, _ReportedTaskError, _WorkflowExpired))
                           else _error_text(error))
                if isinstance(error, SignInRequired):
                    state.require_sign_in(run_id, profile.name, workflow.name, step.id, step.task, message)
                    await deliver_sign_in_notices(state)
                else:
                    blocked = restriction(message)
                    if isinstance(error, NeedsAttention) and not isinstance(error, ProfileInUse) or blocked is not None:
                        state.require_attention(run_id, profile.name, workflow.name, step.id, step.task,
                                                message, blocked.kind if blocked else getattr(error, "kind", "attention"))
                    state.finish_step(run_id, profile.name, step.id, "failed", error=message)
                    if attention_notifications and isinstance(error, NeedsAttention):
                        await notify_attention(profile, task_platform(step.task), str(error))
                await _evidence(browser, attempt_dir, message)
                await _stop_trace(browser, tracing, attempt_dir / "trace.zip")
                if isinstance(error, SignInRequired):
                    return f"{step.id}: {message}"
                if (not retry_tasks or attempt >= min(step.retries + 1, remaining)
                        or isinstance(error, (NeedsAttention, _ReportedTaskError, _WorkflowExpired))):
                    errors.append(f"{step.id}: {message}")
                    break
                print(f"[{profile.name}] Retrying {step.id}: {message}", file=sys.stderr, flush=True)
                try:
                    await asyncio.sleep(min(policy.max_retry_delay_seconds,
                                            max(step.retry_delay_seconds, policy.retry_delay(attempt))))
                except asyncio.CancelledError:
                    state.finish_step(run_id, profile.name, step.id, "cancelled", error="Cancelled before retry")
                    raise
            else:
                await _stop_trace(browser, tracing)
                state.finish_step(run_id, profile.name, step.id, result.status,
                                  outputs=result.outputs, message=result.message)
                results[step.id] = result
                break
    return "; ".join(dict.fromkeys(errors)) or None


async def _profile(playwright, profile, executable, workflow, tasks, state, run_id,
                   directory, trace, retry_tasks, attention_notifications, checkpoint_on_cancel=False,
                   scheduled_at=None, schedule_timezone="UTC", scheduled_stop_at=None, workflow_resuming=False,
                   overdue_recovery=False, browser_for=None, retry_window_enabled=True) -> str:
    browser, status, error = None, "success", None
    network = AsyncExitStack()
    state.start_profile(run_id, profile.name)
    try:
        reason = state.sign_in_failure(run_id, profile.name) or state.sign_in_reason(profile.name)
        if reason:
            raise _ProfilePaused(reason)
        print(f"Opening profile: {profile.name}", flush=True)
        directory.mkdir(parents=True, exist_ok=True)
        backend = workflow_backend(workflow)
        if browser_for is not None:
            playwright, executable, profile = await browser_for(backend, profile)
        desktop = backend == "desktop"
        prepare_profile(profile)
        platforms = {task_platform(step.task) for step in workflow.steps}
        browser_executable, route = await network.enter_async_context(
            profile_network(profile, executable, platforms=platforms, browser_args=[]))
        if reason := state.sign_in_reason(profile.name):
            raise _ProfilePaused(reason)
        if desktop:
            from .desktop import DesktopBrowser
            browser = await DesktopBrowser.open(executable, profile,
                                                routed_executable=browser_executable, route=route)
        else:
            browser = await launch_context(playwright, executable, profile,
                                           routed_executable=browser_executable, route=route)
        browser._zepuppeteer_vpn_route = route
        if route is not None:
            from .browser_safety import verify_browser_route
            await verify_browser_route(profile, browser=browser, route=route)
        error = await _steps(browser, profile, workflow, tasks, state, run_id, directory, trace, retry_tasks,
                             attention_notifications, scheduled_at, schedule_timezone, scheduled_stop_at, workflow_resuming,
                             checkpoint_on_cancel and retry_window_enabled, overdue_recovery)
        if error:
            status = "failed"
    except _ProfilePaused as pause:
        error = str(pause)
        failed = state.connection.execute("SELECT 1 FROM step_runs WHERE run_id=? AND profile=? AND status='failed'",
                                          (run_id, profile.name)).fetchone()
        status = "failed" if failed or state.sign_in_failure(run_id, profile.name) else "skipped"
        state.skip_sign_in_steps(run_id, profile.name, workflow.name, error)
        await deliver_sign_in_notices(state)
    except asyncio.CancelledError:
        status, error = "cancelled", "Cancelled"
        state.cancel_running(run_id, profile.name)
        raise
    except Exception as failure:
        status, error = "failed", str(failure) if isinstance(failure, NeedsAttention) else _error_text(failure)
        state.fail_running(run_id, profile.name, error)
        if isinstance(failure, NeedsAttention) and not isinstance(failure, ProfileInUse):
            step = workflow.steps[0]
            state.require_attention(run_id, profile.name, workflow.name, step.id, step.task,
                                    error, getattr(failure, "kind", "attention"))
        if attention_notifications and isinstance(failure, NeedsAttention):
            platform = task_platform(workflow.steps[0].task) if workflow.steps else "browser"
            await notify_attention(profile, platform, str(failure))
        await _evidence(browser, directory, error)
    finally:
        cancelled_during_close = False
        resources = [("Browser", browser.close)] if browser is not None else []
        # The browser must exit before its tunnel and namespace are removed.
        resources.append(("VPN", network.aclose))
        for label, close in resources:
            cleanup = asyncio.create_task(close())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    status, error = "cancelled", f"Cancelled during {label.lower()} cleanup"
                    state.cancel_running(run_id, profile.name)
                    cancelled_during_close = True
                except Exception:
                    break
            try:
                cleanup.result()
            except BaseException as failure:
                if status != "cancelled":
                    status, error = "failed", f"{error + '; ' if error else ''}{label} cleanup: {_error_text(failure)}"
        retryable = checkpoint_on_cancel and retry_window_enabled and status == "failed" and scheduled_stop_at is not None
        if (status != "cancelled" or not checkpoint_on_cancel) and not retryable:
            state.skip_pending(run_id, profile.name, error or "Workflow finished")
        state.finish_profile(run_id, profile.name, status, error)
        if cancelled_during_close:
            raise asyncio.CancelledError
    if error:
        print(f"[{profile.name}] {error}", file=sys.stderr, flush=True)
    return status


async def run_workflow(playwright, profiles, executable, workflow, tasks, state,
                       artifact_root: str | Path = "artifacts", *, trace=True,
                       retry_tasks=True, attention_notifications=True, run_id=None, resume=False,
                       scheduled_at=None, schedule_timezone="UTC", scheduled_stop_at=None, browser_for=None,
                       retry_window_enabled=True) -> RunSummary:
    """One browser per profile, ordered steps, and a committed result after each step."""
    await deliver_sign_in_notices(state)
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:12]
    checkpoint = state.workflow_checkpoint(run_id, workflow, profiles) if resume else None
    if (checkpoint is not None and checkpoint["status"] not in ("success", "skipped") and scheduled_stop_at is not None
            and not any(state.sign_in_failure(run_id, profile.name) for profile in profiles)):
        saved_steps = state.connection.execute(
            "SELECT step_id, status, message FROM step_runs WHERE run_id=?", (run_id,)).fetchall()
        finalizer_ids = {step.id for step in workflow.steps if step.always_run}
        finalizers = [row for row in saved_steps if row["step_id"] in finalizer_ids]
        finalized = bool(finalizers) and all(
            row["status"] in ("success", "skipped") and not row["message"].startswith("Workflow unfinished:")
            for row in finalizers)
        failed_profile = state.connection.execute(
            "SELECT 1 FROM profile_runs WHERE run_id=? AND status='failed' LIMIT 1", (run_id,)).fetchone()
        failed_attempt = any(row["status"] == "failed" or row["message"].startswith("Workflow unfinished:")
                             for row in saved_steps)
        if not finalized and (failed_profile or failed_attempt):
            state.resume_unfinished_run(run_id)
            checkpoint = state.workflow_checkpoint(run_id, workflow, profiles)
    directory = (Path(checkpoint["artifact_dir"]) if checkpoint is not None
                 else Path(artifact_root).expanduser().resolve() / run_id)
    directory.mkdir(parents=True, exist_ok=resume)
    if checkpoint is None:
        state.begin_run(run_id, workflow, profiles, directory)
    elif checkpoint["status"] in ("success", "failed", "skipped"):
        # The process may have stopped after workflow completion but before the
        # scheduler recorded its result. Reuse that result without browser work.
        statuses = [row[0] for row in state.connection.execute(
            "SELECT status FROM profile_runs WHERE run_id=?", (run_id,))]
        return RunSummary(run_id, checkpoint["status"], statuses.count("success"), statuses.count("failed"),
                          statuses.count("skipped"), directory, state.task_results(run_id), state.failure_text(run_id),
                          "Workflow unfinished:" in state.failure_text(run_id))
    else:
        with state.connection:
            state.connection.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id=?", (run_id,))
    overdue_recovery = resume and scheduled_stop_at is not None and utcnow() >= scheduled_stop_at
    if not resume and scheduled_stop_at is not None and utcnow() >= scheduled_stop_at:
        paused = 0
        for profile in profiles:
            if reason := state.sign_in_reason(profile.name):
                state.skip_sign_in_steps(run_id, profile.name, workflow.name, reason)
                state.finish_profile(run_id, profile.name, "skipped", reason)
                paused += 1
        expired = len(profiles) - paused
        error = _expired_message(scheduled_stop_at) if expired else ""
        if expired:
            state.expire_run(run_id, error)
        else:
            state.finish_run(run_id, "skipped")
        await deliver_sign_in_notices(state)
        return RunSummary(run_id, "failed" if expired else "skipped", 0, expired, paused, directory,
                          state.task_results(run_id), error, unfinished=bool(expired))
    counts = {"success": 0, "failed": 0, "skipped": 0}
    if scheduled_at is None:
        saved_start = state.connection.execute("SELECT started_at FROM runs WHERE id=?", (run_id,)).fetchone()[0]
        scheduled_at = datetime.fromisoformat(saved_start)
    try:
        for profile in profiles:
            saved_profile = state.connection.execute(
                "SELECT status FROM profile_runs WHERE run_id=? AND profile=?", (run_id, profile.name)).fetchone()
            if saved_profile["status"] in counts:
                counts[saved_profile["status"]] += 1
                if (saved_profile["status"] == "failed" and workflow.on_profile_failure == "stop"
                        and not state.sign_in_failure(run_id, profile.name)):
                    break
                continue
            status = await _profile(playwright, profile, executable, workflow, tasks, state, run_id,
                                    directory / _component(profile.name), trace, retry_tasks,
                                    attention_notifications, resume, scheduled_at, schedule_timezone, scheduled_stop_at,
                                    checkpoint is not None, overdue_recovery, browser_for, retry_window_enabled)
            counts[status] += 1
            if status == "failed" and workflow.on_profile_failure == "stop" and not state.sign_in_failure(run_id, profile.name):
                break
    except asyncio.CancelledError:
        state.finish_run(run_id, "cancelled", preserve_pending=resume)
        raise
    except BaseException:
        state.finish_run(run_id, "failed")
        raise
    status = "failed" if counts["failed"] else "success"
    if profiles and counts["skipped"] == len(profiles):
        status = "skipped"
    retryable = resume and retry_window_enabled and status == "failed" and scheduled_stop_at is not None
    state.finish_run(run_id, status, preserve_pending=retryable)
    summary = RunSummary(run_id, status, counts["success"], counts["failed"],
                         len(profiles) - counts["success"] - counts["failed"], directory, state.task_results(run_id),
                         state.failure_text(run_id), "Workflow unfinished:" in state.failure_text(run_id))
    print(json.dumps({**asdict(summary), "artifact_dir": str(directory)}, indent=2), flush=True)
    return summary
