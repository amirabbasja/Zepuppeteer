from pathlib import Path
import pwd
import os
import tempfile
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from scripts.install_scheduler_service import install_studio_startup_hook, main, render_service


class SchedulerServiceTests(unittest.TestCase):
    def test_service_selects_the_scheduler_command(self):
        user = pwd.getpwuid(os.getuid()).pw_name
        for scheduler in ("session_scheduler", "auto_scheduler"):
            unit = render_service(Path("/repo"), Path("/schedule.json"), user, scheduler=scheduler)
            self.assertIn(f'"zepuppeteer" "{scheduler}" "--schedule"', unit)
        with self.assertRaises(ValueError):
            render_service(Path("/repo"), Path("/schedule.json"), user, scheduler="unknown")

    def test_auto_service_and_studio_startup_hook_keep_the_selected_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".venv/bin").mkdir(parents=True)
            (root / ".venv/bin/python").touch()
            schedule = root / "auto_schedule.json"
            schedule.write_text("{}")
            output = root / "auto.service"
            user = pwd.getpwuid(os.getuid()).pw_name
            main(["--repo-dir", directory, "--schedule", str(schedule), "--scheduler", "auto_scheduler",
                  "--user", user, "--output", str(output)])
            self.assertIn('"zepuppeteer" "auto_scheduler"', output.read_text())
            (root / ".lightning_studio").mkdir()
            account = SimpleNamespace(pw_name=user, pw_uid=os.getuid(), pw_dir=directory)
            install_studio_startup_hook(root, schedule, account, "zepuppeteer-auto-scheduler.service", scheduler="auto_scheduler")
            self.assertIn("--scheduler auto_scheduler", (root / ".lightning_studio/on_start.sh").read_text())

    def test_service_captures_desktop_session_environment(self):
        environment = {"DISPLAY": ":1", "XAUTHORITY": "/home/test user/.Xauthority",
                       "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
        with patch.dict(os.environ, environment, clear=True):
            unit = render_service(Path("/repo"), Path("/schedule.json"), pwd.getpwuid(os.getuid()).pw_name)
        for key, value in environment.items():
            self.assertIn(f'Environment="{key}={value}"', unit)

    def test_service_and_boot_hook_preserve_browser_discovery_environment(self):
        environment = {"XDG_CACHE_HOME": "/shared/browser-cache",
                       "CAMOUFOX_EXECUTABLE_PATH": "/opt/camoufox/camoufox-bin"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, environment, clear=True):
            root = Path(directory)
            (root / ".lightning_studio").mkdir()
            account = SimpleNamespace(pw_name=pwd.getpwuid(os.getuid()).pw_name,
                                      pw_uid=os.getuid(), pw_dir=directory)
            unit = render_service(root, root / "schedule.json", account.pw_name, user_service=True)
            install_studio_startup_hook(root, root / "schedule.json", account, "scheduler.service")
            hook = (root / ".lightning_studio/on_start.sh").read_text()
        for key, value in environment.items():
            self.assertIn(f'Environment="{key}={value}"', unit)
            self.assertIn(f'{key}={value}', hook)

    def test_boot_service_uses_persistent_state_and_restarts_without_a_terminal(self):
        unit = render_service(Path("/repo with spaces"), Path("/repo with spaces/schedule.json"),
                              pwd.getpwuid(os.getuid()).pw_name)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("KillSignal=SIGINT", unit)
        self.assertIn('"--no-install" "--no-trace"', unit)
        self.assertNotIn("--state-db", unit)
        self.assertIn("WorkingDirectory=/repo with spaces", unit)
        self.assertIn('ExecStart="/repo with spaces/.venv/bin/python"', unit)

    def test_control_characters_in_paths_are_rejected(self):
        with self.assertRaises(ValueError):
            render_service(Path("/repo\n[Service]"), Path("/schedule.json"), pwd.getpwuid(os.getuid()).pw_name)

    def test_user_service_install_includes_lingering_and_boot_enablement(self):
        self.enterContext(patch.dict(os.environ, {"DISPLAY": ":7"}))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".venv/bin").mkdir(parents=True)
            (root / ".venv/bin/python").touch()
            schedule = root / "schedule.json"
            schedule.write_text("{}")
            studio = root / ".lightning_studio"
            studio.mkdir()
            original = "#!/bin/bash\nprintf '%s\\n' 'existing startup action'\n"
            hook = studio / "on_start.sh"
            hook.write_text(original)
            account = SimpleNamespace(pw_name="test-user", pw_uid=os.getuid(), pw_dir=directory)
            original_exists = Path.exists
            with patch("scripts.install_scheduler_service.pwd.getpwnam", return_value=account), \
                    patch("scripts.install_scheduler_service.shutil.which", return_value="/usr/bin/tool"), \
                    patch("scripts.install_scheduler_service.subprocess.run") as run, \
                    patch.object(Path, "exists", autospec=True, side_effect=lambda path:
                        path == Path(f"/run/user/{os.getuid()}/bus") or original_exists(path)):
                main(["--repo-dir", str(root), "--schedule", str(schedule), "--user", "test-user",
                      "--user-service", "--install"])
            self.assertEqual(run.call_args_list[:2], [
                call([str(root / ".venv/bin/python"), "-m", "zepuppeteer", "install"], cwd=root, check=True),
                call(["loginctl", "--no-ask-password", "enable-linger", "test-user"], check=True),
            ])
            controls = [item.args[0] for item in run.call_args_list[2:]]
            self.assertEqual(controls, [["systemctl", "--user", action, *tail] for action, tail in (
                ("daemon-reload", []), ("enable", ["zepuppeteer-session-scheduler.service"]),
                ("restart", ["zepuppeteer-session-scheduler.service"]))])
            unit = (root / ".config/systemd/user/zepuppeteer-session-scheduler.service").read_text()
            self.assertNotIn("User=", unit)
            self.assertIn("WantedBy=default.target", unit)
            configured = hook.read_text()
            self.assertIn("env DISPLAY=:7", configured)
            self.assertIn('Environment="DISPLAY=:7"', unit)
            self.assertIn(original.split("\n", 1)[1], configured)
            self.assertIn("default.target.wants", configured)
            self.assertIn("--user-service --install", configured)
            self.assertEqual((studio / "on_start.sh.before-zepuppeteer").read_text(), original)
            install_studio_startup_hook(root, schedule, account, "zepuppeteer-session-scheduler.service")
            self.assertEqual(hook.read_text(), configured)
            self.assertEqual(configured.count("# BEGIN Zepuppeteer scheduler"), 1)
            subprocess.run(["bash", "-n", str(hook)], check=True)

    def test_system_install_initializes_as_service_user_and_stops_if_database_setup_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".venv/bin").mkdir(parents=True)
            python = root / ".venv/bin/python"
            python.touch()
            schedule = root / "schedule.json"
            schedule.write_text("{}")
            account = SimpleNamespace(pw_name="scheduler", pw_uid=1234, pw_gid=1235)
            with patch("scripts.install_scheduler_service.os.geteuid", return_value=0), \
                    patch("scripts.install_scheduler_service.pwd.getpwnam", return_value=account), \
                    patch("scripts.install_scheduler_service.os.getgrouplist", return_value=[1235, 45]), \
                    patch("scripts.install_scheduler_service.shutil.which", return_value="/usr/bin/systemctl"), \
                    patch("scripts.install_scheduler_service.subprocess.run", side_effect=subprocess.CalledProcessError(1, "install")) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    main(["--repo-dir", str(root), "--schedule", str(schedule), "--user", "scheduler", "--install"])
            run.assert_called_once_with([str(python), "-m", "zepuppeteer", "install"], cwd=root, check=True,
                                        user=1234, group=1235, extra_groups=[1235, 45])
