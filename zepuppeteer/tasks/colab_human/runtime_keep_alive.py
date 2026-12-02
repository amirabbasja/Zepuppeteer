"""Perform visible, non-editing Colab activity until the workflow cutoff."""

import asyncio
import math
import random
import time

from ...deadlines import resolve_stop_at_time, utcnow
from ...models import NeedsAttention, TaskResult, task_result
from .session import load_settings, perform


@task_result
async def run(ctx):
    task_number = ctx.params.get("task_number", "random")
    if task_number != "random" and (type(task_number) is not int or task_number not in (1, 2)):
        raise ValueError("colab_human task_number must be 1 (Save), 2 (scroll and focus a cell), or 'random'.")
    stop_at = ctx.stop_at
    if stop_at is None and "stop_at_time" in ctx.params:
        stop_at = resolve_stop_at_time(ctx.params["stop_at_time"], utcnow())
    duration = ctx.params.get("duration_minutes")
    if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration * 60) or duration <= 0):
        raise ValueError("duration_minutes must be finite and positive.")
    if duration is not None and stop_at is not None:
        raise ValueError("Use duration_minutes or stop_at_time, not both.")
    interval = ctx.params.get("every_minutes", [15, 15])
    if (not isinstance(interval, list) or len(interval) != 2
            or any(type(value) not in (int, float) or not math.isfinite(value * 60) or value < 0 for value in interval)
            or interval[0] > interval[1]):
        raise ValueError("every_minutes must be a finite nonnegative [minimum, maximum] range.")
    timed = stop_at is not None or duration is not None
    if not timed and "every_minutes" in ctx.params:
        raise ValueError("every_minutes requires a duration or stop time.")
    deadline = time.monotonic() + duration * 60 if duration is not None else None

    def remaining():
        return (stop_at - utcnow()).total_seconds() if stop_at is not None else deadline - time.monotonic()

    if timed and remaining() <= 0:
        return TaskResult(outputs={"stop_at_time_reached": True, "actions_performed": 0})
    settings = load_settings(ctx)
    if settings is None:
        return TaskResult(status="skipped", message="Colab platform data is not configured for this profile.")
    count = 0
    result = {}
    while not timed or remaining() > 0:
        selected = random.choice((1, 2)) if task_number == "random" else task_number
        result = await perform(ctx, settings, f"keep-alive-{count + 1:04d}", task_number=selected)
        if result.get("runtime_status") != "connected" or result.get("action_completed") is not True or result.get("task_number") != selected:
            raise NeedsAttention("Could not visually verify the keep-alive action on a connected runtime.")
        count += 1
        if not timed:
            break
        delay = min(random.uniform(*interval) * 60, max(0, remaining()))
        # Yield even for [0, 0]; every action itself still needs visual decisions.
        await asyncio.sleep(delay)
    outputs = {**result, "kept_alive": bool(count), "actions_performed": count}
    if stop_at is not None:
        outputs.update(stop_at_time=stop_at.isoformat(), stop_at_time_reached=True)
    if duration is not None:
        outputs["duration_minutes"] = duration
    return TaskResult(outputs=outputs, message=f"Completed {count} screenshot-based keep-alive actions.")
