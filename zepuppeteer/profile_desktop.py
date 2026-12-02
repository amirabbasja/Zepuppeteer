"""Persistent profile display assignments and on-demand, visible VNC desktops.

Environment changes are local to a dedicated scheduler worker (or a manual
profile command). Never enter this context concurrently in one process.
"""

import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import stat
import tempfile

from .models import NeedsAttention
from .profile_transfer import atomic_write


_ASSIGNMENT = ".desktop.json"
_DISPLAY = re.compile(r":([1-9][0-9]*)(?:\.0)?")
_ENVIRONMENT = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "SESSION_MANAGER")
_BUNDLED_DESKTOP = Path(__file__).resolve().parents[1] / "data/desktop/bin"


def _desktop_tool(name):
    installed = shutil.which(name)
    if installed:
        return installed
    bundled = _BUNDLED_DESKTOP / name
    return str(bundled) if bundled.is_file() and os.access(bundled, os.X_OK) else None


def profile_folder(profile):
    if profile.manifest_path is not None:
        return profile.manifest_path.parent
    directory = profile.user_data_dir
    return directory.parent if directory.name in {"src", "camoufox"} else directory


def assigned_display(profile):
    path = profile_folder(profile) / _ASSIGNMENT
    if path.is_symlink():
        raise ValueError(f"Desktop assignment must not be symlinked: {path}")
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8")).get("display")
    match = _DISPLAY.fullmatch(value) if isinstance(value, str) else None
    if match is None or int(match[1]) > 32767:
        raise ValueError(f"Invalid profile desktop display in {path}.")
    return f":{int(match[1])}"


def assign_desktop(profile):
    """Allocate without starting any desktop or changing the profile manifest."""
    folder = profile_folder(profile)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = folder.parent / ".desktops.lock"
    if folder.is_symlink() or lock_path.is_symlink():
        raise ValueError("Profile desktop directories and locks must not be symlinked.")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = assigned_display(profile)
        if existing is not None:
            return existing
        used = set()
        for sibling in folder.parent.iterdir():
            path = sibling / _ASSIGNMENT
            if sibling.is_dir() and not sibling.is_symlink() and path.is_file() and not path.is_symlink():
                value = json.loads(path.read_text(encoding="utf-8")).get("display")
                if isinstance(value, str):
                    used.add(value.split(".", 1)[0])
        main = os.environ.get("DISPLAY", "").split(".", 1)[0]
        for number in range(100, 32768):
            display = f":{number}"
            if (display not in used and display != main
                    and not Path(f"/tmp/.X11-unix/X{number}").exists()
                    and not Path(f"/tmp/.X{number}-lock").exists()):
                atomic_write(folder / _ASSIGNMENT, json.dumps({"display": display}).encode())
                return display
    raise RuntimeError("No unused display is available for this profile.")


def desktop_dependencies():
    server = _desktop_tool("Xvnc") or _desktop_tool("Xtigervnc")
    manager = shlex.split(os.environ.get("ZEPUPPETEER_WINDOW_MANAGER", ""))
    if not manager:
        manager = next(([path] for name in ("openbox", "xfwm4", "fluxbox", "icewm", "x-window-manager")
                        if (path := _desktop_tool(name))), [])
    if not server or not manager or not shutil.which(manager[0]) or not all(shutil.which(c) for c in ("xauth", "xdpyinfo")):
        raise NeedsAttention("Profile desktops require TigerVNC, a window manager, xauth and xdpyinfo. "
                             "Install with: sudo apt-get install tigervnc-standalone-server openbox xauth x11-utils")
    return server, manager


async def _stop(process):
    if process is None or process.returncode is not None:
        return
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), 5)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


async def _spawn(*arguments, **options):
    """Do not lose a newly created child if cancellation arrives during spawn."""
    pending = asyncio.create_task(asyncio.create_subprocess_exec(*arguments, **options))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        process = await pending
        await _stop(process)
        raise


def _identity(pid):
    try:
        root = Path("/proc") / str(pid)
        stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            return None
        return {"pid": pid, "started": stat[19], "command": (root / "cmdline").read_bytes().hex()}
    except (OSError, IndexError):
        return None


async def _recover(folder, display):
    """Reap only recorded, identity-verified children left by a killed worker."""
    path = folder / ".desktop-session.json"
    if path.is_symlink():
        raise ValueError("Desktop session state must not be symlinked.")
    if not path.exists():
        return
    state = json.loads(path.read_text())
    if state.get("display") != display:
        raise NeedsAttention("Saved desktop ownership does not match this profile's assigned display.")
    for identity in reversed(state.get("processes", [])):
        for signum, attempts in ((signal.SIGTERM, 50), (signal.SIGKILL, 10)):
            if _identity(identity["pid"]) != identity:
                break
            try:
                os.kill(identity["pid"], signum)
            except ProcessLookupError:
                break
            for _ in range(attempts):
                if _identity(identity["pid"]) != identity:
                    break
                await asyncio.sleep(0.1)
        if _identity(identity["pid"]) == identity:
            raise NeedsAttention("Could not stop this profile's previous desktop process.")
    processes = state.get("processes", [])
    if processes:
        server = processes[0]
        command = bytes.fromhex(server["command"]).split(b"\0")
        if command and Path(os.fsdecode(command[0])).name in {"Xvnc", "Xtigervnc"} and _identity(server["pid"]) is None:
            # SIGKILL can leave X11's filesystem locks behind. Remove them only
            # when the lock still names our dead server, never an unowned one.
            lock = Path(f"/tmp/.X{display[1:]}-lock")
            socket = Path(f"/tmp/.X11-unix/X{display[1:]}")
            if (lock.is_file() and not lock.is_symlink() and lock.stat().st_uid == os.getuid()
                    and lock.read_text().strip() == str(server["pid"])):
                if socket.exists() and not socket.is_symlink():
                    info = socket.stat()
                    if info.st_uid == os.getuid() and stat.S_ISSOCK(info.st_mode):
                        socket.unlink()
                lock.unlink()
    temporary = state.get("temporary", "")
    if (Path(temporary).parent == Path(tempfile.gettempdir())
            and Path(temporary).name.startswith("zep-desktop-") and not Path(temporary).is_symlink()):
        shutil.rmtree(temporary, ignore_errors=True)
    path.unlink()


