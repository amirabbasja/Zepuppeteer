"""Own browser lifecycle and execute sequential workflows with bounded attempts."""

import asyncio
from dataclasses import asdict
from contextlib import AsyncExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

from .brave import hide_webdriver, launch_options, prepare_profile_for_launch, profile_network
from .config import json_text
from .models import NeedsAttention, RunSummary, TaskContext, TaskResult, normalize_task_result
from .notifications import notify_attention


class _ReportedTaskError(RuntimeError):
    """A task returned a final failure instead of raising an exception."""


async def run_profiles(playwright, profiles, executable, task=None, headless=False):
    """Legacy single-file task API; failures still stop subsequent profiles."""
    for profile in profiles:
        print(f"Opening profile: {profile.name}", flush=True)
        prepare_profile_for_launch(profile)
        async with profile_network(profile, executable) as (browser_executable, route):
            context = await playwright.chromium.launch_persistent_context(
                **launch_options(browser_executable, profile, headless)
            )
            context._zepuppeteer_vpn_route = route
            closed = asyncio.Event()
            context.on("close", lambda *_: closed.set())
            try:
                await hide_webdriver(context)
                if task:
                    result = normalize_task_result(await task(context=context, profile=profile))
                    if not result.success:
                        raise RuntimeError(result["error"])
                    print(f"Completed profile: {profile.name}", flush=True)
                else:
                    print("Close this browser to continue to the next profile. Ctrl+C stops the runner.", flush=True)
                    if context.browser is not None and not context.browser.is_connected():
                        closed.set()
                    await closed.wait()
            finally:
                await context.close()


def _component(value: str) -> str:
    readable = re.sub(r"[^A-Za-z0-9_.-]", "-", value).strip(".-")[:64] or "item"
    return f"{readable}-{hashlib.sha256(value.encode()).hexdigest()[:8]}"


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


async def _evidence(browser, directory: Path, error: str) -> None:
    """Evidence collection is best effort and must preserve the original failure."""
    try:
        pages = []
        for index, page in enumerate(browser.pages[:5] if browser is not None else []):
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


async def _steps(browser, profile, workflow, tasks, state, run_id, directory, trace, retry_tasks,
                 attention_notifications) -> str | None:
    results = {}
    saved = {row["step_id"]: row for row in state.connection.execute(
        "SELECT * FROM step_runs WHERE run_id=? AND profile=?", (run_id, profile.name))}
    for step in workflow.steps:
        checkpoint = saved[step.id]
        if checkpoint["status"] in ("success", "skipped"):
            results[step.id] = TaskResult(status=checkpoint["status"], outputs=json.loads(checkpoint["outputs_json"]),
                                          message=checkpoint["message"])
            continue
        if checkpoint["status"] == "failed":
            return f"{step.id}: {checkpoint['error']}"
        if step.input_from and results[step.input_from].status != "success":
            result = TaskResult(status="skipped", message=f"Input step {step.input_from} was skipped.")
            state.finish_step(run_id, profile.name, step.id, result.status, message=result.message)
            results[step.id] = result
            continue
        for attempt in range(1, step.retries + 2):
            attempt_number = checkpoint["attempts"] + attempt
            attempt_dir = directory / _component(step.id) / f"attempt-{attempt_number}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            state.start_step(run_id, profile.name, step.id, attempt_dir)
            print(f"[{profile.name}] {step.id} (attempt {attempt_number})", flush=True)
            tracing = False
            try:
                if trace:
                    try:
                        await browser.tracing.start(screenshots=True, snapshots=True)
                        tracing = True
                    except Exception as error:
                        print(f"Could not start browser trace: {error}", file=sys.stderr, flush=True)
                # A task cannot mutate the next profile's params or an earlier result.
                inputs = results[step.input_from].outputs if step.input_from else {}
                ctx = TaskContext(browser, profile, json.loads(json_text(step.params)),
                                  json.loads(json_text(inputs)), attempt_dir, run_id, step.id)
                result = normalize_task_result(await asyncio.wait_for(tasks[step.task](ctx), timeout=step.timeout_seconds))
                json_text(result.outputs)
                if not result.success:
                    if result.get("needs_attention", True):
                        raise NeedsAttention(result.error)
                    raise _ReportedTaskError(result.error)
            except asyncio.CancelledError:
                state.finish_step(run_id, profile.name, step.id, "cancelled", error="Cancelled")
                await _stop_trace(browser, tracing, attempt_dir / "trace.zip")
                raise
            except Exception as error:
                message = (f"TimeoutError: step exceeded {step.timeout_seconds:g} seconds"
                           if isinstance(error, asyncio.TimeoutError)
                           else str(error) if isinstance(error, (NeedsAttention, _ReportedTaskError)) else _error_text(error))
                state.finish_step(run_id, profile.name, step.id, "failed", error=message)
                if attention_notifications and isinstance(error, NeedsAttention):
                    await notify_attention(profile, step.task.split(".", 1)[0], str(error))
                await _evidence(browser, attempt_dir, message)
                await _stop_trace(browser, tracing, attempt_dir / "trace.zip")
                if not retry_tasks or attempt > step.retries or isinstance(error, (NeedsAttention, _ReportedTaskError)):
                    return f"{step.id}: {message}"
                print(f"[{profile.name}] Retrying {step.id}: {message}", file=sys.stderr, flush=True)
                try:
                    await asyncio.sleep(step.retry_delay_seconds)
                except asyncio.CancelledError:
                    state.finish_step(run_id, profile.name, step.id, "cancelled", error="Cancelled before retry")
                    raise
            else:
                await _stop_trace(browser, tracing)
                state.finish_step(run_id, profile.name, step.id, result.status,
                                  outputs=result.outputs, message=result.message)
                results[step.id] = result
                break
    return None


