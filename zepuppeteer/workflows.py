"""Validate workflow plans and resolve their task implementations before launch."""

import importlib
import inspect
import math
from copy import deepcopy
from pathlib import Path
import re

from .config import json_text, read_toml
from .deadlines import parse_stop_at_time
from .models import Step, Workflow


_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)


def _duration(value, name: str, *, allow_zero: bool = False) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (not allow_zero and value == 0):
        raise ValueError(f"{name} must be a finite {'nonnegative' if allow_zero else 'positive'} number.")
    return float(value)


def workflow_path(value: str, config_dir: str | Path) -> Path:
    path = Path(value).expanduser()
    if path.suffix == ".toml":
        return path
    if not _ID.fullmatch(value):
        raise ValueError("Use a workflow name or an explicit .toml path.")
    return Path(config_dir) / "workflows" / f"{value}.toml"


def _workflow_parameters(defaults, overrides) -> dict:
    if not isinstance(defaults, dict) or not isinstance(overrides, dict):
        raise ValueError("Workflow parameters and params must be objects.")
    if any(not isinstance(name, str) or not _ID.fullmatch(name) for name in defaults):
        raise ValueError("Invalid workflow parameter name.")
    json_text(defaults)
    json_text(overrides)
    if unknown := set(overrides) - set(defaults):
        raise ValueError(f"Unknown workflow parameters: {', '.join(sorted(unknown))}")
    defaults = dict(defaults)
    choice_parameters = set()
    for name, definition in defaults.items():
        if not isinstance(definition, dict) or "choices" not in definition:
            continue
        if set(definition) != {"default", "choices"}:
            raise ValueError(f"Workflow parameter {name!r} choices require default and choices only.")
        choices = definition["choices"]
        if not isinstance(choices, list) or not choices:
            raise ValueError(f"Workflow parameter {name!r} choices must be a nonempty array.")
        for value in (definition["default"], overrides.get(name, definition["default"])):
            if not any(type(value) is type(choice) and value == choice for choice in choices):
                raise ValueError(f"Workflow parameter {name!r} must be one of {choices!r}.")
        defaults[name] = definition["default"]
        choice_parameters.add(name)
    for name, value in overrides.items():
        if name in choice_parameters:
            continue
        default = defaults[name]
        valid = (type(value) in (int, float) if type(default) in (int, float)
                 else default is None or type(value) is type(default))
        if not valid:
            raise ValueError(f"Workflow parameter {name!r} must match its default's type.")
    return {**defaults, **overrides}


def _resolve_parameters(value, parameters: dict):
    if isinstance(value, dict):
        if "parameter" in value:
            if unknown := set(value) - {"parameter", "multiply", "add"}:
                raise ValueError(f"Unknown parameter reference options: {', '.join(sorted(unknown))}")
            name = value["parameter"]
            if not isinstance(name, str) or name not in parameters:
                raise ValueError(f"Unknown workflow parameter reference: {name!r}")
            result = deepcopy(parameters[name])
            if "multiply" in value or "add" in value:
                multiplier, offset = value.get("multiply", 1), value.get("add", 0)
                if any(type(number) not in (int, float) for number in (result, multiplier, offset)):
                    raise ValueError(f"Parameter {name!r} needs numeric values for multiply/add.")
                try:
                    result = result * multiplier + offset
                except OverflowError as error:
                    raise ValueError(f"Parameter {name!r} calculation is too large.") from error
            json_text(result)
            return result
        return {key: _resolve_parameters(child, parameters) for key, child in value.items()}
    if isinstance(value, list):
        return [_resolve_parameters(child, parameters) for child in value]
    return value


def load_workflow(path: str | Path, *, params: dict | None = None) -> Workflow:
    return parse_workflow(read_toml(path), default_name=Path(path).stem, params=params)


