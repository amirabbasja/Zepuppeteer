"""Cloudflare installation and the local record of an active remote bot."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from ..state import default_state_db


def _record_path():
    return default_state_db().parent / "telegram-cloudflare.json"


def cloudflare_url(token):
    try:
        record = json.loads(_record_path().read_text())
        if record.get("bot") == hashlib.sha256(token.encode()).hexdigest():
            return record.get("url")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def record_cloudflare_bot(token, url):
    path = _record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"bot": hashlib.sha256(token.encode()).hexdigest(), "url": url}) + "\n")
    temporary.replace(path)


def install_cloudflare_bot():
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts/cloudflare_telegram.py"
    if not script.is_file():
        raise RuntimeError("Cloudflare bot installation needs a source checkout. "
                           "Run install without --cloudflare-bot to initialize only the application database.")
    result = subprocess.run([sys.executable, str(script), "install"], cwd=root)
    if result.returncode:
        raise RuntimeError("Cloudflare bot setup did not finish. Resolve the setup message above and rerun install --cloudflare-bot; "
                           "the application database has been preserved.")
