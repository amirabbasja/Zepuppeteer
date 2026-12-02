"""Verify the runtime and click the notebook's Run all control visually."""

from ...models import NeedsAttention, TaskResult, task_result
from .session import load_settings, perform


@task_result
async def run(ctx):
    settings = load_settings(ctx)
    if settings is None:
        return TaskResult(status="skipped", message="Colab platform data is not configured for this profile.")
    verified = await perform(ctx, settings, "verify")
    seconds = verified.get("remaining_seconds")
    if (verified.get("notebook_verified") is not True or verified.get("runtime_status") != "connected"
            or type(seconds) not in (int, float) or not 0 < seconds < float("inf")):
        raise NeedsAttention("Visual evidence did not verify a connected runtime with positive remaining duration.")
    if verified.get("training_output_updating") is True:
        return TaskResult(outputs={**verified, "run_all_clicked": False},
                          message="Live ::status output is updating; preserved the existing training session.")
    requested = await perform(ctx, settings, "run-all")
    if requested.get("run_all_clicked") is not True:
        raise NeedsAttention("Could not verify that the Run all control was clicked.")
    return TaskResult(outputs={"notebook_verified": True, "run_all_clicked": True,
                               "runtime_status": "connected", "remaining_seconds": seconds},
                      message="Clicked Run all to execute the notebook in its cell order.")
