import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

from zepuppeteer.models import Profile
from zepuppeteer.telegram.notifications import notify_attention, notify_daily_schedule, notify_scheduler_event, warn_scheduler_pauses


class TelegramPathsTests(unittest.TestCase):
    def test_default_credentials_file_remains_at_the_repository_root(self):
        from zepuppeteer.telegram.notifications import ENV_FILE
        self.assertEqual(ENV_FILE, Path(__file__).resolve().parents[1] / ".env")


class TelegramNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_schedule_uses_configured_chat_and_preserves_readable_text(self):
        message = "Daily schedule — Thursday, 3 Dec 2026\nTimezone: UTC\nProfile: acc5\nPart 1 of 3: 08:00–08:40"
        with patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request:
            self.assertTrue(await notify_daily_schedule(message))
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["text"], message)
        self.assertEqual(payload["chat_id"], "12345")
        self.assertNotIn("parse_mode", payload)

    async def test_startup_warning_sends_the_cli_message_to_configured_telegram_chat(self):
        pauses = {self.profile.name: "VPN failed."}
        job = SimpleNamespace(profile=self.profile)
        output = io.StringIO()
        with patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request, \
                contextlib.redirect_stderr(output):
            await warn_scheduler_pauses([job, job], pauses, scheduler="auto_scheduler")
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["chat_id"], "12345")
        self.assertEqual(output.getvalue(), payload["text"] + "\n")
        self.assertEqual(payload["text"].count("Profile: acc-5 (AI-acc5)"), 1)

    async def test_startup_warning_splits_long_reports_without_losing_profiles_or_reasons(self):
        reason = "⚠️" * 3000
        pauses = {str(i): reason for i in range(2)}
        jobs = [SimpleNamespace(profile=Profile(str(i), Path("unused"))) for i in range(2)]
        output = io.StringIO()
        with patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)) as send, \
                contextlib.redirect_stderr(output):
            await warn_scheduler_pauses(jobs, pauses, scheduler="session_scheduler")
        chunks = [call.args[1] for call in send.await_args_list]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) <= 7000 for chunk in chunks))
        self.assertEqual("".join(chunks) + "\n", output.getvalue())

    async def test_startup_warning_survives_telegram_transport_failure(self):
        pauses = {self.profile.name: "VPN failed."}
        output = io.StringIO()
        with patch("zepuppeteer.telegram.notifications.urlopen", side_effect=TimeoutError("test-secret")), \
                contextlib.redirect_stderr(output):
            await warn_scheduler_pauses([SimpleNamespace(profile=self.profile)], pauses, scheduler="auto_scheduler")
        self.assertIn("VPN failed.", output.getvalue())
        self.assertIn("Telegram alert not sent", output.getvalue())
        self.assertNotIn("test-secret", output.getvalue())

    async def test_scheduler_events_include_task_profile_result_and_exact_error(self):
        for event in ("task_start", "Task_finish", "task_errors", "workflow_unfinished"):
            with self.subTest(event=event), \
                    patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request:
                self.assertTrue(await notify_scheduler_event(self.profile, "morning_colab", event,
                                                            success=False, error="Complete MFA."))
            message = json.loads(request.call_args.args[0].data)["text"]
            self.assertIn("Profile: acc-5 (AI-acc5)", message)
            self.assertIn("Task: morning_colab", message)
            self.assertIn("Success: false", message)
            self.assertIn("Error: Complete MFA.", message)
            if event == "workflow_unfinished":
                self.assertIn("Workflow could not finalize properly", message)

    async def test_scheduler_delivery_failure_is_best_effort_without_exposing_credentials(self):
        with patch("zepuppeteer.telegram.notifications.urlopen", side_effect=TimeoutError("test-secret")), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertFalse(await notify_scheduler_event(self.profile, "colab", "task_errors", error="MFA"))
        self.assertNotIn("test-secret", output.getvalue())

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-telegram-")
        self.addCleanup(temporary.cleanup)
        self.env_file = Path(temporary.name) / ".env"
        self.env_file.write_text('telegram_bot_token="test-secret"\ntelegram_chat_id="12345"\n')
        self.profile = Profile("acc-5", Path(temporary.name), browser_display_name="AI-acc5")
        env_patch = patch.dict(os.environ, {}, clear=True)
        file_patch = patch("zepuppeteer.telegram.notifications.ENV_FILE", self.env_file)
        env_patch.start()
        file_patch.start()
        self.addCleanup(env_patch.stop)
        self.addCleanup(file_patch.stop)
        # The HTTP transport is mocked; avoid depending on executor shutdown in unit tests.
        async def inline(function, *args):
            return function(*args)
        thread_patch = patch("zepuppeteer.telegram.notifications.asyncio.to_thread", side_effect=inline)
        thread_patch.start()
        self.addCleanup(thread_patch.stop)

    def successful_response(self):
        return contextlib.closing(io.StringIO('{"ok":true,"result":{"message_id":1}}'))

    async def test_alert_contains_requested_fields_and_uses_configured_bot(self):
        output = io.StringIO()
        with patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request, \
                contextlib.redirect_stdout(output):
            sent = await notify_attention(self.profile, "colab", "Runtime disconnected")
        self.assertTrue(sent)
        self.assertIn("Telegram alert accepted (message ID: 1)", output.getvalue())
        self.assertNotIn("test-secret", output.getvalue())
        args, kwargs = request.call_args
        outgoing = args[0]
        self.assertEqual(outgoing.full_url, "https://api.telegram.org/bottest-secret/sendMessage")
        self.assertEqual(outgoing.get_method(), "POST")
        payload = json.loads(outgoing.data)
        self.assertEqual(payload["chat_id"], "12345")
        for line in ("Profile: acc-5 (AI-acc5)", "Platform: colab", "Description: Runtime disconnected"):
            self.assertIn(line, payload["text"].splitlines())
        self.assertNotIn("parse_mode", payload)
        self.assertEqual(kwargs["timeout"], 10)

    async def test_environment_settings_override_dotenv(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "environment-secret", "TELEGRAM_CHAT_ID": "67890"}), \
                patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request:
            self.assertTrue(await notify_attention(self.profile, "colab", "Sign in required"))
        outgoing = request.call_args.args[0]
        self.assertIn("botenvironment-secret/", outgoing.full_url)
        self.assertEqual(json.loads(outgoing.data)["chat_id"], "67890")

    async def test_missing_configuration_skips_sending(self):
        self.env_file.unlink()
        with patch("zepuppeteer.telegram.notifications.urlopen") as request, contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(await notify_attention(self.profile, "colab", "Sign in required"))
        request.assert_not_called()

    async def test_api_failure_is_best_effort_and_does_not_log_token(self):
        failure = HTTPError("https://api.telegram.org/bottest-secret/sendMessage", 401, "Unauthorized", {}, None)
        output = io.StringIO()
        with patch("zepuppeteer.telegram.notifications.urlopen", side_effect=failure), contextlib.redirect_stderr(output):
            self.assertFalse(await notify_attention(self.profile, "colab", "Sign in required"))
        self.assertIn("HTTP 401", output.getvalue())
        self.assertNotIn("test-secret", output.getvalue())

    async def test_rejected_api_response_and_timeout_are_best_effort(self):
        with patch("zepuppeteer.telegram.notifications.urlopen", return_value=contextlib.closing(io.StringIO('{"ok":false}'))), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(await notify_attention(self.profile, "colab", "Sign in required"))
        with patch("zepuppeteer.telegram.notifications.urlopen", side_effect=TimeoutError("test-secret")), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertFalse(await notify_attention(self.profile, "colab", "Sign in required"))
        self.assertNotIn("test-secret", output.getvalue())

    async def test_long_unicode_description_fits_telegram_limit(self):
        with patch("zepuppeteer.telegram.notifications.urlopen", return_value=self.successful_response()) as request:
            self.assertTrue(await notify_attention(self.profile, "colab", "⚠️" * 5000))
        message = json.loads(request.call_args.args[0].data)["text"]
        self.assertLessEqual(len(message.encode("utf-16-le")), 4096 * 2)
        self.assertTrue(message.endswith("…"))
