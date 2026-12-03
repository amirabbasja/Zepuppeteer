"""Deployment checks must pass before switching the Telegram webhook."""

from contextlib import redirect_stdout
import io
import base64
import json
import sys
import tempfile
from types import SimpleNamespace
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import URLError

from scripts import cloudflare_telegram as setup
from zepuppeteer.telegram import cloudflare


class CloudflareTelegramTests(unittest.TestCase):
    def test_account_encoder_uses_the_exact_profile_scheme_trailing_delimiter(self):
        with patch.object(sys, "argv", ["setup", "encode-account", "--profile", "acc5", "--scheme", "daily_colab"]), \
                patch.object(setup, "credentials", side_effect=AssertionError("No credentials needed")), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.main(), 0)
        self.assertEqual(base64.b64decode(output.getvalue().strip()).decode(), "acc5::daily_colab::")

    def test_trainer_configuration_preserves_private_keys_and_survives_prepare(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secrets.json"
            path.write_text(json.dumps({"TELEGRAM_BOT_TOKEN": "999:PRIVATE", "TELEGRAM_BOT_USERNAME": "receiver_bot",
                                        "TELEGRAM_WEBHOOK_SECRET": "webhook", "FLEET_ADMIN_KEY": "admin"}))
            with patch.object(setup, "SECRETS_FILE", path), \
                    patch.object(sys, "argv", ["setup", "configure-trainers", "--bot-username", "@TrainerBot", "--bot-id", "42"]), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.main(), 0)
                configured = json.loads(path.read_text())
                with patch.object(setup, "api", return_value={"username": "receiver_bot"}):
                    setup.prepare("999:PRIVATE", "123")
            after = json.loads(path.read_text())
            self.assertEqual(configured["TRAINER_BOT_USERNAMES"], "trainerbot")
            self.assertEqual(after["TRAINER_BOT_IDS"], "42")
            self.assertEqual(after["TRAINER_BOT_USERNAMES"], "trainerbot")
            self.assertEqual(after["FLEET_ADMIN_KEY"], "admin")
            self.assertEqual(after["TELEGRAM_WEBHOOK_SECRET"], "webhook")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("PRIVATE", output.getvalue())

    def test_activation_does_not_switch_telegram_when_worker_verification_fails(self):
        with patch.object(setup, "verify", side_effect=RuntimeError("Worker health check failed.")), \
                patch.object(setup, "api") as api:
            with self.assertRaises(RuntimeError):
                setup.activate("private-token", "123", "https://bot.example")
        api.assert_not_called()

    def test_activation_retains_pending_updates_and_never_uploads_the_bot_token(self):
        calls = []

        def api(token, method, payload=None):
            calls.append((method, payload))
            if method == "getWebhookInfo":
                return {"url": "https://bot.example/telegram"}
            if method == "sendMessage":
                return {"message_id": 42}
            return True

        with tempfile.TemporaryDirectory() as directory:
            secrets_file = Path(directory) / ".secrets.json"
            secrets_file.write_text(json.dumps({"TELEGRAM_WEBHOOK_SECRET": "a" * 64}))
            with patch.object(setup, "SECRETS_FILE", secrets_file), \
                    patch.object(setup, "verify"), patch.object(setup, "api", side_effect=api), \
                    patch.object(setup, "record_cloudflare_bot"), \
                    redirect_stdout(io.StringIO()):
                setup.activate("private-token", "123", "https://bot.example")
        self.assertEqual(calls[0], ("setWebhook", {
            "url": "https://bot.example/telegram", "secret_token": "a" * 64,
            "allowed_updates": ["message"], "drop_pending_updates": False,
        }))
        self.assertNotIn("private-token", json.dumps(calls))
        self.assertEqual([method for method, _ in calls],
                         ["setWebhook", "getWebhookInfo", "setMyCommands", "sendMessage"])

    def test_preparing_secrets_preserves_webhook_key_and_restricts_file_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            secrets_file = Path(directory) / ".secrets.json"
            with patch.object(setup, "SECRETS_FILE", secrets_file), \
                    patch.object(setup, "api", return_value={"username": "test_bot"}), \
                    redirect_stdout(io.StringIO()) as output:
                setup.prepare("private-token", "123")
                first = json.loads(secrets_file.read_text())
                setup.prepare("private-token", "123")
            self.assertEqual(first, json.loads(secrets_file.read_text()))
            self.assertEqual(secrets_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(first["TELEGRAM_BOT_TOKEN"], "private-token")
            self.assertNotIn("private-token", output.getvalue())
            self.assertNotIn(first["TELEGRAM_WEBHOOK_SECRET"], output.getvalue())

    def test_transport_errors_never_expose_tokens_in_the_request_url(self):
        with patch.object(setup, "urlopen", side_effect=URLError("https://api.telegram.org/botPRIVATE/getMe")):
            with self.assertRaises(RuntimeError) as error:
                setup.api("PRIVATE", "getMe")
        self.assertNotIn("PRIVATE", str(error.exception))

    def test_only_https_root_urls_are_accepted(self):
        self.assertEqual(setup.base_url("https://bot.example/"), "https://bot.example")
        for url in ("http://bot.example", "https://user:pass@bot.example", "https://bot.example/path",
                    "https://bot.example?secret=value", "https://bot.example/#fragment", "https://bot.example:8443"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                setup.base_url(url)

    def test_install_reuses_a_healthy_bot_without_deploying_or_sending_messages(self):
        url = "https://zepuppeteer-telegram.account.workers.dev"
        with patch.object(setup, "api", return_value={"url": url + "/telegram"}) as api, \
                patch.object(setup, "healthy", return_value=True), \
                patch.object(setup, "run_tool") as tools, patch.object(setup, "prepare") as prepare, \
                patch.object(setup, "activate") as activate, \
                patch.object(setup, "record_cloudflare_bot") as record, redirect_stdout(io.StringIO()):
            setup.install_bot("private-token", "123")
        api.assert_called_once_with("private-token", "getWebhookInfo")
        tools.assert_not_called()
        prepare.assert_not_called()
        activate.assert_not_called()
        record.assert_called_once_with("private-token", url)

    def test_install_deploys_and_waits_for_https_before_activation(self):
        url = "https://zepuppeteer-telegram.account.workers.dev"
        with patch.object(setup, "api", return_value={"url": ""}), \
                patch.object(setup.shutil, "which", return_value="/bin/npm"), \
                patch.object(setup, "prepare") as prepare, \
                patch.object(setup, "run_tool", side_effect=["installed", "authenticated", url]) as tools, \
                patch.object(setup, "healthy", side_effect=[False, True]), \
                patch.object(setup.time, "sleep") as sleep, \
                patch.object(setup, "activate") as activate, redirect_stdout(io.StringIO()):
            setup.install_bot("private-token", "123")
        prepare.assert_called_once_with("private-token", "123")
        self.assertEqual(tools.call_args.args[0],
                         ["npm", "run", "deploy", "--", "--secrets-file", ".secrets.json"])
        sleep.assert_called_once_with(5)
        activate.assert_called_once_with("private-token", "123", url)

    def test_install_does_not_replace_an_unrelated_webhook(self):
        with patch.object(setup, "api", return_value={"url": "https://another.example/webhook"}), \
                patch.object(setup, "run_tool") as tools:
            with self.assertRaisesRegex(RuntimeError, "left it unchanged"):
                setup.install_bot("private-token", "123")
        tools.assert_not_called()

    def test_install_never_activates_when_https_readiness_times_out(self):
        with patch.object(setup, "api", return_value={"url": ""}), \
                patch.object(setup.shutil, "which", return_value="/bin/npm"), \
                patch.object(setup, "prepare"), \
                patch.object(setup, "run_tool", return_value="https://zepuppeteer-telegram.account.workers.dev"), \
                patch.object(setup, "healthy", return_value=False), \
                patch.object(setup.time, "monotonic", side_effect=[0, 2]), \
                patch.object(setup, "activate") as activate, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "HTTPS is not ready"):
                setup.install_bot("private-token", "123", timeout=1)
        activate.assert_not_called()

    def test_missing_credentials_explain_the_botfather_step(self):
        with patch.object(setup, "_telegram_credentials", return_value=("", "")):
            with self.assertRaisesRegex(RuntimeError, "@BotFather"):
                setup.credentials()

    def test_chat_id_discovery_reads_pending_updates_without_confirming_them(self):
        with patch.object(setup, "api", side_effect=[{"url": ""}, [
            {"message": {"chat": {"id": 123, "type": "private"}, "text": "private message"}},
            {"message": {"chat": {"id": 123, "type": "private"}}},
        ]]) as api, redirect_stdout(io.StringIO()) as output:
            setup.chat_ids("private-token")
        self.assertEqual(json.loads(output.getvalue()), [{"chat_id": 123, "type": "private"}])
        self.assertEqual(api.call_args.args, ("private-token", "getUpdates", {
            "timeout": 0, "allowed_updates": ["message"],
        }))
        self.assertNotIn("private message", output.getvalue())

    def test_chat_id_discovery_does_not_interrupt_an_active_webhook(self):
        with patch.object(setup, "api", return_value={"url": "https://bot.example/telegram"}) as api:
            with self.assertRaisesRegex(RuntimeError, "already active"):
                setup.chat_ids("private-token")
        api.assert_called_once_with("private-token", "getWebhookInfo")

    def test_cloudflare_record_is_bound_to_the_bot_without_storing_its_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            with patch.object(cloudflare, "_record_path", return_value=path):
                cloudflare.record_cloudflare_bot("private-token", "https://bot.example")
                self.assertEqual(cloudflare.cloudflare_url("private-token"), "https://bot.example")
                self.assertIsNone(cloudflare.cloudflare_url("another-token"))
                self.assertNotIn("private-token", path.read_text())
                path.write_text("invalid")
                self.assertIsNone(cloudflare.cloudflare_url("private-token"))

    def test_machine_registration_preserves_or_rotates_its_private_key_and_sends_no_local_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(machine="alpha", scheduler="daily", service="daily.service",
                schedule=Path("/target-machine/schedules/daily.json"), config=root / "agent.json",
                state_db=Path("/target-machine/data/runs.sqlite"), url="https://worker.example",
                poll_seconds=5, system_service=False, rotate_key=False)
            with patch.object(setup, "admin_request") as request, redirect_stdout(io.StringIO()) as output:
                setup.register_machine(args)
                first = json.loads(args.config.read_text())["access_key"]
                setup.register_machine(args)
                self.assertEqual(first, json.loads(args.config.read_text())["access_key"])
                args.rotate_key = True
                setup.register_machine(args)
            self.assertNotEqual(first, json.loads(args.config.read_text())["access_key"])
            self.assertEqual(args.config.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(first, output.getvalue())
            self.assertNotIn("target-machine", json.dumps(request.call_args.kwargs["payload"]))

    def test_fleet_deployment_reuses_database_and_migrates_before_uploading_code(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "node_modules/.bin").mkdir(parents=True)
            (project / "node_modules/.bin/wrangler").touch()
            path = project / "wrangler.jsonc"
            path.write_text(json.dumps({"name": "zepuppeteer-telegram", "d1_databases": [
                {"binding": "OTHER", "database_name": "other", "database_id": "other-id"}]}))
            with patch.object(setup, "PROJECT", project), patch.object(setup, "prepare"), \
                    patch.object(setup, "activate") as activate, patch.object(setup, "run_tool", side_effect=[
                        json.dumps([{"name": "zepuppeteer-fleet", "uuid": "fleet-id"}]), "migrated",
                        "https://zepuppeteer-telegram.account.workers.dev"]) as run:
                setup.deploy_fleet("token", "123")
            bindings = json.loads(path.read_text())["d1_databases"]
            self.assertEqual([b["binding"] for b in bindings], ["OTHER", "FLEET_DB"])
            self.assertEqual(bindings[1]["database_id"], "fleet-id")
            self.assertIn("migrations", run.call_args_list[1].args[0])
            self.assertEqual(run.call_args_list[2].args[0][2], "deploy")
            activate.assert_called_once_with("token", "123", "https://zepuppeteer-telegram.account.workers.dev")


if __name__ == "__main__":
    unittest.main()
