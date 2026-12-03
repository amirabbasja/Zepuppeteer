"""Install an independent user service for the outbound scheduler agent."""

import argparse
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.install_scheduler_service import _quote
from zepuppeteer.telegram.agent import load_config, service_environment


def render_service(repo, config):
    command = [repo / ".venv/bin/python", "-m", "zepuppeteer", "agent", "--config", config]
    return f"""# Managed by Zepuppeteer scripts/install_agent_service.py
[Unit]
Description=Zepuppeteer Cloudflare scheduler agent
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={str(repo).replace('%', '%%')}
Environment=PYTHONUNBUFFERED=1
UMask=0077
ExecStart={' '.join(_quote(part) for part in command)}
Restart=always
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=15
KillMode=control-group

[Install]
WantedBy=default.target
"""


def install_startup_hook(repo, config, account, name):
    hook = Path(account.pw_dir) / ".lightning_studio/on_start.sh"
    if not hook.parent.is_dir():
        return
    original = hook.read_text() if hook.exists() else "#!/bin/bash\n"
    begin, end = f"# BEGIN Zepuppeteer agent {name}", f"# END Zepuppeteer agent {name}"
    command = shlex.join([str(repo / ".venv/bin/python"), str(repo / "scripts/install_agent_service.py"),
        "--repo-dir", str(repo), "--config", str(config), "--name", name, "--install", "--start-only"])
    link = Path(account.pw_dir) / ".config/systemd/user/default.target.wants" / name
    block = (f"{begin}\nif [ -L {shlex.quote(str(link))} ]; then\n"
             f'    if [ "$(id -u)" = "{account.pw_uid}" ]; then\n        {command}\n'
             f'    elif [ "$(id -u)" = "0" ]; then\n        /usr/sbin/runuser -u {shlex.quote(account.pw_name)} -- {command}\n'
             f"    fi\nfi\n{end}\n")
    if begin in original:
        updated = re.sub(re.escape(begin) + r"\n.*?" + re.escape(end) + r"\n?", lambda _: block, original, flags=re.DOTALL)
    elif original.startswith("#!"):
        first, _, rest = original.partition("\n")
        updated = first + "\n" + block + rest
    else:
        updated = block + original
    if updated != original:
        backup = hook.with_name("on_start.sh.before-zepuppeteer-agent")
        if hook.exists() and not backup.exists():
            shutil.copy2(hook, backup)
        staged = hook.with_name("on_start.sh.agent.tmp")
        staged.write_text(updated)
        staged.chmod(hook.stat().st_mode & 0o777 if hook.exists() else 0o755)
        staged.replace(hook)
    print("Studio startup hook configured for the scheduler agent.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=ROOT / "data/telegram-agent.json")
    parser.add_argument("--name", default="zepuppeteer-agent.service")
    parser.add_argument("--install", action="store_true", help="Install, enable at boot, and start the independent agent service")
    parser.add_argument("--start-only", action="store_true", help="Start without restarting an already-running agent")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.service", args.name):
        parser.error("Use a simple .service name.")
    repo, config = args.repo_dir.expanduser().resolve(), args.config.expanduser().resolve()
    if not (repo / ".venv/bin/python").is_file():
        parser.error("Install the repository Python environment first.")
    load_config(config)
    unit = render_service(repo, config)
    if not args.install:
        print(unit, end="")
        return
    if os.geteuid() == 0:
        parser.error("Run the agent installer as the user who owns the scheduler services.")
    if not shutil.which("systemctl") or not shutil.which("loginctl"):
        parser.error("Agent service installation requires Linux systemd and loginctl.")
    account = pwd.getpwuid(os.getuid())
    subprocess.run(["loginctl", "--no-ask-password", "enable-linger", account.pw_name], check=True)
    bus = Path(f"/run/user/{account.pw_uid}/bus")
    for _ in range(100):
        if bus.exists():
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("The user service manager did not become ready.")
    target = Path(account.pw_dir) / ".config/systemd/user" / args.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not target.with_suffix(".service.before-agent").exists():
        shutil.copy2(target, target.with_suffix(".service.before-agent"))
    target.write_text(unit)
    target.chmod(0o644)
    environment = service_environment()
    for arguments in (["daemon-reload"], ["enable", args.name], ["start" if args.start_only else "restart", args.name]):
        subprocess.run(["systemctl", "--user", *arguments], env=environment, check=True)
    install_startup_hook(repo, config, account, args.name)
    print(f"Installed {args.name}. Scheduler services were not restarted by this installation.")


if __name__ == "__main__":
    main()
