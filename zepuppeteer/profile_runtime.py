"""Cross-process profile leases and private files for one browser session."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import os
from pathlib import Path
import tempfile
import threading
from uuid import uuid4

from .execution_policy import ActionLimiter, ProfileInUse, execution_policy
from .models import NeedsAttention
from .profile_desktop import profile_folder


_LEASES = {}
_CURRENT = ContextVar("profile_runtime", default=None)
_PROCESS_OWNER = None
_PROCESS_GUARD = threading.Lock()


def _owner():
    try:
        return asyncio.current_task() or threading.get_ident()
    except RuntimeError:
        return threading.get_ident()


def _private_directory(path):
    if path.is_symlink():
        raise ValueError(f"Profile runtime directory must not be symlinked: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.getuid():
        raise ValueError(f"Profile runtime directory belongs to a different user: {path}")
    path.chmod(0o700)
    return path


@contextmanager
def profile_lock(profile):
    """Lock the canonical browser-data root, even across differently named profiles.

    Nested calls by the owning task are allowed. Other tasks, processes and
    checkouts cannot borrow that lease. Lock files live outside browser data so
    deleting/recreating a profile cannot silently replace its lock inode.
    """
    root = profile.user_data_dir.expanduser().resolve()
    key = str(root)
    owner = _owner()
    held = _LEASES.get(key)
    if held is not None:
        if held[0] != owner:
            raise ProfileInUse(f"Browser data is already in use: {root}")
        yield
        return
    directory = _private_directory(Path("/tmp") / f"zepuppeteer-profile-locks-{os.getuid()}")
    identities = [hashlib.sha256(key.encode()).hexdigest()]
    if root.exists():
        info = root.stat()
        identities.append(hashlib.sha256(f"inode:{info.st_dev}:{info.st_ino}".encode()).hexdigest())
    locks = []
    try:
        for identity in sorted(identities):
            path = directory / (identity + ".lock")
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            lock = os.fdopen(descriptor, "a+")
            locks.append(lock)
            if os.fstat(descriptor).st_uid != os.getuid():
                raise ValueError("Profile lease belongs to another user.")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ProfileInUse(f"Browser data is already in use: {root}") from error
        _LEASES[key] = (owner, locks)
        try:
            yield
        finally:
            _LEASES.pop(key, None)
    finally:
        for lock in reversed(locks):
            lock.close()


@dataclass
class ProfileRuntime:
    profile: object
    downloads: Path
    temporary: Path
    logs: Path
    browser_log: Path
    limiter: ActionLimiter


def current_runtime():
    return _CURRENT.get()


def download_directory(profile):
    return (profile_folder(profile) / "downloads").absolute()


@contextmanager
def profile_runtime(profile, run_id=None):
    """Use only in a dedicated worker or a single-profile manual CLI process."""
    global _PROCESS_OWNER
    owner = _owner()
    current = current_runtime()
    if current is not None:
        if _PROCESS_OWNER != owner:
            raise ProfileInUse("A separate worker process is required for another profile session.")
        if current.profile.user_data_dir.resolve() != profile.user_data_dir.resolve():
            raise NeedsAttention("A worker process cannot switch to another profile's runtime.")
        yield current
        return
    with _PROCESS_GUARD:
        if _PROCESS_OWNER is not None:
            raise ProfileInUse("Concurrent profile runtimes require separate worker processes.")
        _PROCESS_OWNER = owner
    try:
        policy = execution_policy(profile)
        with profile_lock(profile):
            folder = profile_folder(profile)
            downloads = _private_directory(download_directory(profile))
            logs = _private_directory(folder / "logs")
            label = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:10]
            label = hashlib.sha256(label.encode()).hexdigest()[:20]
            with tempfile.TemporaryDirectory(prefix="zep-" + hashlib.sha256(str(folder).encode()).hexdigest()[:8] + "-", dir="/tmp") as temporary:
                previous = {key: os.environ.get(key) for key in ("TMPDIR", "TMP", "TEMP")}
                cached = tempfile.tempdir
                runtime = ProfileRuntime(profile, downloads, Path(temporary), logs,
                                         logs / f"{label}-browser.log", ActionLimiter(policy.min_action_interval_seconds))
                token = _CURRENT.set(runtime)
                try:
                    os.environ.update({key: temporary for key in previous})
                    tempfile.tempdir = temporary
                    yield runtime
                finally:
                    for key, value in previous.items():
                        if value is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = value
                    tempfile.tempdir = cached
                    _CURRENT.reset(token)
    finally:
        with _PROCESS_GUARD:
            _PROCESS_OWNER = None


def browser_log(profile):
    runtime = current_runtime()
    path = runtime.browser_log if runtime is not None else _private_directory(profile_folder(profile) / "logs") / "browser.log"
    descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    return os.fdopen(descriptor, "ab")
