"""Normal Camoufox sessions controlled only through X11 pixels and OS input."""

import asyncio
import fcntl
import os
from pathlib import Path
import select
import signal
import tempfile
import time

from .camoufox_browser import native_command, profile_options
from .models import NeedsAttention


def owned_process(pid, launcher_pid):
    """VPN launch helpers can change the browser's group; retain ancestry ownership."""
    try:
        if os.getpgid(pid) == launcher_pid:
            return True
    except ProcessLookupError:
        return False
    for _ in range(64):
        if pid == launcher_pid:
            return True
        if pid <= 1:
            return False
        try:
            # The process name in /proc/stat may itself contain spaces or ')'.
            status = (Path('/proc') / str(pid) / 'stat').read_text()
            pid = int(status.rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


def group_running(group):
    for path in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = path.read_text().rsplit(')', 1)[1].split()
            if int(fields[2]) == group and fields[0] != 'Z':
                return True
        except (OSError, ValueError, IndexError):
            continue
    return False


class DesktopScreen:
    """OS window activation, screenshots, mouse, and keyboard; no browser connection."""

    def __init__(self):
        if not os.environ.get("DISPLAY"):
            raise NeedsAttention("colab_human requires an X11 desktop/VNC DISPLAY.")
        try:
            import pyautogui
            from PIL import ImageGrab
            from Xlib import display
        except ImportError as error:
            raise NeedsAttention("Install desktop controls with: python -m pip install -e '.[human]'") from error
        self.gui = pyautogui
        self.grab = ImageGrab.grab
        self.display = display.Display()
        # Keep PyAutoGUI's corner fail-safe enabled so a person can stop input.
        self.gui.FAILSAFE = True

    def activate(self, process_group):
        from Xlib import X, protocol

        root = self.display.screen().root
        clients = root.get_full_property(self.display.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
        candidates = []
        for identifier in clients.value if clients is not None else []:
            window = self.display.create_resource_object("window", int(identifier))
            pid = window.get_full_property(self.display.intern_atom("_NET_WM_PID"), X.AnyPropertyType)
            try:
                if pid is not None and owned_process(int(pid.value[0]), process_group):
                    candidates.append(window)
            except ProcessLookupError:
                continue
        if not candidates:
            raise NeedsAttention("The native Camoufox window is not available on this desktop.")
        window = candidates[-1]
        root.send_event(protocol.event.ClientMessage(
            window=window, client_type=self.display.intern_atom("_NET_ACTIVE_WINDOW"),
            data=(32, [2, X.CurrentTime, 0, 0, 0])),
            event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        window.configure(stack_mode=X.Above)
        window.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.display.sync()
        focused = self.display.get_input_focus().focus
        # Focus can belong to an input child of the owned browser window.
        while hasattr(focused, "query_tree"):
            if focused.id == window.id:
                self.window = window
                return
            parent = focused.query_tree().parent
            if not parent or parent.id == root.id:
                break
            focused = parent
        raise NeedsAttention("Could not focus the owned Camoufox window; no input was sent.")

    def maximize(self):
        from Xlib import X, protocol
        window = self.window
        root = self.display.screen().root
        root.send_event(protocol.event.ClientMessage(
            window=window, client_type=self.display.intern_atom('_NET_WM_STATE'),
            data=(32, [1, self.display.intern_atom('_NET_WM_STATE_MAXIMIZED_VERT'),
                       self.display.intern_atom('_NET_WM_STATE_MAXIMIZED_HORZ'), 2, 0])),
            event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        self.display.sync()

    def capture(self, path, *, preserve_hover=False):
        # Remove hover tooltips (including desktop dock tooltips) before reading
        # pixels. This only moves the pointer; it never clicks a guessed target.
        if not preserve_hover:
            width, height = self.gui.size()
            self.gui.moveTo(width - 24, height - 24, duration=0.1)
        time.sleep(0.2)
        image = self.grab(xdisplay=os.environ["DISPLAY"])
        image.save(path, "PNG")
        return image.size

    def act(self, action):
        kind = action["action"]
        if kind == "move":
            self.gui.moveTo(action["x"], action["y"], duration=0.2)
        elif kind == "click":
            self.gui.moveTo(action["x"], action["y"], duration=0.2)
            self.gui.click()
        elif kind == "scroll":
            self.gui.moveTo(action["x"], action["y"], duration=0.2)
            self.gui.scroll(action["amount"])
        elif kind == "hotkey":
            self.gui.hotkey(*action["keys"])
        elif kind == "type":
            self.gui.write(action["text"], interval=0.025)

    def clear_clipboard(self):
        from Xlib import X

        # Own an empty selection until Ctrl+C replaces it. Unlike releasing the
        # selection, this prevents a clipboard manager restoring cached text.
        previous = getattr(self, '_empty_clipboard', None)
        if previous is not None:
            previous.destroy()
        self._empty_clipboard = self.display.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self._empty_clipboard.set_selection_owner(self.display.intern_atom('CLIPBOARD'), X.CurrentTime)
        self.display.sync()

    def read_clipboard(self, timeout=5):
        """Receive the OS CLIPBOARD selection, including large INCR transfers."""
        from Xlib import X

        selection = self.display.intern_atom('CLIPBOARD')
        target = self.display.intern_atom('UTF8_STRING')
        incremental_type = self.display.intern_atom('INCR')
        property_atom = self.display.intern_atom('ZEPUPPETEER_CLIPBOARD')
        root = self.display.screen().root
        window = root.create_window(0, 0, 1, 1, 0, X.CopyFromParent,
                                    event_mask=X.PropertyChangeMask)
        deadline = time.monotonic() + timeout
        requested = incremental = False
        chunks = []
        try:
            while time.monotonic() < deadline:
                owner = self.display.get_selection_owner(selection) if not requested else None
                if not requested and owner and owner != getattr(self, '_empty_clipboard', None):
                    window.convert_selection(selection, target, property_atom, X.CurrentTime)
                    self.display.flush()
                    requested = True
                while self.display.pending_events():
                    event = self.display.next_event()
                    if getattr(event, 'window', getattr(event, 'requestor', None)) != window:
                        continue
                    if event.type == X.SelectionNotify:
                        if event.property == X.NONE:
                            raise NeedsAttention('The copied output does not offer UTF-8 clipboard text.')
                        value = window.get_full_property(property_atom, X.AnyPropertyType)
                        if value is None:
                            raise NeedsAttention('The copied output did not provide clipboard text.')
                        if value.property_type != incremental_type:
                            return bytes(value.value).decode('utf-8', errors='replace')
                        incremental = True
                        window.delete_property(property_atom)
                        self.display.flush()
                    elif (incremental and event.type == X.PropertyNotify
                          and event.atom == property_atom and event.state == X.PropertyNewValue):
                        value = window.get_full_property(property_atom, X.AnyPropertyType)
                        window.delete_property(property_atom)
                        self.display.flush()
                        if value is None:
                            continue
                        if not len(value.value):
                            return b''.join(chunks).decode('utf-8', errors='replace')
                        chunks.append(bytes(value.value))
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    select.select([self.display.fileno()], [], [], min(0.1, remaining))
            raise NeedsAttention('No fresh clipboard text arrived after copying the output.')
        finally:
            window.destroy()
            empty = getattr(self, '_empty_clipboard', None)
            if empty is not None:
                empty.destroy()
                self._empty_clipboard = None
            self.display.flush()

    def close(self):
        empty = getattr(self, '_empty_clipboard', None)
        if empty is not None:
            empty.destroy()
        self.display.close()


class DesktopBrowser:
    """Own one native process group and serialize access to the physical desktop."""

    def __init__(self, process, screen, lock, lease=None, log=None, profile=None):
        self.process, self.screen, self.lock = process, screen, lock
        self._preserve_hover = False
        self.lease, self.log, self.profile = lease, log, profile
        self._safety_checking = False
        self.io_lock = asyncio.Lock()
        from .profile_runtime import current_runtime
        self.runtime = current_runtime()

    @classmethod
    async def open(cls, executable, profile, *, routed_executable=None, route=None):
        from .profile_runtime import browser_log, profile_lock
        lease = profile_lock(profile)
        lease.__enter__()
        display_name = os.environ.get("DISPLAY", "").replace("/", "_")
        lock_path = Path("/tmp") / f"zepuppeteer-desktop-{os.getuid()}-{display_name}.lock"
        try:
            lock = os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a")
        except BaseException:
            lease.__exit__(None, None, None)
            raise
        screen = process = log = None
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise NeedsAttention("Another human workflow is using this desktop. Run them sequentially.") from error
            screen = DesktopScreen()
            options = await profile_options(executable, profile, route=route, manual=True)
            log = browser_log(profile)
            process = await asyncio.create_subprocess_exec(
                *native_command(profile, routed_executable or executable, options),
                env=options.get('env'), start_new_session=True,
                stdout=log, stderr=log)
            browser = cls(process, screen, lock, lease, log, profile)
            for _ in range(60):
                if process.returncode is not None:
                    raise NeedsAttention(f"Native Camoufox exited with status {process.returncode}.")
                try:
                    await asyncio.to_thread(screen.activate, process.pid)
                    await asyncio.to_thread(screen.maximize)
                    await asyncio.sleep(0.8)
                    await asyncio.to_thread(screen.activate, process.pid)
                    return browser
                except NeedsAttention:
                    await asyncio.sleep(0.5)
            raise NeedsAttention("Native Camoufox did not display a window within 30 seconds.")
        except BaseException:
            if process is not None:
                await cls(process, screen, lock, lease, log, profile).close()
            else:
                if screen is not None:
                    screen.close()
                lock.close()
                if log is not None:
                    log.close()
                lease.__exit__(None, None, None)
            raise

    async def capture(self, path):
        if self.process.returncode is not None:
            raise NeedsAttention("The owned native Camoufox session has exited.")
        async with self.io_lock:
            await asyncio.to_thread(self.screen.activate, self.process.pid)
            return await asyncio.to_thread(self.screen.capture, path, preserve_hover=self._preserve_hover)

    async def act(self, action):
        if self.process.returncode is not None:
            raise NeedsAttention("The owned native Camoufox session has exited; no input was sent.")
        if self.profile is not None and not self._safety_checking:
            route = getattr(self, "_zepuppeteer_vpn_route", None)
            if route is not None and action.get("action") in {"click", "hotkey", "type"}:
                from .browser_safety import check_route
                await check_route(route)
            from .browser_safety import check_visible_restrictions
            directory = self.runtime.temporary / "action-safety" if self.runtime else Path(tempfile.gettempdir()) / f"zep-safety-{self.process.pid}"
            await check_visible_restrictions(self, directory)
        async with self.io_lock:
            if self.runtime is not None:
                await self.runtime.limiter.wait()
            try:
                await asyncio.to_thread(self.screen.activate, self.process.pid)
                await asyncio.to_thread(self.screen.act, action)
            finally:
                if self.runtime is not None:
                    self.runtime.limiter.completed()
            self._preserve_hover = action['action'] == 'move'

    async def clear_clipboard(self):
        if self.process.returncode is not None:
            raise NeedsAttention('The owned native Camoufox session has exited.')
        async with self.io_lock:
            await asyncio.to_thread(self.screen.activate, self.process.pid)
            await asyncio.to_thread(self.screen.clear_clipboard)

    async def read_clipboard(self):
        if self.process.returncode is not None:
            raise NeedsAttention('The owned native Camoufox session has exited.')
        async with self.io_lock:
            await asyncio.to_thread(self.screen.activate, self.process.pid)
            return await asyncio.to_thread(self.screen.read_clipboard)

    async def close(self):
        try:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), timeout=10)
            except asyncio.TimeoutError:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
            # The launcher shell may exit before the browser's children finish
            # flushing profile data. Wait before releasing the profile and VPN.
            deadline = time.monotonic() + 5
            while await asyncio.to_thread(group_running, self.process.pid):
                if time.monotonic() >= deadline:
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    break
                await asyncio.sleep(0.1)
            deadline = time.monotonic() + 2
            while await asyncio.to_thread(group_running, self.process.pid):
                if time.monotonic() >= deadline:
                    raise NeedsAttention('Native Camoufox processes did not finish closing.')
                await asyncio.sleep(0.05)
        finally:
            try:
                self.screen.close()
            finally:
                self.lock.close()
                if self.log is not None:
                    self.log.close()
                if self.lease is not None:
                    self.lease.__exit__(None, None, None)
