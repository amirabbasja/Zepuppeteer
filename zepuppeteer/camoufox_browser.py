"""Visible Camoufox configuration for native logins and driver workflows."""

import asyncio
import importlib.util
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from .brave import browser_environment
from .camoufox_fingerprint import load_fingerprint
from .models import Profile


# Colab output uses cross-origin frames and service workers. Firefox's default
# cookie isolation can prevent those frames from accessing their stored data.
COOKIE_PREFS = {
    "network.cookie.cookieBehavior": 0,  # Accept first- and third-party cookies.
    "network.cookie.cookieBehavior.pbmode": 0,
    "dom.serviceWorkers.enabled": True,
}


def find_camoufox(executable: str | None = None) -> str | None:
    """Find an installed binary without downloading anything, including in previews."""
    executable = executable or os.environ.get("CAMOUFOX_EXECUTABLE_PATH")
    if executable:
        found = shutil.which(executable)
        if not found:
            raise ValueError(f"Camoufox executable is missing or not executable: {executable}")
        return str(Path(found).absolute())
    try:
        from camoufox.pkgman import launch_path
        from camoufox.multiversion import list_installed, load_config
        from camoufox.browser_pin import effective_pin, matches
    except ImportError:
        return None
    # Camoufox's default path resolver can download and rewrite its selection.
    # Read the selection ourselves so dry-run and --no-install are read-only.
    config = load_config()
    installed = list_installed()
    pin = effective_pin(config)
    if pin:
        selected = next((item for item in installed if matches(
            pin, item.repo_name, item.version.version or "", item.version.build)), None)
    else:
        selected = next((item for item in installed if item.relative_path == config.get("active_version")), None)
        if selected is None and not config.get("channel") and not config.get("pinned"):
            selected = next(iter(installed), None)
    if selected is None:
        return None
    path = Path(launch_path(selected.path))
    return str(path) if path.is_file() and os.access(path, os.X_OK) else None


def install_camoufox() -> None:
    """Fetch Camoufox and its launcher assets into this user's package cache."""
    if importlib.util.find_spec("camoufox") is None:
        install = shlex.join([sys.executable, "-m", "pip", "install", "-e", "."])
        raise RuntimeError(
            f"The Camoufox Python package is not installed in {sys.executable}. "
            "From the repository root, activate the project environment with "
            "source .venv/bin/activate and retry, or install this interpreter's "
            f"project dependencies with: {install}")
    subprocess.run([sys.executable, "-m", "camoufox", "fetch"], check=True)


def validate_desktop() -> None:
    if hasattr(os, "getuid") and os.getuid() == 0:
        raise RuntimeError("Run the browser as your normal desktop user, not root.")
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise RuntimeError("No desktop display found. Run in your desktop or VNC terminal with DISPLAY or WAYLAND_DISPLAY configured.")


def prepare_profile(profile: Profile) -> None:
    """Reject Chromium data rather than letting Firefox modify a Brave profile."""
    root = profile.user_data_dir
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError(f"Camoufox data must be a directory and not symlinked: {root}")
    if (profile.profile_directory is not None or (root / "Local State").exists()
            or (root / "Default").exists() or (root / "Preferences").exists()):
        raise ValueError("Camoufox requires separate Firefox profile data. "
                         "Use createProfile PROFILE --browser camoufox and log in once.")


def _options(**kwargs):
    # Configuration generation does not start or connect a browser driver.
    from camoufox.utils import launch_options
    fingerprint = load_fingerprint(kwargs["user_data_dir"], kwargs["os"])
    gpu = fingerprint.get("gpu", {})
    if not isinstance(gpu, dict) or any(not isinstance(gpu.get(key), str) or not gpu[key]
                                       for key in ("vendor", "renderer")):
        raise ValueError("The saved Camoufox fingerprint must include its GPU vendor and renderer.")
    kwargs["fingerprint"] = fingerprint
    # A named GPU avoids Camoufox's separate, visible host-GPU probe. Keep the
    # saved device and ordinary canvas rendering stable across browser restarts.
    kwargs["webgl_config"] = (gpu["vendor"], gpu["renderer"])
    kwargs["canvas_noise"] = False
    kwargs["i_know_what_im_doing"] = True
    return launch_options(**kwargs)


def native_command(profile: Profile, executable: str, options: dict) -> list[str]:
    """Start a separate normal Firefox process with the saved profile."""
    return [executable, '-no-remote', '-new-instance', '-profile',
            str(profile.user_data_dir), *options.get('args', [])]


async def profile_options(executable: str, profile: Profile, *, route=None, manual=False):
    """Generate configuration with the real binary, before any VPN wrapper."""
    prepare_profile(profile)
    prefs = {
        **COOKIE_PREFS,
        "browser.startup.page": 0,
        "browser.sessionstore.resume_from_crash": False,
        "browser.sessionstore.resume_session_once": False,
    }
    from .profile_runtime import download_directory
    prefs.update({"browser.download.folderList": 2, "browser.download.useDownloadDir": True,
                  "browser.download.dir": str(download_directory(profile)),
                  "browser.download.lastDir": str(download_directory(profile))})
    kwargs = dict(executable_path=executable, user_data_dir=str(profile.user_data_dir),
                  headless=False, firefox_user_prefs=prefs)
    if not manual:
        kwargs.update(no_viewport=True, handle_sigint=False, handle_sigterm=False,
                      main_world_eval=True, accept_downloads=True, downloads_path=str(download_directory(profile)))
    # Match the desktop's keyboard conventions for ControlOrMeta shortcuts.
    kwargs["os"] = {"linux": "linux", "darwin": "macos", "win32": "windows"}[sys.platform]
    environment = browser_environment()
    if environment is not None:
        kwargs["env"] = environment
    if route is not None:
        # Chromium's VPN command-line flags have no effect in Firefox.
        prefs["media.peerconnection.enabled"] = False
        prefs["network.http.http3.enable"] = False
        prefs["network.trr.mode"] = 5
        prefs["network.dns.disablePrefetch"] = True
        if route.protocol == "v2ray":
            if manual:
                # A native browser has no driver to apply a context proxy.
                prefs.update({"network.proxy.type": 1,
                              "network.proxy.socks": "127.0.0.1",
                              "network.proxy.socks_port": 1080,
                              "network.proxy.socks_version": 5})
            else:
                kwargs["proxy"] = {"server": "socks5://127.0.0.1:1080"}
            prefs.update({"network.proxy.socks_remote_dns": True,
                          "network.proxy.no_proxies_on": "",
                          "network.proxy.allow_hijacking_localhost": True,
                          "network.trr.mode": 5,
                          "network.dns.disablePrefetch": True})
    # Camoufox's config generation performs synchronous disk/CPU work.
    return await asyncio.to_thread(_options, **kwargs)


async def launch_context(playwright, executable: str, profile: Profile, *,
                         routed_executable: str | None = None, route=None):
    """Launch the persistent context used by driver workflows."""
    options = await profile_options(executable, profile, route=route)
    options["executable_path"] = routed_executable or executable
    return await playwright.firefox.launch_persistent_context(**options)
