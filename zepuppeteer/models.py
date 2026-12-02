"""Contracts shared by profile discovery, tasks, and the workflow runner."""

from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext
    from .desktop import DesktopBrowser


@dataclass(frozen=True)
class Profile:
    # Identity is the directory name, so changing a display name cannot retarget a group.
    name: str
    user_data_dir: Path
    profile_directory: str | None = None
    enabled: bool = True
    tags: tuple[str, ...] = ()
    settings: dict[str, Any] = field(default_factory=dict)
    browser_display_name: str | None = None
    manifest_path: Path | None = None


@dataclass(frozen=True)
class Step:
    id: str
    task: str
    params: dict[str, Any] = field(default_factory=dict)
    input_from: str | None = None
    timeout_seconds: float = 120
    retries: int = 0
    retry_safe: bool = False
    retry_delay_seconds: float = 1
    always_run: bool = False
    wait_until_stop: bool = False


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: tuple[Step, ...]
    on_profile_failure: str = "continue"


@dataclass(frozen=True)
class TaskContext:
    browser: "BrowserContext | DesktopBrowser"
    profile: Profile
    params: dict[str, Any]
    inputs: dict[str, Any]
    artifact_dir: Path
    run_id: str
    step_id: str
    stop_at: datetime | None = None
    resuming: bool = False


class TaskResult(dict):
    """A JSON result dictionary with convenient access to workflow metadata."""

    def __init__(self, outputs=None, status="success", message="", *, success=None, error=""):
        if success is None:
            success = status in ("success", "skipped")
        elif success is False and status == "success":
            status = "failed"
        super().__init__(success=success, error=error, outputs={} if outputs is None else outputs,
                         status=status, message=message)

    success = property(lambda self: self["success"])
    error = property(lambda self: self["error"])
    outputs = property(lambda self: self["outputs"])
    status = property(lambda self: self["status"])
    message = property(lambda self: self["message"])


def normalize_task_result(value) -> TaskResult:
    """Accept plain dictionaries while enforcing the task result contract."""
    if not isinstance(value, dict):
        raise TypeError(f"Task must return a dictionary with success and error, got {type(value).__name__}.")
    if type(value.get("success")) is not bool or not isinstance(value.get("error"), str):
        raise ValueError("Task results require a boolean success and a string error.")
    success, error = value["success"], value["error"]
    if success and error:
        raise ValueError("Successful task results must have an empty error.")
    if not success and not error.strip():
        raise ValueError("Failed task results must describe the error.")
    status = value.get("status", "success" if success else "failed")
    if status not in ("success", "skipped", "failed") or success != (status != "failed"):
        raise ValueError("Task result status must agree with success.")
    outputs, message = value.get("outputs", {}), value.get("message", "")
    if not isinstance(outputs, dict) or not isinstance(message, str):
        raise ValueError("Task result outputs must be a dictionary and message a string.")
    from .config import json_text
    json_text(outputs)
    result = TaskResult(outputs, status, message, success=success, error=error)
    if "needs_attention" in value:
        if type(value["needs_attention"]) is not bool:
            raise ValueError("needs_attention must be a boolean.")
        result["needs_attention"] = value["needs_attention"]
    if "profile_busy" in value:
        if type(value["profile_busy"]) is not bool:
            raise ValueError("profile_busy must be a boolean.")
        result["profile_busy"] = value["profile_busy"]
    if "sign_in_required" in value:
        if type(value["sign_in_required"]) is not bool or (value["sign_in_required"] and success):
            raise ValueError("sign_in_required must be a boolean and can only be true for a failure.")
        result["sign_in_required"] = value["sign_in_required"]
    return result


def task_result(function):
    """Make a public async task return a result dictionary, preserving cancellation."""
    @wraps(function)
    async def wrapped(*args, **kwargs):
        try:
            return normalize_task_result(await function(*args, **kwargs))
        except Exception as error:
            result = TaskResult(success=False, error=str(error) or type(error).__name__)
            result["needs_attention"] = isinstance(error, NeedsAttention)
            if isinstance(error, SignInRequired):
                result["sign_in_required"] = True
            return result
    return wrapped


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    status: str
    succeeded: int
    failed: int
    skipped: int
    artifact_dir: Path
    results: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    error: str = ""
    unfinished: bool = False


class NeedsAttention(RuntimeError):
    """Login, MFA, or another manual prerequisite prevents unattended execution."""


class SignInRequired(NeedsAttention):
    """The browser explicitly requires manual sign-in for this profile."""

    def __init__(self, message="Manual sign-in is required."):
        super().__init__(message or "Manual sign-in is required.")
