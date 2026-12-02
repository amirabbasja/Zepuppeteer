import asyncio
from contextlib import redirect_stderr, redirect_stdout
import importlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.cli import load_task, main
from zepuppeteer.models import NeedsAttention, Profile, TaskContext, TaskResult, normalize_task_result, task_result


class TaskResultTests(unittest.IsolatedAsyncioTestCase):
    def test_helper_is_a_json_dictionary(self):
        result = TaskResult(outputs={"value": 1})
        self.assertIsInstance(result, dict)
        self.assertIs(result["success"], True)
        self.assertEqual(result["error"], "")
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertEqual(result.outputs, {"value": 1})
        failed = normalize_task_result({"success": False, "error": "MFA is required"})
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error, "MFA is required")

    def test_malformed_result_contracts_are_rejected(self):
        for value in (None, True, {}, {"success": "true", "error": ""},
                      {"success": 1, "error": ""}, {"success": True},
                      {"success": False, "error": ""}, {"success": False, "error": None},
                      {"success": True, "error": "Unexpected error"},
                      {"success": True, "error": "", "status": "failed"},
                      {"success": True, "error": "", "needs_attention": "yes"},
                      {"success": False, "error": "Signed out", "sign_in_required": "yes"},
                      {"success": True, "error": "", "sign_in_required": True},
                      {"success": True, "error": "", "outputs": {"invalid": Path("file")}}):
            with self.subTest(value=value), self.assertRaises((ValueError, TypeError)):
                normalize_task_result(value)

    async def test_decorator_returns_exact_attention_text_and_preserves_cancellation(self):
        @task_result
        async def attention():
            raise NeedsAttention("Please complete MFA for account-1.")
        result = await attention()
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"], "Please complete MFA for account-1.")
        self.assertIs(result["needs_attention"], True)
        @task_result
        async def cancel():
            raise asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await cancel()

    async def test_decorator_validates_success_and_converts_ordinary_errors(self):
        @task_result
        async def valid():
            return {"success": True, "error": "", "outputs": {"value": 1}}
        self.assertEqual((await valid()).outputs, {"value": 1})
        @task_result
        async def invalid():
            return None
        failure = await invalid()
        self.assertIs(failure["success"], False)
        self.assertIn("must return a dictionary", failure["error"])
        @task_result
        async def broken():
            raise ValueError("Invalid task settings")
        failure = await broken()
        self.assertEqual(failure["error"], "Invalid task settings")
        self.assertIs(failure["needs_attention"], False)


class AvailableTaskResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-task-results-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "account" / "src").mkdir(parents=True)
        self.ctx = TaskContext(SimpleNamespace(), Profile("account", self.root / "account" / "src",
                                                        manifest_path=self.root / "account" / "profile.toml"),
                               {"verbose": False}, {}, self.root, "run", "step")

    async def test_all_available_entry_points_return_failure_dicts(self):
        cases = [
            ("colab_driver.start_runtime", "run", "read_toml", (self.ctx,), {}),
            ("colab_driver.runtime_keep_alive", "run", "load_colab_settings", (self.ctx,), {}),
            ("colab_driver.stop_runtime", "run", "load_colab_settings", (self.ctx,), {}),
            ("kaggle.open_notebook", "run", "read_toml", (self.ctx,), {}),
            ("vpnCheck", "run", "_check", (self.ctx,), {}),
            ("vpnCheck", "vpnCheck", "_manifest", ("account",), {"profiles_dir": self.root}),
            ("createProfile", "createProfile", "_setup_profile", ("account",), {"profiles_dir": self.root}),
            ("openProfile", "openProfile", "load_profile", ("account",), {"profiles_dir": self.root}),
        ]
        for module_name, entry, dependency, args, kwargs in cases:
            module = importlib.import_module(f"zepuppeteer.tasks.{module_name}")
            with self.subTest(task=entry, module=module_name), \
                    patch.object(module, dependency, side_effect=NeedsAttention("Manual attention is required")):
                result = await getattr(module, entry)(*args, **kwargs)
            self.assertIsInstance(result, dict)
            self.assertIs(result["success"], False)
            self.assertEqual(result["error"], "Manual attention is required")
            self.assertIs(result["needs_attention"], True)

    async def test_kaggle_success_returns_the_public_dictionary_contract(self):
        module = importlib.import_module("zepuppeteer.tasks.kaggle.open_notebook")
        self.ctx.profile.manifest_path.write_text(
            '[profile.platforms.kaggle]\nlogin_username="account"\n'
            'notebook_name="My Notebook"\nnotebook_url="https://www.kaggle.com/code/account/notebook"\n')
        page = SimpleNamespace(title=AsyncMock(return_value="My Notebook | Kaggle"), close=AsyncMock())
        self.ctx.browser.new_page = AsyncMock(return_value=page)
        site = SimpleNamespace(open_notebook=AsyncMock())
        with patch.object(module, "KaggleSite", return_value=site), \
                patch.object(module, "check_login", AsyncMock(return_value="logged_in")), \
                patch.object(module, "check_runtime_connection", AsyncMock(return_value="connected")):
            result = await module.run(self.ctx)
        self.assertIsInstance(result, dict)
        self.assertIs(result["success"], True)
        self.assertEqual(result["error"], "")
        page.close.assert_awaited_once()

    async def test_legacy_example_returns_a_failure_dictionary(self):
        run = load_task("examples/demo_task.py")
        browser = SimpleNamespace(new_page=AsyncMock(side_effect=NeedsAttention("Browser needs attention")))
        result = await run(browser, self.ctx.profile)
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"], "Browser needs attention")

    async def test_colab_keepalive_returns_normally_instead_of_exiting(self):
        module = importlib.import_module("zepuppeteer.tasks.colab_driver.runtime_keep_alive")
        self.ctx.profile.manifest_path.write_text(
            '[profile.platforms.colab]\nlogin_username="account@example.test"\n'
            'notebook_name="My Notebook"\nnotebook_url="https://colab.research.google.com/drive/test"\n')
        page = SimpleNamespace(title=AsyncMock(return_value="My Notebook - Colab"), close=AsyncMock())
        self.ctx.browser.new_page = AsyncMock(return_value=page)
        site = SimpleNamespace(open_notebook=AsyncMock())
        with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site), \
                patch.object(module, "asyncio", SimpleNamespace(sleep=AsyncMock())), \
                patch("zepuppeteer.tasks.colab_driver.start_runtime.check_login", AsyncMock(return_value="logged_in")), \
                patch.object(module, "check_runtime_connection", AsyncMock(return_value="connecting")), \
                patch.object(module, "get_last_cell_output", AsyncMock(side_effect=["before", "after"])), \
                patch.object(module, "keepAlive", AsyncMock(return_value=5)), redirect_stdout(io.StringIO()):
            result = await module.run(self.ctx)
        self.assertIs(result["success"], True)
        self.assertEqual(result["error"], "")
        self.assertIs(result["outputs"]["kept_alive"], True)
        page.close.assert_awaited_once()

    def test_cli_commands_fail_when_their_tasks_return_failure_dicts(self):
        for module_name, entry in (("createProfile", "createProfile"), ("openProfile", "openProfile"),
                                   ("vpnCheck", "vpnCheck")):
            args = [entry, "account"]
            if entry == "openProfile":
                args += ["--browser", "brave"]
            with self.subTest(command=entry), \
                    patch(f"zepuppeteer.tasks.{module_name}.{entry}",
                          AsyncMock(return_value={"success": False, "error": "Task failed"})), \
                    redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main(args)
                self.assertEqual(error.exception.code, 1)
