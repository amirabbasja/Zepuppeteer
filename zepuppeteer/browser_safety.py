"""Local pixels, OS input, and VPN checks; no DOM, browser driver, or JS."""

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile

from .execution_policy import ProfileBlocked, execution_policy, restriction
from .models import NeedsAttention
from .profile_runtime import current_runtime


async def check_route(route):
    try:
        return await route.check_connection()
    except Exception as error:
        raise ProfileBlocked("VPN verification failed; navigation is blocked until manual review.", "vpn") from error


class OSViewport:
    def __init__(self, screen, pid):
        self.screen, self.pid = screen, pid
        self.io_lock = asyncio.Lock()

    async def capture(self, path):
        async with self.io_lock:
            await asyncio.to_thread(self.screen.activate, self.pid)
            return await asyncio.to_thread(self.screen.capture, path)

    async def act(self, action):
        runtime = current_runtime()
        async with self.io_lock:
            if runtime is not None:
                await runtime.limiter.wait()
            try:
                await asyncio.to_thread(self.screen.activate, self.pid)
                await asyncio.to_thread(self.screen.act, action)
            finally:
                if runtime is not None:
                    runtime.limiter.completed()

    def close(self):
        self.screen.close()


def _browser_pid(profile):
    directory = str(profile.user_data_dir)
    for path in sorted(Path("/proc").glob("[0-9]*/cmdline"), key=lambda p: int(p.parent.name)):
        try:
            arguments = [os.fsdecode(value) for value in path.read_bytes().split(b"\0")]
        except OSError:
            continue
        if f"--user-data-dir={directory}" in arguments or any(
                value in {"-profile", "--profile"} and index + 1 < len(arguments) and arguments[index + 1] == directory
                for index, value in enumerate(arguments)):
            return int(path.parent.name)
    return None


async def viewport(profile, browser=None, process=None):
    if browser is not None and callable(getattr(browser, "capture", None)) and callable(getattr(browser, "act", None)):
        return browser
    if browser is not None and getattr(browser, "_zepuppeteer_safety_viewport", None) is not None:
        return browser._zepuppeteer_safety_viewport
    from .desktop import DesktopScreen
    screen = DesktopScreen()
    try:
        for _ in range(60):
            pid = process.pid if process is not None else _browser_pid(profile)
            if pid is not None:
                try:
                    await asyncio.to_thread(screen.activate, pid)
                    result = OSViewport(screen, pid)
                    if browser is not None:
                        browser._zepuppeteer_safety_viewport = result
                    return result
                except NeedsAttention:
                    pass
            await asyncio.sleep(0.5)
        raise NeedsAttention("Could not verify the profile's visible browser window; navigation is blocked.")
    except BaseException:
        screen.close()
        raise


async def check_visible_restrictions(control, directory):
    from .tasks.colab_human.screen import ScreenshotReader
    frame = await ScreenshotReader(control, directory).capture()
    if blocked := restriction(frame.text):
        raise blocked
    return frame


async def verify_browser_route(profile, *, route, browser=None, process=None):
    """Read the actual visible browser's exit IP via local screenshot OCR."""
    if route.verification is None:
        raise ProfileBlocked("The VPN has not passed its DNS and tunnel-loss checks.", "vpn")
    control = await viewport(profile, browser, process)
    owned = isinstance(control, OSViewport) and browser is None
    old = getattr(control, "_safety_checking", False)
    control._safety_checking = True
    try:
        await check_route(route)
        with tempfile.TemporaryDirectory(prefix="vpn-browser-") as directory:
            from .tasks.colab_human.screen import ScreenshotReader
            reader = ScreenshotReader(control, directory)
            for url, key in ((route.probe_url, "browser_exit_ip"),
                             ("https://www.cloudflare.com/cdn-cgi/trace", "browser_dns_exit_ip")):
                for action in ({"action": "hotkey", "keys": ["ctrl", "l"]},
                               {"action": "type", "text": url},
                               {"action": "hotkey", "keys": ["enter"]}):
                    await control.act(action)
                observed = None
                for _ in range(5):
                    await asyncio.sleep(0.5)
                    frame = await reader.capture()
                    match = re.search(r"\bip\s*=\s*([0-9a-fA-F:.]+)", frame.text)
                    if match:
                        try:
                            observed = str(ipaddress.ip_address(match[1]))
                            break
                        except ValueError:
                            pass
                expected = route.verification["exit_ip"]
                if key == "browser_dns_exit_ip" and observed is not None:
                    expected = await route._exit_ip(url, version=ipaddress.ip_address(observed).version)
                if observed != expected:
                    raise ProfileBlocked("The visible browser's exit IP could not be matched to its verified VPN exit.", "vpn")
                route.verification[key] = observed
            runtime = current_runtime()
            if runtime is not None:
                path = runtime.logs / "vpn-verification.json"
                from .profile_transfer import atomic_write
                atomic_write(path, json.dumps(route.verification).encode())
            # Only the verification endpoint was visited. Workflow navigation
            # starts after this succeeds, from a fresh blank page.
            for action in ({"action": "hotkey", "keys": ["ctrl", "l"]},
                           {"action": "type", "text": "about:blank"},
                           {"action": "hotkey", "keys": ["enter"]}):
                await control.act(action)
    finally:
        control._safety_checking = old
        if owned:
            control.close()


async def run_guarded_task(task, ctx):
    route = getattr(ctx.browser, "_zepuppeteer_vpn_route", None)
    runtime = current_runtime()
    # Normal desktop input also checks visible restrictions immediately before
    # each OS action. Driver exceptions get the same pixel check at step entry.
    if runtime is not None:
        control = await viewport(ctx.profile, ctx.browser)
        await check_visible_restrictions(control, runtime.temporary / "step-safety")
    if route is None and runtime is None:
        return await task(ctx)
    if route is not None:
        await check_route(route)

    async def monitor():
        while True:
            await asyncio.sleep(execution_policy(ctx.profile).vpn_check_interval_seconds)
            if route is not None:
                try:
                    await route.check_connection()
                except Exception as error:
                    raise ProfileBlocked("VPN health verification failed; the current task was stopped.", "vpn") from error
            if runtime is not None:
                await check_visible_restrictions(control, runtime.temporary / "monitor-safety")

    work, health = asyncio.create_task(task(ctx)), asyncio.create_task(monitor())
    try:
        done, _ = await asyncio.wait({work, health}, return_when=asyncio.FIRST_COMPLETED)
        if health in done:
            health.result()
        return await work
    finally:
        for pending in (work, health):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(work, health, return_exceptions=True)
