import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
import signal
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.models import Profile, Step, TaskResult, Workflow
from zepuppeteer.schedule_config import Recurrence, ScheduledJob
from zepuppeteer.schedule_worker import execute_scheduled_job, job_payload, run_payload
from zepuppeteer.scheduler import ScheduleStore


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class ScheduleWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = Profile("one", self.root / "one/camoufox", settings={"execution": {"require_vpn": False}})
        self.workflow = Workflow("check", (Step("work", "vpnCheck"),))
        self.job = ScheduledJob("schedule.json", self.profile, "main", "check",
                                Recurrence("interval", ZoneInfo("UTC"), every_hours=1), self.workflow)
        self.state = self.enterContext(ScheduleStore(self.root / "state.sqlite"))
        self.state.sync(self.job, NOW)
        self.state.start(self.job, NOW)
        self.args = SimpleNamespace(executable="/browser", no_install=True, no_trace=True,
                                    artifacts_dir=str(self.root / "artifacts"))
        self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        async def direct_task(task, ctx):
            return await task(ctx)
        self.enterContext(patch("zepuppeteer.browser_safety.run_guarded_task", side_effect=direct_task))

    async def test_desktop_closes_after_browser_and_vpn(self):
        events = []

        @asynccontextmanager
        async def desktop(profile):
            events.append("desktop-start")
            try:
                yield
            finally:
                events.append("desktop-stop")

        @asynccontextmanager
        async def network(*args, **kwargs):
            events.append("vpn-start")
            try:
                yield "/browser", None
            finally:
                events.append("vpn-stop")

        async def launch(*args, **kwargs):
            events.append("browser-start")
            return SimpleNamespace(close=AsyncMock(side_effect=lambda: events.append("browser-stop")), pages=[])

        async def work(ctx):
            events.append("work")
            return TaskResult()

        payload = json.loads(json.dumps(job_payload(self.job, self.state, self.args), default=str))
        with patch("zepuppeteer.schedule_worker.profile_desktop", desktop), \
                patch("zepuppeteer.schedule_worker.resolve_tasks", return_value={"vpnCheck": work}), \
                patch("zepuppeteer.cli._browser_session", AsyncMock(return_value=(None, "/browser"))), \
                patch("zepuppeteer.runner.profile_network", network), \
                patch("zepuppeteer.runner.launch_context", side_effect=launch):
            result = await run_payload(payload)
        self.assertEqual(result["status"], "success")
        self.assertEqual(events, ["desktop-start", "vpn-start", "browser-start", "work",
                                  "browser-stop", "vpn-stop", "desktop-stop"])

    async def test_real_worker_reuses_completed_checkpoint_without_starting_desktop(self):
        run_id = self.state.entry(self.job)["run_id"]
        self.state.begin_run(run_id, self.workflow, [self.profile], self.root / "artifacts")
        self.state.finish_step(run_id, "one", "work", "success")
        self.state.finish_profile(run_id, "one", "success")
        self.state.finish_run(run_id, "success")
        environment = os.environ.copy()
        result = await asyncio.wait_for(execute_scheduled_job(self.job, self.state, self.args), 10)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.run_id, run_id)
        self.assertEqual(os.environ, environment)
        self.assertFalse((self.root / "one/.desktop-session.json").exists())
        self.assertFalse((self.root / "one/desktop.log").exists())

    async def test_missing_required_vpn_pauses_before_desktop_or_task_launch(self):
        payload = json.loads(json.dumps(job_payload(self.job, self.state, self.args), default=str))
        payload["profile"]["settings"]["execution"] = {"require_vpn": True}
        work = AsyncMock(return_value=TaskResult())
        with patch("zepuppeteer.schedule_worker.resolve_tasks", return_value={"vpnCheck": work}), \
                patch("zepuppeteer.schedule_worker.profile_desktop") as desktop:
            result = await run_payload(payload)
        self.assertEqual(result["status"], "failed")
        self.assertIn("require a configured VPN", self.state.sign_in_reason("one"))
        desktop.assert_not_called()
        work.assert_not_awaited()

    async def test_parent_eof_cancels_worker_and_finishes_cleanup(self):
        result = self.root / "result.json"
        opened, closed = self.root / "opened", self.root / "closed"
        source = '''
import asyncio
from pathlib import Path
import sys
from zepuppeteer import schedule_worker as worker
async def run(payload):
    Path(sys.argv[2]).touch()
    try:
        await asyncio.Event().wait()
    finally:
        Path(sys.argv[3]).touch()
worker.run_payload = run
asyncio.run(worker._main(Path(sys.argv[1])))
'''
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", source, str(result), str(opened), str(closed),
                                                       stdin=asyncio.subprocess.PIPE)
        try:
            process.stdin.write(b"{}\n")
            await process.stdin.drain()
            async def ready():
                while not opened.exists():
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(ready(), 5)
            process.stdin.close()
            await process.stdin.wait_closed()
            async def exited():
                while process.returncode is None:
                    await asyncio.sleep(0.01)
                return await process.wait()
            await asyncio.wait_for(exited(), 5)
            self.assertTrue(closed.exists())
            self.assertEqual(json.loads(result.read_text()), {"cancelled": True})
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def test_cancellation_signals_worker_and_waits_for_its_exit(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(pid=999999, returncode=None, stdin=Mock())
        process.stdin.drain = AsyncMock()

        async def wait():
            started.set()
            await stopped.wait()
            return process.returncode

        def stop(signum):
            process.returncode = -signum
            stopped.set()

        process.wait = AsyncMock(side_effect=wait)
        process.send_signal = Mock(side_effect=stop)
        with patch("zepuppeteer.schedule_worker.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            task = asyncio.create_task(execute_scheduled_job(self.job, self.state, self.args))
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        process.send_signal.assert_called_once_with(signal.SIGINT)
        process.stdin.close.assert_called_once()
        self.assertTrue(stopped.is_set())
