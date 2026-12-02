"""Stop the configured Colab runtime through its notebook interface."""

import re

from ...models import NeedsAttention, TaskContext, TaskResult, task_result
from ...websites.colab import ColabSite
from .start_runtime import check_runtime_connection, load_colab_settings, open_verified_notebook, print_state


@task_result
async def run(ctx: TaskContext) -> TaskResult:
    """Interrupt notebook code, run #cleanup to completion, then delete the runtime."""
    colab_data = load_colab_settings(ctx)
    if colab_data is None:
        return TaskResult(
            status="skipped",
            message=f"Colab platform data not found in profile '{ctx.profile.name}'.",
        )
    page = await open_verified_notebook(ctx, colab_data)
    runtime_status = await check_runtime_connection(page)
    if ctx.resuming and runtime_status == "disconnected":
        await page.locator("colab-connect-button").get_by_role(
            "button", name=re.compile(r"^(?:Reconnect|Connect)(?:\s|$)", re.I),
        ).first.click(timeout=10_000)
        runtime_status = await check_runtime_connection(page, timeout=60)
    if runtime_status == "disconnected":
        return TaskResult(
            outputs={"runtime_status": runtime_status, "runtime_stopped": False, "cleanup_completed": False},
            status="skipped", message="Colab runtime is already disconnected; cleanup was not run.",
        )
    # Colab can leave its toolbar stuck at Connecting while code still runs.
    # For shutdown, let interruption and cleanup verify execution directly.
    if runtime_status not in ("connected", "connecting"):
        raise NeedsAttention(
            f"Profile '{ctx.profile.name}': Colab runtime is {runtime_status}; "
            "a connected runtime is required to interrupt code and run #cleanup."
        )
    site = ColabSite(page)
    print_state(ctx.profile.name, "Interrupting notebook execution before cleanup...",
                verbose=ctx.params.get("verbose", True))
    await site.interrupt_execution(timeout_seconds=ctx.params.get("interrupt_timeout_seconds", 60))
    if await check_runtime_connection(page, timeout=1) not in ("connected", "connecting"):
        raise NeedsAttention("Colab runtime disconnected before the #cleanup cell could be run.")
    cleanup_cell_id = await site.run_cleanup_cell(
        timeout_seconds=ctx.params.get("cleanup_timeout_seconds", 300), allow_connecting=True,
    )
    print_state(ctx.profile.name, "Cleanup finished; stopping the Colab runtime...",
                verbose=ctx.params.get("verbose", True))
    requested = await site.stop_runtime(
        timeout_seconds=ctx.params.get("stop_timeout_seconds", 60),
    )
    runtime_status = await check_runtime_connection(page, timeout=1)
    if runtime_status != "disconnected":
        raise NeedsAttention(
            f"Profile '{ctx.profile.name}': Colab runtime is {runtime_status}; "
            "runtime shutdown could not be verified."
        )
    # The runner owns page/browser cleanup after the workflow finishes.
    return TaskResult(
        outputs={"runtime_status": runtime_status, "runtime_stopped": requested,
                 "cleanup_completed": True, "cleanup_cell_id": cleanup_cell_id},
        status="success" if requested else "skipped",
        message=("Colab runtime disconnected and deleted." if requested else
                 "Colab runtime is already disconnected and its stop command is disabled."),
    )
