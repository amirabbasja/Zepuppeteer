"""Create/reopen Camoufox data in a regular browser for manual logins."""

import asyncio
import json
from pathlib import Path

from ..brave import profile_network
from ..camoufox_browser import find_camoufox, install_camoufox, native_command, profile_options, validate_desktop
from ..camoufox_fingerprint import FINGERPRINT_FILE
from ..models import TaskResult, task_result
from ..profiles import load_profile
from ..profile_desktop import assign_desktop, assigned_display, profile_desktop
from ..profile_runtime import browser_log, profile_lock, profile_runtime
from .vpnCheck import _stop


async def launch_manual_profile(profile, executable):
    """Keep the profile's VPN alive until its normal browser process exits."""
    with profile_runtime(profile):
        async with profile_desktop(profile, view=True):
            return await _launch_on_desktop(profile, executable)


async def _launch_on_desktop(profile, executable):
    async with profile_network(profile, executable, browser_args=[]) as (routed, route):
        options = await profile_options(executable, profile, route=route, manual=True)
        command = native_command(profile, routed, options)
        print(f"Opening profile: {profile.name} (normal Camoufox; no browser driver).", flush=True)
        log = browser_log(profile)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *command, env=options.get('env'),
                stdout=log, stderr=log)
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
        raise RuntimeError(f"Camoufox exited with status {returncode}.")


@task_result
async def camoufox_profile(profile_name, *, profiles_dir="./profiles", executable=None,
                           no_install=False, dry_run=False, create=False):
    if (not isinstance(profile_name, str) or not profile_name.strip()
            or profile_name.startswith(".") or not profile_name.isprintable()
            or "/" in profile_name or "\\" in profile_name):
        raise ValueError("Profile name must be a non-hidden single directory name.")
    folder = Path(profiles_dir).expanduser().resolve() / profile_name
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ValueError(f"Profile must be a directory and not symlinked: {folder}")
    profile = load_profile(folder, initialize=create, browser="camoufox")
    if not create and not profile.user_data_dir.is_dir():
        raise ValueError(f"Camoufox data does not exist. Run createProfile {profile_name} --browser camoufox first.")
    executable = find_camoufox(executable)
    outputs = {"profile": profile.name, "browser": "camoufox", "launch_mode": "native",
               "user_data_dir": str(profile.user_data_dir),
               "fingerprint_path": str(profile.user_data_dir / FINGERPRINT_FILE),
               "manifest_path": str(profile.manifest_path) if profile.manifest_path else None}
    outputs["desktop_display"] = assigned_display(profile)
    if dry_run:
        print(json.dumps({**outputs, "executable": executable or "Camoufox will be installed with python -m camoufox fetch"}, indent=2))
        return TaskResult(outputs=outputs, message="Camoufox profile preview; no files written.")
    validate_desktop()
    if not executable:
        if no_install:
            raise RuntimeError("Camoufox is not installed. Run python -m camoufox fetch.")
        install_camoufox()
        executable = find_camoufox()
        if not executable:
            raise RuntimeError("Camoufox fetch finished but the browser could not be found.")
    with profile_lock(profile):
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not profile.manifest_path.exists():
                with profile.manifest_path.open("x", encoding="utf-8") as stream:
                    stream.write('enabled = true\ntags = []\n\n[settings]\n')
            profile.user_data_dir.mkdir(exist_ok=True, mode=0o700)
        outputs["desktop_display"] = assign_desktop(profile)
        print("Log in to the required websites in Camoufox, then close the browser. "
              f"Saved sessions stay in {profile.user_data_dir}.", flush=True)
        await launch_manual_profile(profile, executable)
    return TaskResult(outputs=outputs, message="Camoufox login session closed; browser data retained.")