def parse_workflow(data: dict, *, default_name: str = "workflow", params: dict | None = None) -> Workflow:
    """Validate an in-memory plan using the same rules as a workflow file."""
    unknown = set(data) - {"name", "steps", "on_profile_failure", "parameters"}
    if unknown:
        raise ValueError(f"Unknown workflow options: {', '.join(sorted(unknown))}")
    name = data.get("name", default_name)
    if not isinstance(name, str) or not _ID.fullmatch(name):
        raise ValueError("Workflow name must contain only letters, numbers, underscores, dots, or hyphens.")
    policy = data.get("on_profile_failure", "continue")
    if policy not in ("continue", "stop"):
        raise ValueError("on_profile_failure must be continue or stop.")
    parameters = _workflow_parameters(data.get("parameters", {}), {} if params is None else params)
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("A workflow requires at least one [[steps]] table.")
    steps, seen = [], set()
    for raw in raw_steps:
        if not isinstance(raw, dict):
            raise ValueError("Every workflow step must be a table.")
        raw = _resolve_parameters(raw, parameters)
        unknown = set(raw) - {"id", "task", "params", "input_from", "timeout_seconds",
                              "retries", "retry_safe", "retry_delay_seconds", "always_run", "wait_until_stop"}
        if unknown:
            raise ValueError(f"Unknown step options: {', '.join(sorted(unknown))}")
        task = raw.get("task")
        if not isinstance(task, str) or not _MODULE.fullmatch(task):
            raise ValueError("Each step needs a dotted Python task name, for example demo.fill_form.")
        step_id = raw.get("id", task)
        if not isinstance(step_id, str) or not _ID.fullmatch(step_id) or step_id in seen:
            raise ValueError(f"Invalid or duplicate step id: {step_id!r}")
        source = raw.get("input_from")
        if source is not None and (not isinstance(source, str) or source not in seen):
            raise ValueError(f"input_from for {step_id} must reference an earlier step id.")
        params = raw.get("params", {})
        if not isinstance(params, dict):
            raise ValueError(f"params for {step_id} must be a table.")
        json_text(params)
        if "stop_at_time" in params:
            parse_stop_at_time(params["stop_at_time"])
        retries, retry_safe = raw.get("retries", 0), raw.get("retry_safe", False)
        if type(retries) is not int or retries < 0 or type(retry_safe) is not bool:
            raise ValueError("retries must be a nonnegative integer and retry_safe a boolean.")
        if retries and not retry_safe:
            raise ValueError(f"Step {step_id} enables retries but does not declare retry_safe = true.")
        always_run, wait_until_stop = raw.get("always_run", False), raw.get("wait_until_stop", False)
        if type(always_run) is not bool or type(wait_until_stop) is not bool:
            raise ValueError("always_run and wait_until_stop must be booleans.")
        steps.append(Step(step_id, task, params, source,
                          _duration(raw.get("timeout_seconds", 120), "timeout_seconds"), retries,
                          retry_safe, _duration(raw.get("retry_delay_seconds", 1), "retry_delay_seconds", allow_zero=True),
                          always_run, wait_until_stop))
        seen.add(step_id)
    return Workflow(name, tuple(steps), policy)


def workflow_backend(workflow: Workflow) -> str:
    browser_tasks = [step.task for step in workflow.steps if step.task != "vpnCheck"]
    if any(task.startswith("colab_human.") for task in browser_tasks):
        if any(not task.startswith("colab_human.") for task in browser_tasks):
            raise ValueError("A colab_human workflow cannot mix desktop and driver-based browser tasks.")
        return "desktop"
    return "driver"


def task_platform(task: str) -> str:
    platform = task.split(".", 1)[0]
    return "colab" if platform in {"colab_driver", "colab_human"} else platform


def resolve_tasks(workflow: Workflow) -> dict:
    workflow_backend(workflow)
    tasks = {}
    for step in workflow.steps:
        if step.task in tasks:
            continue
        module = importlib.import_module(f"zepuppeteer.tasks.{step.task}")
        task = getattr(module, "run", None)
        if not inspect.iscoroutinefunction(task):
            raise ValueError(f"Task {step.task} must define async def run(ctx: TaskContext) -> dict.")
        try:
            inspect.signature(task).bind(object())
        except TypeError as error:
            raise ValueError(f"Task {step.task} must accept one TaskContext argument.") from error
        tasks[step.task] = task
    return tasks