async def _ready(process, environment):
    for _ in range(100):
        if process.returncode is not None:
            raise NeedsAttention("The profile VNC desktop exited during startup; inspect desktop.log.")
        probe = await _spawn("xdpyinfo", "-display", environment["DISPLAY"],
                    env=environment, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            if await asyncio.wait_for(probe.wait(), 1) == 0:
                return
        finally:
            await _stop(probe)
        await asyncio.sleep(0.1)
    raise NeedsAttention("Timed out waiting for the profile VNC desktop; inspect desktop.log.")


@asynccontextmanager
async def profile_desktop(profile, *, view=False):
    """Start only this profile's desktop, then stop it after browser/VPN cleanup."""
    display = assign_desktop(profile)
    if display == os.environ.get("DISPLAY", "").split(".", 1)[0]:
        raise NeedsAttention("The assigned profile desktop is the main display; refusing to manage it.")
    server, manager = desktop_dependencies()
    viewer_command = (_desktop_tool("vncviewer") or _desktop_tool("xtigervncviewer")) if view else None
    if view and not viewer_command:
        raise NeedsAttention("Manual profile desktops require a VNC viewer. Install with: "
                             "sudo apt-get install tigervnc-viewer")
    folder = profile_folder(profile)
    lock_path = folder / ".desktop.lock"
    if lock_path.is_symlink():
        raise ValueError("The profile desktop lock must not be symlinked.")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise NeedsAttention(f"Profile {profile.name!r} is already open on its desktop.") from error
        await _recover(folder, display)
        number = display[1:]
        if Path(f"/tmp/.X11-unix/X{number}").exists() or Path(f"/tmp/.X{number}-lock").exists():
            raise NeedsAttention(f"Display {display} is already in use; no existing desktop was changed.")
        previous = {name: os.environ.get(name) for name in _ENVIRONMENT}
        desktop = window_manager = viewer = None
        with tempfile.TemporaryDirectory(prefix="zep-desktop-") as temporary:
            state_path = folder / ".desktop-session.json"
            processes = []

            def record(process):
                identity = _identity(process.pid)
                if identity is not None:
                    processes.append(identity)
                atomic_write(state_path, json.dumps({"display": display, "temporary": temporary,
                                                     "processes": processes}).encode())

            authority = Path(temporary) / "Xauthority"
            authority.touch(mode=0o600)
            main_environment = os.environ.copy()
            environment = main_environment.copy()
            for name in _ENVIRONMENT:
                environment.pop(name, None)
            environment.update(DISPLAY=display, XAUTHORITY=str(authority))
            log_path = folder / "desktop.log"
            if log_path.is_symlink():
                raise ValueError("The desktop log must not be symlinked.")
            with log_path.open("ab") as log:
                try:
                    auth = await _spawn("xauth", "-f", str(authority), "add", display,
                                ".", secrets.token_hex(16), env=environment, stdout=log, stderr=log)
                    try:
                        if await auth.wait():
                            raise NeedsAttention("Could not create profile desktop authentication.")
                    finally:
                        await _stop(auth)
                    socket = Path(temporary) / "vnc.sock"
                    desktop = await _spawn(server, display, "-geometry", "1366x900",
                                "-depth", "24", "-nolisten", "tcp", "-auth", str(authority),
                                "-rfbport", "-1", "-rfbunixpath", str(socket), "-rfbunixmode", "0600",
                                "-SecurityTypes", "None", "-desktop", f"Zepuppeteer: {profile.name}",
                                env=environment, stdout=log, stderr=log)
                    record(desktop)
                    await _ready(desktop, environment)
                    window_manager = await _spawn(*manager, env=environment,
                                                  stdout=log, stderr=log)
                    record(window_manager)
                    if viewer_command:
                        viewer = await _spawn(viewer_command, "-AcceptClipboard=0", "-SendClipboard=0", str(socket),
                                              env=main_environment, stdout=log, stderr=log)
                        record(viewer)
                    for name in _ENVIRONMENT:
                        os.environ.pop(name, None)
                    os.environ.update({name: environment[name] for name in _ENVIRONMENT if name in environment})
                    print(f"[{profile.name}] Desktop {display} started; VNC socket: {socket}", flush=True)
                    yield display
                finally:
                    async def close():
                        try:
                            await _stop(viewer)
                        finally:
                            try:
                                await _stop(window_manager)
                            finally:
                                await _stop(desktop)
                    cleanup = asyncio.create_task(close())
                    cancelled = False
                    try:
                        while not cleanup.done():
                            try:
                                await asyncio.shield(cleanup)
                            except asyncio.CancelledError:
                                cancelled = True
                                continue
                        cleanup.result()
                        state_path.unlink(missing_ok=True)
                    finally:
                        for name, value in previous.items():
                            if value is None:
                                os.environ.pop(name, None)
                            else:
                                os.environ[name] = value
                    print(f"[{profile.name}] Desktop {display} stopped.", flush=True)
                    if cancelled:
                        raise asyncio.CancelledError
