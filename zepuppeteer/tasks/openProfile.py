"""Open an existing account in regular Brave for manual logins."""

import asyncio
import json
import os
from pathlib import Path
import shlex

from ..brave import browser_environment, find_brave, profile_network
from ..models import Profile, TaskResult, task_result
from ..profiles import load_profile
from ..profile_desktop import assigned_display, profile_desktop
from ..profile_runtime import browser_log, profile_runtime, download_directory
from ..vpn import vpn_required
from .vpnCheck import _stop


def native_command(profile: Profile, executable: str) -> list[str]:
    return [executable, f"--user-data-dir={profile.user_data_dir}",
            f"--profile-directory={profile.profile_directory or 'Default'}", "--new-window",
            "--start-maximized"]


async def launch_native_profile(profile: Profile, executable: str) -> None:
    """Open regular Brave and retain VPN routing until the browser exits."""
    with profile_runtime(profile):
        async with profile_desktop(profile, view=True):
            return await _launch_on_desktop(profile, executable)


async def _launch_on_desktop(profile: Profile, executable: str) -> None:
    _prepare_downloads(profile)
    command = native_command(profile, executable)
    print(f"Opening profile '{profile.name}' for manual login:\n{shlex.join(command)}", flush=True)
    async with profile_network(profile, executable) as (browser_executable, route):
        log = browser_log(profile)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(browser_executable, *command[1:], env=browser_environment(), stdout=log, stderr=log)
            if route is not None:
                from ..browser_safety import verify_browser_route
                await verify_browser_route(profile, process=process, route=route)
            returncode = await process.wait()
        except BaseException:
            if process is not None:
                await _stop(process)
            raise
        finally:
            log.close()
    if returncode:
        raise RuntimeError(f"Brave exited with status {returncode}.")


def _prepare_downloads(profile):
    from ..profile_transfer import atomic_write, ensure_closed, recover_stale_browser_locks
    path = profile.user_data_dir / (profile.profile_directory or "Default") / "Preferences"
    if path.is_symlink():
        raise ValueError("Browser preferences must not be symlinked.")
    recover_stale_browser_locks(profile.user_data_dir)
    ensure_closed(profile.user_data_dir)
    data = json.loads(path.read_text()) if path.exists() else {}
    data.setdefault("download", {})["default_directory"] = str(download_directory(profile))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(data).encode())


@task_result
async def openProfile(profile_name: str, *, profiles_dir: str | Path = "./profiles",
                      executable: str | None = None, dry_run: bool = False) -> TaskResult:
    """Launch native Brave with the selected account's existing browser data."""
    if (not isinstance(profile_name, str) or not profile_name.strip()
            or profile_name.startswith(".") or not profile_name.isprintable()
            or "/" in profile_name or "\\" in profile_name):
        raise ValueError("Profile name must be a non-hidden single directory name.")
    root = Path(profiles_dir).expanduser().resolve(strict=True)
    folder = root / profile_name
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"Profile directory does not exist or is symlinked: {folder}")
    profile = load_profile(folder)
    if not profile.user_data_dir.is_dir():
        raise ValueError(f"Browser data does not exist for '{profile_name}'. Run createProfile first.")
    executable = find_brave(executable)
    if executable is None:
        raise RuntimeError("Brave is not installed. Install Brave or supply --executable.")
    command = native_command(profile, executable)
    outputs = {"profile": profile.name, "user_data_dir": str(profile.user_data_dir),
               "profile_directory": profile.profile_directory or "Default",
               "browser_display_name": profile.browser_display_name, "command": command,
               "use_vpn": vpn_required(profile)}
    outputs["desktop_display"] = assigned_display(profile)
    if dry_run:
        print(json.dumps(outputs, indent=2))
        return TaskResult(outputs=outputs, message="Manual browser launch preview.")
    if hasattr(os, "getuid") and os.getuid() == 0:
        raise RuntimeError("Run Brave as your normal desktop user, not root.")
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise RuntimeError("Manual login requires a desktop display. Run in a desktop terminal.")
    await launch_native_profile(profile, executable)
    outputs["desktop_display"] = assigned_display(profile)
    return TaskResult(outputs=outputs, message="Brave manual login session finished.")
