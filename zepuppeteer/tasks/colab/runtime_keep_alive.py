"""Perform one keep-alive action or keep an existing Colab runtime active for a window."""

import asyncio
import math
import time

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


@task_result
async def run(ctx: TaskContext) -> TaskResult:
    """Verify an active runtime and perform keepAlive actions for the requested window."""
    task_number = ctx.params.get("task_number")
    if "task_number" in ctx.params and (
        type(task_number) is not int or task_number not in (1, 2, 3, 4, 5)
    ):
        raise ValueError("task_number must be an integer from 1 to 5; omit it for a random action.")
    duration = (_minutes(ctx.params["duration_minutes"], "duration_minutes")
                if "duration_minutes" in ctx.params else None)
    if "every_minutes" in ctx.params and duration is None:
        raise ValueError("every_minutes requires duration_minutes.")
    interval = _minutes(ctx.params.get("every_minutes", 15), "every_minutes") if duration is not None else None
    started = time.monotonic()
    deadline = started + duration if duration is not None else None

    colab_data = load_colab_settings(ctx)
    if colab_data is None:
        return TaskResult(
            status="skipped",
            message=f"Colab platform data not found in profile '{ctx.profile.name}'.",
        )
    page = await open_verified_notebook(ctx, colab_data)
    verbose = ctx.params.get("verbose", True)
    if duration is not None:
        print_state(ctx.profile.name,
                    f"Keeping the Colab runtime active for {duration / 60:g} minutes; "
                    f"one action every {interval / 60:g} minutes...", verbose=verbose)
    actions = 0
    next_action = started
    while True:
        if deadline is not None:
            now = time.monotonic()
            if now >= deadline:
                break
            delay = min(next_action, deadline) - now
            if delay > 0:
                await asyncio.sleep(delay)
            if time.monotonic() >= deadline:
                break
            next_action = time.monotonic() + interval
        runtime_status = await _working_runtime(ctx, page)
        print_state(ctx.profile.name, "Performing one Colab keep-alive action...", verbose=verbose)
        if task_number is None:
            performed = await keepAlive(page, random=True)
        else:
            performed = await keepAlive(page, task_number=task_number)
        actions += 1
        if deadline is None:
            break
    if not actions:
        raise NeedsAttention("The keep-alive window elapsed before an action could run.")
    # Keep failed pages available for the runner's screenshots and traces.
    await page.close()
    outputs = {"runtime_status": runtime_status, "kept_alive": True, "task_number": performed}
    if duration is not None:
        outputs.update(actions_performed=actions, duration_minutes=duration / 60)
        print_state(ctx.profile.name, f"Keep-alive window completed after {actions} actions.", verbose=verbose)
    return TaskResult(
        outputs=outputs,
        message=(f"Colab keep-alive window completed after {actions} actions." if duration is not None
                 else f"Colab keep-alive action {performed} completed."),
    )
