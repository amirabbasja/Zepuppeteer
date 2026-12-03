"""Render or install a boot-enabled systemd service for one scheduler configuration."""

import argparse
import os
from pathlib import Path
import pwd
import re
import shutil
import shlex
import subprocess
import time


DESKTOP_VARIABLES = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
SERVICE_VARIABLES = (*DESKTOP_VARIABLES, "XDG_CACHE_HOME", "CAMOUFOX_EXECUTABLE_PATH")


def _quote(value: str | Path) -> str:
    text = str(value)
    if "\n" in text or "\r" in text or "\0" in text:
        raise ValueError("Service paths and names must not contain control characters.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def render_service(repo: Path, schedule: Path, user: str, *, user_service=False, scheduler="session_scheduler") -> str:
    if scheduler not in ("session_scheduler", "auto_scheduler"):
        raise ValueError("scheduler must be session_scheduler or auto_scheduler.")
    account = pwd.getpwnam(user)
    command = [repo / ".venv/bin/python", "-m", "zepuppeteer", scheduler, "--schedule", schedule,
               "--no-install", "--no-trace"]
    user_line = "" if user_service else f"User={account.pw_name}\n"
    network = "" if user_service else "Wants=network-online.target\nAfter=network-online.target\n"
    target = "default.target" if user_service else "multi-user.target"
    desktop_environment = "".join(
        f"Environment={_quote(f'{key}={os.environ[key]}')}\n"
        for key in SERVICE_VARIABLES
        if os.environ.get(key)
    )
    return f"""# Managed by Zepuppeteer scripts/install_scheduler_service.py
[Unit]
Description=Zepuppeteer {scheduler}
{network}StartLimitIntervalSec=0

[Service]
Type=simple
{user_line}WorkingDirectory={str(repo).replace("%", "%%")}
Environment=PYTHONUNBUFFERED=1
{desktop_environment}ExecStart={" ".join(_quote(part) for part in command)}
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=45
KillMode=control-group

[Install]
WantedBy={target}
"""


def install_studio_startup_hook(repo: Path, schedule: Path, account, name: str, *, scheduler="session_scheduler") -> None:
    """Restore the user service on Studio boots that rebuild system-owned files."""
    hook = Path(account.pw_dir) / ".lightning_studio/on_start.sh"
    if not hook.parent.is_dir():
        return
    original = hook.read_text(encoding="utf-8") if hook.exists() else "#!/bin/bash\n"
    begin = f"# BEGIN Zepuppeteer scheduler {name}"
    end = f"# END Zepuppeteer scheduler {name}"
    environment = [f"{key}={os.environ[key]}" for key in SERVICE_VARIABLES if os.environ.get(key)]
    command = shlex.join(["env", *environment, str(repo / ".venv/bin/python"), str(repo / "scripts/install_scheduler_service.py"),
                          "--repo-dir", str(repo), "--schedule", str(schedule), "--user", account.pw_name,
                          "--name", name, "--scheduler", scheduler, "--user-service", "--install", "--start-only"])
    enabled_link = Path(account.pw_dir) / ".config/systemd/user/default.target.wants" / name
    block = (f"{begin}\n"
             f"if [ -L {shlex.quote(str(enabled_link))} ]; then\n"
             f'    if [ "$(id -u)" = "{account.pw_uid}" ]; then\n'
             f"        {command}\n"
             '    elif [ "$(id -u)" = "0" ]; then\n'
             f"        /usr/sbin/runuser -u {shlex.quote(account.pw_name)} -- {command}\n"
             "    else\n"
             "        printf '%s\\n' 'Zepuppeteer startup needs the installed service account.' >&2\n"
             f"    fi\nfi\n{end}\n")
    if begin in original:
        pattern = re.escape(begin) + r"\n.*?" + re.escape(end) + r"\n?"
        updated = re.sub(pattern, lambda _: block, original, flags=re.DOTALL)
    elif original.startswith("#!"):
        first, separator, rest = original.partition("\n")
        updated = first + "\n" + block + rest
    else:
        updated = block + original
    if updated != original:
        backup = hook.with_name("on_start.sh.before-zepuppeteer")
        if hook.exists() and not backup.exists():
            shutil.copy2(hook, backup)
        staged = hook.with_name("on_start.sh.zepuppeteer.tmp")
        staged.write_text(updated, encoding="utf-8")
        staged.chmod(hook.stat().st_mode & 0o777 if hook.exists() else 0o755)
        staged.replace(hook)
    print(f"Studio startup hook configured: {hook}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--scheduler", choices=["session_scheduler", "auto_scheduler"], default="session_scheduler")
    parser.add_argument("--repo-dir", type=Path, default=Path(__file__).resolve().parent.parent)
    default_user = ((os.environ.get("SUDO_USER") if os.geteuid() == 0 else None)
                    or pwd.getpwuid(os.getuid()).pw_name)
    parser.add_argument("--user", default=default_user)
    parser.add_argument("--name", help="Service filename (default: zepuppeteer-<scheduler>.service)")
    parser.add_argument("--output", type=Path, help="Write the rendered unit to this file instead of stdout")
    parser.add_argument("--user-service", action="store_true", help="Install a user service with boot-time lingering")
    parser.add_argument("--install", action="store_true", help="Initialize the app database, enable at boot, and start the service")
    parser.add_argument("--start-only", action="store_true", help="Start the service without restarting an active one")
    args = parser.parse_args(argv)
    args.name = args.name or f"zepuppeteer-{args.scheduler.replace('_', '-')}.service"
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.service", args.name):
        parser.error("--name must be a simple .service filename.")
    repo, schedule = args.repo_dir.expanduser().resolve(), args.schedule.expanduser().resolve()
    if not schedule.is_file() or not (repo / ".venv/bin/python").is_file():
        parser.error("The schedule and repository .venv/bin/python must exist.")
    if args.install and not args.user_service and os.geteuid() != 0:
        parser.error("Installation needs root; run this command with sudo and --user YOUR_USERNAME.")
    if args.install and args.user_service and pwd.getpwnam(args.user).pw_uid != os.getuid():
        parser.error("Run --user-service as the account that will own the scheduler.")
    unit = render_service(repo, schedule, args.user, user_service=args.user_service, scheduler=args.scheduler)
    if args.output:
        args.output.write_text(unit, encoding="utf-8")
    elif not args.install:
        print(unit, end="")
    if args.install:
        if shutil.which("systemctl") is None or (args.user_service and shutil.which("loginctl") is None):
            parser.error("This installer requires Linux with systemd (systemctl and loginctl).")
        account = pwd.getpwnam(args.user)
        # Initialize as the service user so SQLite and its journals stay writable
        # after a system-wide install performed through sudo.
        identity = {}
        if os.geteuid() != account.pw_uid:
            identity = dict(user=account.pw_uid, group=account.pw_gid,
                            extra_groups=os.getgrouplist(account.pw_name, account.pw_gid))
        subprocess.run([str(repo / ".venv/bin/python"), "-m", "zepuppeteer", "install"], cwd=repo, check=True, **identity)
        env = dict(os.environ)
        control = ["systemctl"]
        if args.user_service:
            subprocess.run(["loginctl", "--no-ask-password", "enable-linger", args.user], check=True)
            runtime = Path(f"/run/user/{os.getuid()}")
            for _ in range(100):
                if (runtime / "bus").exists():
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("The boot-time user service manager did not become ready.")
            env.update(XDG_RUNTIME_DIR=str(runtime), DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
            target = Path(pwd.getpwnam(args.user).pw_dir) / ".config/systemd/user" / args.name
            control.append("--user")
        else:
            target = Path("/etc/systemd/system") / args.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(unit, encoding="utf-8")
        target.chmod(0o644)
        subprocess.run([*control, "daemon-reload"], check=True, env=env)
        subprocess.run([*control, "enable", args.name], check=True, env=env)
        subprocess.run([*control, "start" if args.start_only else "restart", args.name], check=True, env=env)
        if args.user_service:
            install_studio_startup_hook(repo, schedule, pwd.getpwnam(args.user), args.name, scheduler=args.scheduler)
        print(f"Installed and enabled {args.name}; schedule: {schedule}")


if __name__ == "__main__":
    main()
