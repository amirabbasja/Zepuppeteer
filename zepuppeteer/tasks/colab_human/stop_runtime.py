"""Visually interrupt training, run the labelled cleanup cell, and stop Colab."""

from ...models import NeedsAttention, TaskResult, task_result
from .session import load_settings, perform


@task_result
async def run(ctx):
    settings = load_settings(ctx)
    if settings is None:
        return TaskResult(status="skipped", message="Colab platform data is not configured for this profile.")
    interrupted = await perform(ctx, settings, "interrupt")
    if interrupted.get("runtime_status") == "disconnected" and interrupted.get("already_disconnected") is True:
        return TaskResult(outputs={"runtime_status": "disconnected", "runtime_stopped": False, "cleanup_completed": False},
                          status="skipped", message="Runtime was already disconnected; cleanup was not run.")
    if (interrupted.get("runtime_status") not in ("connected", "connecting")
            or interrupted.get("interrupted") is not True or interrupted.get("idle") is not True):
        raise NeedsAttention("Could not visually verify execution stopped; #cleanup was not requested.")
    cleanup = await perform(ctx, settings, "cleanup", wait_for_completion=True)
    if cleanup.get("marker") != "#cleanup" or cleanup.get("completed") is not True:
        raise NeedsAttention("Could not visually verify #cleanup completion; runtime deletion was not requested.")
    stopped = await perform(ctx, settings, "disconnect")
    if stopped.get("runtime_status") != "disconnected" or stopped.get("runtime_stopped") is not True:
        raise NeedsAttention("Could not visually verify runtime shutdown after #cleanup.")
    return TaskResult(outputs={**stopped, "cleanup_completed": True, "cleanup_cell": "#cleanup"},
                      message="Visually verified #cleanup completion and runtime shutdown.")
