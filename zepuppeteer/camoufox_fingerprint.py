"""Keep one generated Camoufox device identity with each driver profile."""

import json
import os
from pathlib import Path
import tempfile

from .config import json_text


FINGERPRINT_FILE = "fingerprint.json"


def _generate(browser_os):
    # Import fingerprint generation only when a new identity is needed.
    from camoufox.fingerprints import generate_fingerprint
    from camoufox.utils import get_screen_cons

    return generate_fingerprint(os=browser_os, screen=get_screen_cons(False))


def _validate(data, browser_os):
    json_text(data)  # Reject NaN/Infinity and nonportable values as well.
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1):
        raise ValueError("unsupported fingerprint file version")
    if data.get("os") != browser_os:
        raise ValueError(f"saved fingerprint OS is {data.get('os')!r}, current OS is {browser_os!r}")
    fingerprint = data.get("fingerprint")
    if not isinstance(fingerprint, dict):
        raise ValueError("fingerprint must be an object")
    navigator, screen = fingerprint.get("navigator"), fingerprint.get("screen")
    if (not isinstance(navigator, dict) or not isinstance(navigator.get("userAgent"), str)
            or "Firefox/" not in navigator["userAgent"]):
        raise ValueError("fingerprint must describe Firefox")
    if (not isinstance(screen, dict) or any(type(screen.get(key)) is not int or screen[key] <= 0
                                          for key in ("width", "height"))):
        raise ValueError("fingerprint must include valid screen dimensions")
    return fingerprint


def _read(path, browser_os):
    if path.is_symlink():
        raise ValueError(f"Saved Camoufox fingerprint must not be symlinked: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _validate(data, browser_os)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, TypeError) as error:
        # Never rotate a returning account's identity because its file is bad.
        raise ValueError(f"Cannot use saved Camoufox fingerprint {path}: {error}. "
                         "Restore a valid fingerprint file before reopening this profile.") from error


def load_fingerprint(user_data_dir: str | Path, browser_os: str) -> dict:
    """Load an identity or atomically publish one before the first browser launch."""
    root = Path(user_data_dir)
    if root.is_symlink():
        raise ValueError(f"Camoufox data must not be symlinked: {root}")
    path = root / FINGERPRINT_FILE
    try:
        return _read(path, browser_os)
    except FileNotFoundError:
        pass

    data = {"version": 1, "os": browser_os, "fingerprint": _generate(browser_os)}
    _validate(data, browser_os)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Write privately, then publish the complete file without overwriting a
    # competing first launch. Every contender reads the same winning identity.
    descriptor, temporary = tempfile.mkstemp(prefix=".fingerprint-", dir=root)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json_text(data) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        Path(temporary).unlink(missing_ok=True)
    return _read(path, browser_os)
