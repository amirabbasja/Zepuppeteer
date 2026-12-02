"""Perform one keep-alive action or keep an existing Colab runtime active for a window."""

import asyncio
import math
import random
import re
import time

from ...deadlines import resolve_stop_at_time, utcnow
from ...models import NeedsAttention, TaskContext, TaskResult, task_result
from .start_runtime import (
    check_runtime_connection,
    get_last_cell_output,
    keepAlive,
    load_colab_settings,
    open_verified_notebook,
    print_state,
)


async def _working_runtime(ctx: TaskContext, page) -> str:
    """Verify the existing connection before each keep-alive action."""
    runtime_status = await check_runtime_connection(page)
    if ctx.resuming and runtime_status == "disconnected":
        # Reattach this browser after reboot without issuing Run all again.
        await page.locator("colab-connect-button").get_by_role(
            "button", name=re.compile(r"^(?:Reconnect|Connect)(?:\s|$)", re.I),
        ).first.click(timeout=10_000)
        runtime_status = await check_runtime_connection(page, timeout=60)
    if runtime_status == "connecting":
        # A working runtime can leave the toolbar stuck at Connecting. Accept
        # fresh output changes as evidence, or wait for connected indicators.
        previous_output = await get_last_cell_output(page)
        for _ in range(60):
            await asyncio.sleep(1)
            runtime_status = await check_runtime_connection(page, timeout=0.1)
            if runtime_status != "connecting":
                break
            if await get_last_cell_output(page) != previous_output:
                runtime_status = "connected"
                break
    if runtime_status != "connected":
        raise NeedsAttention(
            f"Profile '{ctx.profile.name}': Colab runtime is {runtime_status}. "
            "runtime_keep_alive requires an already working runtime."
        )
    return runtime_status


def _minutes(value, name: str) -> float:
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not 0 < value * 60 < float("inf")):
        raise ValueError(f"{name} must be a finite positive number of minutes.")
    return value * 60


def _interval_range(value) -> tuple[float, float]:
    if (not isinstance(value, list) or len(value) != 2
            or any(type(bound) not in (int, float) for bound in value)):
        raise ValueError("every_minutes must be a two-number range [minimum, maximum].")
    try:
        lower, upper = (float(bound) * 60 for bound in value)
    except OverflowError as error:
        raise ValueError("every_minutes bounds must be finite numbers.") from error
    if not math.isfinite(lower) or not math.isfinite(upper):
        raise ValueError("every_minutes bounds must be finite numbers.")
    if lower > upper:
        raise ValueError("every_minutes minimum must not exceed its maximum.")
    if lower < 0:
        raise ValueError("every_minutes bounds must be nonnegative.")
    return lower, upper


@task_result
async def run(ctx: TaskContext) -> TaskResult:
    """Verify an active runtime and perform keepAlive actions for the requested window."""
    if "tolerance_minutes" in ctx.params:
        raise ValueError("tolerance_minutes is no longer supported; use every_minutes = [minimum, maximum].")
    task_number = ctx.params.get("task_number")
    if "task_number" in ctx.params and task_number != "random" and (
        type(task_number) is not int or task_number not in (1, 2, 3, 4, 5)
    ):
        raise ValueError("task_number must be an integer from 1 to 5 or 'random'; omit it for a random action.")
    duration = (_minutes(ctx.params["duration_minutes"], "duration_minutes")
                if "duration_minutes" in ctx.params else None)
    stop_at = ctx.stop_at
    if "stop_at_time" in ctx.params and stop_at is None:
        stop_at = resolve_stop_at_time(ctx.params["stop_at_time"], utcnow())
    if stop_at is not None and duration is not None:
        raise ValueError("Use stop_at_time or duration_minutes, not both.")
    timed = duration is not None or stop_at is not None
    if "every_minutes" in ctx.params and not timed:
        raise ValueError("every_minutes requires duration_minutes or stop_at_time.")
    interval = _interval_range(ctx.params.get("every_minutes", [15, 15])) if timed else None
    started = time.monotonic()
    deadline = started + duration if duration is not None else None

    def remaining():
        return ((stop_at - utcnow()).total_seconds() if stop_at is not None
                else deadline - time.monotonic())

    if stop_at is not None and remaining() <= 0:
        return TaskResult(outputs={"stop_at_time_reached": True, "actions_performed": 0})

    colab_data = load_colab_settings(ctx)
    if colab_data is None:
        return TaskResult(
            status="skipped",
            message=f"Colab platform data not found in profile '{ctx.profile.name}'.",
        )
    page = await open_verified_notebook(ctx, colab_data)
    verbose = ctx.params.get("verbose", True)
    if timed:
        timing = f"{interval[0] / 60:g}"
        if interval[0] != interval[1]:
            timing += f"–{interval[1] / 60:g}"
        print_state(ctx.profile.name,
                    (f"Keeping the Colab runtime active until {stop_at.isoformat()}; " if stop_at is not None
                     else f"Keeping the Colab runtime active for {duration / 60:g} minutes; ") +
                    f"one action every {timing} minutes...", verbose=verbose)
    actions = 0
    next_action = started
    while True:
        if timed:
            now = time.monotonic()
            left = remaining()
            if left <= 0:
                break
            delay = min(next_action - now, left)
            if delay > 0:
                await asyncio.sleep(delay)
            if remaining() <= 0:
                break
            wait_seconds = random.uniform(*interval) if interval[0] != interval[1] else interval[0]
            next_action = time.monotonic() + wait_seconds
        runtime_status = await _working_runtime(ctx, page)
        print_state(ctx.profile.name, "Performing one Colab keep-alive action...", verbose=verbose)
        if task_number is None or task_number == "random":
            performed = await keepAlive(page, random=True)
        else:
            performed = await keepAlive(page, task_number=task_number)
        actions += 1
        if not timed:
            break
    if not actions and stop_at is None:
        raise NeedsAttention("The keep-alive window elapsed before an action could run.")
    # Retain the workflow page for subsequent steps and runner evidence.
    outputs = {"runtime_status": runtime_status if actions else "unknown", "kept_alive": bool(actions)}
    if actions:
        outputs["task_number"] = performed
    if timed:
        outputs["actions_performed"] = actions
        if stop_at is not None:
            outputs.update(stop_at_time=stop_at.isoformat(), stop_at_time_reached=True)
        else:
            outputs["duration_minutes"] = duration / 60
        print_state(ctx.profile.name, f"Keep-alive window completed after {actions} actions.", verbose=verbose)
    return TaskResult(
        outputs=outputs,
        message=(f"Colab keep-alive window completed after {actions} actions." if timed
                 else f"Colab keep-alive action {performed} completed."),
    )
