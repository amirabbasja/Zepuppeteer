"""Remove one closed Camoufox profile while retaining its account configuration."""

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

from ..models import TaskResult, task_result


@contextmanager
def _closed_profile(directory):
    """Check Firefox's native profile lock and hold it during removal on POSIX."""
    lock = directory / ("parent.lock" if os.name == "nt" else ".parentlock")
    if lock.is_symlink():
        raise RuntimeError(f"Cannot verify that Camoufox is closed: symlinked profile lock {lock}")
    if os.name != "nt":
        legacy = directory / "lock"
        if legacy.is_symlink():
            address, _, pid = os.readlink(legacy).rpartition(":")
            # A '+' means Firefox also acquired the fcntl lock below. Without
            # that marker it may be using a remote/legacy symlink-only lock.
            if not address or not pid.startswith("+") or not pid[1:].isdigit():
                raise RuntimeError(f"Cannot verify that Camoufox is closed: unrecognized profile lock {legacy}")
        elif legacy.exists():
            raise RuntimeError(f"Cannot verify that Camoufox is closed: unrecognized profile lock {legacy}")
    descriptor = None
    try:
        try:
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0), 0o600)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("profile lock is not a regular file")
            if os.name == "nt":
                # Firefox opens parent.lock without sharing on Windows. A
                # successful open establishes it is closed; release our handle
                # before renaming, since Windows cannot rename open files.
                os.close(descriptor)
                descriptor = None
            else:
                import fcntl
                fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(f"Close Camoufox before removing {directory}. "
                               f"Could not acquire its profile lock: {error}") from error
        yield lock
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _remove_in_place(directory, lock):
    """Delete on filesystems without directory rename, keeping the lock last."""
    for entry in directory.iterdir():
        if entry == lock:
            continue
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink()
        else:
            shutil.rmtree(entry)
    # A new browser must not be able to create a replacement lock while any
    # existing profile data is still being removed.
    lock.unlink()
    directory.rmdir()


@task_result
async def removeProfile(profile_name: str, *, profiles_dir: str | Path = "./profiles",
                        dry_run: bool = False) -> TaskResult:
    """Delete only profiles/<name>/camoufox; no browser or display is needed."""
    if (not isinstance(profile_name, str) or not profile_name.strip()
            or profile_name.startswith(".") or not profile_name.isprintable()
            or "/" in profile_name or "\\" in profile_name):
        raise ValueError("Profile name must be a non-hidden single directory name.")
    root = Path(profiles_dir).expanduser().resolve(strict=True)
    folder = root / profile_name
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"Profile directory does not exist or is symlinked: {folder}")
    directory = folder / "camoufox"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError(f"Camoufox data must be a directory and not symlinked: {directory}")
    outputs = {"profile": profile_name, "browser": "camoufox",
               "user_data_dir": str(directory), "removed": False}
    if dry_run:
        outputs["would_remove"] = directory.is_dir()
        print(json.dumps(outputs, indent=2))
        return TaskResult(outputs=outputs, message="Camoufox removal preview; no files were changed.")
    if not directory.exists():
        print(f"Camoufox profile '{profile_name}' is already absent.", flush=True)
        return TaskResult(outputs=outputs, status="skipped", message="Camoufox profile is already absent.")

    with _closed_profile(directory) as lock:
        # Remove the selected tree under a unique name, so a newly created
        # profile at its old path cannot accidentally be included in rmtree.
        removing = folder / (".camoufox-removing-" + uuid4().hex)
        try:
            directory.rename(removing)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            # Studio/shared filesystems can reject a rename even when stat()
            # reports the same device. Delete only this locked profile in place.
            _remove_in_place(directory, lock)
        else:
            try:
                shutil.rmtree(removing)
            finally:
                # Preserve any remaining data at its usual path if deletion fails
                # or is interrupted. Never overwrite a newly created profile.
                if removing.exists() and not directory.exists() and not directory.is_symlink():
                    removing.rename(directory)
    outputs["removed"] = True
    print(f"Removed Camoufox profile '{profile_name}': {directory}", flush=True)
    return TaskResult(outputs=outputs, message="Camoufox browser data and saved fingerprint removed.")
