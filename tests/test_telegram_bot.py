import asyncio
from contextlib import redirect_stderr
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from zepuppeteer.models import Profile, Step, Workflow
from zepuppeteer.schedule_config import Recurrence, ScheduledJob
from zepuppeteer.scheduler import ScheduleStore
from zepuppeteer.telegram.bot import command_reply, message_chunks, poll_commands, telegram_scheduler_bot, _fetch_updates


NOW = datetime(2026, 11, 27, 10, tzinfo=timezone.utc)


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = ScheduleStore(self.root / "state.sqlite")
        self.addCleanup(self.state.connection.close)
        self.jobs = [ScheduledJob("schedule.json", Profile(name, self.root / name), "standard", "notebook",
                                 Recurrence("interval", ZoneInfo("UTC"), every_hours=6),
                                 Workflow("scheduled", (Step("open", "kaggle.open_notebook", {"secret": "DO-NOT-SEND"}),)))
                     for name in ("account one", "account-2")]
        for job in self.jobs:
            self.state.sync(job, NOW)

    def reply(self, command):
        return command_reply(command, self.jobs, self.state, now=NOW)

    def test_commands_filter_profiles_and_omit_secrets(self):
        reply = self.reply("/schedules@my_bot account one")
        self.assertIn("account one / notebook", reply)
        self.assertIn("Every 6 hours", reply)
        self.assertNotIn("account-2", reply)
        self.assertNotIn("DO-NOT-SEND", reply)
        self.assertIn("/upcoming", self.reply("/start"))
        self.assertIn("Unknown command", self.reply("/delete"))
        self.assertIn("No scheduled tasks", self.reply("/status nonexistent"))
        self.assertIsNone(self.reply("hello"))
        self.assertIsNone(self.reply(None))

    def test_active_schedules_lists_and_filters_without_changing_state(self):
        before = self.state.path.read_bytes()
        reply = self.reply("/active_schedules")
        self.assertIn("account one / notebook", reply)
        self.assertIn("account-2 / notebook", reply)
        self.assertIn("Timezone: UTC", reply)
        self.assertIn("Every 6 hours", reply)
        self.assertNotIn('"every_hours"', reply)
        filtered = self.reply("/active_schedules@my_bot account one")
        self.assertIn("account one / notebook", filtered)
        self.assertNotIn("account-2", filtered)
        self.assertNotIn("DO-NOT-SEND", reply)
        self.assertEqual(reply, self.reply("/schedules"))
        self.assertIn("/active_schedules", self.reply("/help"))
        self.assertIn("No scheduled tasks", self.reply("/active_schedules missing"))
        self.assertEqual(before, self.state.path.read_bytes())

    async def test_active_schedules_reads_saved_definitions_after_scheduler_stops(self):
        with patch("zepuppeteer.telegram.bot._telegram_credentials", return_value=("token", "123")), \
                patch("zepuppeteer.telegram.bot._listener", new_callable=AsyncMock):
            async with telegram_scheduler_bot(self.jobs, self.state):
                pass
        with ScheduleStore(self.state.path) as reopened:
            before = self.state.path.read_bytes()
            reply = command_reply("/active_schedules account one", [], reopened, now=NOW)
            self.assertIn("Scheduler is offline", reply)
            self.assertIn("account one / notebook", reply)
            self.assertIn("Every 6 hours", reply)
            self.assertIn("Next: 27 Nov 2026, 10:00 UTC", reply)
            self.assertNotIn("account-2", reply)
            self.assertNotIn("DO-NOT-SEND", reply)
            self.assertEqual(before, self.state.path.read_bytes())

    def test_history_running_upcoming_and_suspension_do_not_mutate_state(self):
        job = self.jobs[0]
        self.assertIn("No completed", self.reply("/history"))
        self.state.start(job, NOW)
        self.assertIn("RUNNING since", self.reply("/status account one"))
        self.assertIn("finalized on completion", self.reply("/upcoming account one"))
        self.state.finish(job, NOW, "failed", error="Complete MFA.")
        self.state.suspend(job, "Complete MFA.")
        before = self.state.path.read_bytes()
        history = self.reply("/history account one")
        self.assertIn("failed", history)
        self.assertIn("Complete MFA.", history)
        self.assertIn("2026-11-27", history)
        upcoming = self.reply("/upcoming")
        self.assertIn("SUSPENDED until scheduler restart", upcoming)
        self.assertIn("account-2 / notebook: due", upcoming)
        self.assertEqual(before, self.state.path.read_bytes())

    def test_history_survives_restart_and_incomplete_attempt_is_interrupted(self):
        self.state.start(self.jobs[0], NOW)
        self.state.finish(self.jobs[0], NOW, "success")
        self.state.start(self.jobs[1], NOW)
        with ScheduleStore(self.state.path) as reopened:
            reopened.recover()
            history = command_reply("/history", self.jobs, reopened, now=NOW)
        self.assertIn("success", history)
        self.assertIn("interrupted", history)

    def test_long_replies_are_split_without_losing_unicode(self):
        text = "task ⚠️ " * 2000
        chunks = list(message_chunks(text))
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) <= 7000 for chunk in chunks))

    async def test_only_configured_chat_receives_replies_and_offset_is_persisted(self):
        updates = [
            {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/active_schedules"}},
            {"update_id": 2, "message": {"chat": {"id": 123}, "text": "/active_schedules"}},
        ]
        async def inline(function, *args):
            return function(*args)
        with patch("zepuppeteer.telegram.bot.asyncio.to_thread", side_effect=inline), \
                patch("zepuppeteer.telegram.bot.asyncio.sleep", new_callable=AsyncMock), \
                patch("zepuppeteer.telegram.bot._fetch_updates", side_effect=[updates, asyncio.CancelledError]) as fetch, \
                patch("zepuppeteer.telegram.bot._send_telegram") as send:
            with self.assertRaises(asyncio.CancelledError):
                await poll_commands(self.jobs, self.state, "secret-token", "123")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[:2], ("secret-token", "123"))
            self.assertIn("Configured schedules", send.call_args.args[2])
            self.assertEqual(fetch.call_args.args[1], 3)
        with patch("zepuppeteer.telegram.bot.asyncio.to_thread", side_effect=asyncio.CancelledError) as thread:
            with self.assertRaises(asyncio.CancelledError):
                await poll_commands(self.jobs, self.state, "secret-token", "123")
            self.assertEqual(thread.call_args.args[2], 3)

    async def test_transport_failure_is_redacted_and_polling_recovers(self):
        async def inline(function, *args):
            return function(*args)
        with patch("zepuppeteer.telegram.bot.asyncio.to_thread", side_effect=inline), \
                patch("zepuppeteer.telegram.bot.asyncio.sleep", new_callable=AsyncMock), \
                patch("zepuppeteer.telegram.bot._fetch_updates", side_effect=[RuntimeError("secret-token"), asyncio.CancelledError]), \
                redirect_stderr(io.StringIO()) as output:
            with self.assertRaises(asyncio.CancelledError):
                await poll_commands(self.jobs, self.state, "secret-token", "123")
        self.assertIn("retrying", output.getvalue())
        self.assertNotIn("secret-token", output.getvalue())

    async def test_listener_context_cancels_worker_and_once_mode_does_not_read_credentials(self):
        entered, closed = asyncio.Event(), asyncio.Event()
        async def worker(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        with patch("zepuppeteer.telegram.bot._telegram_credentials", return_value=("token", "123")), \
                patch("zepuppeteer.telegram.bot.poll_commands", side_effect=worker):
            async with telegram_scheduler_bot(self.jobs, self.state):
                await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(closed.is_set())
        with patch("zepuppeteer.telegram.bot._telegram_credentials") as credentials:
            async with telegram_scheduler_bot(self.jobs, self.state, enabled=False):
                pass
            credentials.assert_not_called()

    async def test_cloudflare_installation_does_not_start_a_competing_local_listener(self):
        with patch("zepuppeteer.telegram.bot._telegram_credentials", return_value=("token", "123")), \
                patch("zepuppeteer.telegram.bot.cloudflare_url", return_value="https://bot.example"), \
                patch("zepuppeteer.telegram.bot._listener", new_callable=AsyncMock) as listener:
            async with telegram_scheduler_bot(self.jobs, self.state):
                pass
            listener.assert_not_called()
            with self.assertRaisesRegex(ValueError, "hosted on Cloudflare"):
                async with telegram_scheduler_bot(self.jobs, self.state, required=True):
                    pass

    def test_get_updates_uses_offset_and_message_filter(self):
        response = io.StringIO('{"ok":true,"result":[]}')
        with patch("zepuppeteer.telegram.bot.urlopen", return_value=response) as request:
            self.assertEqual(_fetch_updates("token", 12), [])
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["offset"], 12)
        self.assertEqual(payload["allowed_updates"], ["message"])