async def _profile(playwright, profile, executable, workflow, tasks, state, run_id,
                   directory, headless, trace, retry_tasks, attention_notifications, checkpoint_on_cancel=False) -> str:
    browser, status, error = None, "success", None
    network = AsyncExitStack()
    state.start_profile(run_id, profile.name)
    print(f"Opening profile: {profile.name}", flush=True)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        prepare_profile_for_launch(profile)
        platforms = {step.task.split(".", 1)[0] for step in workflow.steps}
        browser_executable, route = await network.enter_async_context(
            profile_network(profile, executable, platforms=platforms))
        browser = await playwright.chromium.launch_persistent_context(
            **launch_options(browser_executable, profile, headless))
        browser._zepuppeteer_vpn_route = route
        await hide_webdriver(browser)
        error = await _steps(browser, profile, workflow, tasks, state, run_id, directory, trace, retry_tasks,
                             attention_notifications)
        if error:
            status = "failed"
    except asyncio.CancelledError:
        status, error = "cancelled", "Cancelled"
        state.cancel_running(run_id, profile.name)
        raise
    except Exception as failure:
        status, error = "failed", str(failure) if isinstance(failure, NeedsAttention) else _error_text(failure)
        state.fail_running(run_id, profile.name, error)
        if attention_notifications and isinstance(failure, NeedsAttention):
            platform = workflow.steps[0].task.split(".", 1)[0] if workflow.steps else "browser"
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
        if status != "cancelled" or not checkpoint_on_cancel:
            state.skip_pending(run_id, profile.name, error or "Workflow finished")
        state.finish_profile(run_id, profile.name, status, error)
        if cancelled_during_close:
            raise asyncio.CancelledError
    if error:
        print(f"[{profile.name}] {error}", file=sys.stderr, flush=True)
    return status


async def run_workflow(playwright, profiles, executable, workflow, tasks, state,
                       artifact_root: str | Path = "artifacts", *, headless=False, trace=True,
                       retry_tasks=True, attention_notifications=True, run_id=None, resume=False) -> RunSummary:
    """One browser per profile, ordered steps, and a committed result after each step."""
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:12]
    checkpoint = state.workflow_checkpoint(run_id, workflow, profiles) if resume else None
    directory = (Path(checkpoint["artifact_dir"]) if checkpoint is not None
                 else Path(artifact_root).expanduser().resolve() / run_id)
    directory.mkdir(parents=True, exist_ok=resume)
    if checkpoint is None:
        state.begin_run(run_id, workflow, profiles, directory)
    elif checkpoint["status"] in ("success", "failed"):
        # The process may have stopped after workflow completion but before the
        # scheduler recorded its result. Reuse that result without browser work.
        statuses = [row[0] for row in state.connection.execute(
            "SELECT status FROM profile_runs WHERE run_id=?", (run_id,))]
        return RunSummary(run_id, checkpoint["status"], statuses.count("success"), statuses.count("failed"),
                          statuses.count("skipped"), directory, state.task_results(run_id), state.failure_text(run_id))
    else:
        with state.connection:
            state.connection.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id=?", (run_id,))
    counts = {"success": 0, "failed": 0}
    try:
        for profile in profiles:
            saved_profile = state.connection.execute(
                "SELECT status FROM profile_runs WHERE run_id=? AND profile=?", (run_id, profile.name)).fetchone()
            if saved_profile["status"] in ("success", "failed"):
                counts[saved_profile["status"]] += 1
                if saved_profile["status"] == "failed" and workflow.on_profile_failure == "stop":
                    break
                continue
            status = await _profile(playwright, profile, executable, workflow, tasks, state, run_id,
                                    directory / _component(profile.name), headless, trace, retry_tasks,
                                    attention_notifications, resume)
            counts[status] += 1
            if status == "failed" and workflow.on_profile_failure == "stop":
                break
    except asyncio.CancelledError:
        state.finish_run(run_id, "cancelled", preserve_pending=resume)
        raise
    except BaseException:
        state.finish_run(run_id, "failed")
        raise
    status = "failed" if counts["failed"] else "success"
    state.finish_run(run_id, status)
    summary = RunSummary(run_id, status, counts["success"], counts["failed"],
                         len(profiles) - sum(counts.values()), directory, state.task_results(run_id),
                         state.failure_text(run_id))
    print(json.dumps({**asdict(summary), "artifact_dir": str(directory)}, indent=2), flush=True)
    return summary
