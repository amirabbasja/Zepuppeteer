from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from task_result_assertions import assert_task_failure

from zepuppeteer.models import NeedsAttention, Profile, TaskContext
from zepuppeteer.tasks.colab_driver.start_runtime import run
from zepuppeteer.websites.colab import DEFAULT_NOTEBOOK_URL, validate_notebook_url
from zepuppeteer.workflows import load_workflow, resolve_tasks


class ColabConfigurationTests(unittest.TestCase):
    def test_supported_urls_preserve_notebook_paths_queries_and_fragments(self):
        for url in [DEFAULT_NOTEBOOK_URL,
                    "https://colab.research.google.com/drive/notebook-id?authuser=1#scrollTo=cell-id",
                    "https://colab.research.google.com/github/org/repo/blob/main/example.ipynb"]:
            with self.subTest(url=url):
                self.assertEqual(validate_notebook_url(url), url)

    def test_invalid_urls_are_rejected(self):
        for url in [None, 10, "", "http://colab.research.google.com/drive/id",
                    "https://accounts.google.com/", "https://colab.research.google.com.evil.test/",
                    "https://user:password@colab.research.google.com/drive/id",
                    "https://colab.research.google.com:444/drive/id", "https://[broken",
                    "https://colab.research.google.com:invalid/drive/id"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_notebook_url(url)

    def test_workflow_resolves_the_actual_task(self):
        workflow = load_workflow("config/workflows/colab_driver.toml")
        self.assertEqual(workflow.steps[0].task, "colab_driver.start_runtime")
        self.assertIs(resolve_tasks(workflow)["colab_driver.start_runtime"], run)


class ColabTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-colab-task-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        def screenshot(*, path, timeout):
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        self.page = SimpleNamespace(url=DEFAULT_NOTEBOOK_URL,
                                    title=AsyncMock(return_value="Notebook - Colab"),
                                    screenshot=AsyncMock(side_effect=screenshot), close=AsyncMock())
        self.browser = SimpleNamespace(pages=[], new_page=AsyncMock(return_value=self.page))
        self.ctx = TaskContext(self.browser, Profile("account-1", self.root / "browser"), {}, {}, self.root,
                               "test-run", "colab_driver.start_runtime")
        module = "zepuppeteer.tasks.colab_driver.start_runtime"
        self.enterContext(patch(f"{module}.asyncio", SimpleNamespace(sleep=AsyncMock())))
        self.enterContext(patch(f"{module}.check_runtime_connection", AsyncMock(return_value="connected")))
        self.enterContext(patch(f"{module}.getRemainingQuota", AsyncMock(return_value={
            "remaining_quota": 10, "time_remaining": 6000,
        })))

    def manifest_context(self):
        manifest = self.root / "profile.toml"
        manifest.write_text('[profile.platforms.colab]\nlogin_username="account@example.test"\n'
                            'notebook_url="https://colab.research.google.com/drive/private-notebook"\n'
                            'notebook_name="Notebook"\n')
        return replace(self.ctx, profile=replace(self.ctx.profile, manifest_path=manifest))

    async def test_manifest_login_uses_created_page_and_configured_account(self):
        ctx = self.manifest_context()
        site = SimpleNamespace(open_notebook=AsyncMock(),
                               run_all_and_wait_for_last_cell=AsyncMock(return_value="main-job"))
        with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site), \
                patch("zepuppeteer.tasks.colab_driver.start_runtime.check_login", AsyncMock(return_value="logged_in")) as login:
            result = await run(ctx)
        self.assertEqual(result.status, "success")
        login.assert_awaited_once_with(self.page, "account@example.test")
        site.open_notebook.assert_awaited_once_with("https://colab.research.google.com/drive/private-notebook")

    async def test_unsuitable_login_requires_attention_and_preserves_page(self):
        ctx = self.manifest_context()
        for status in ("logged_out", "wrong_account", "unknown"):
            with self.subTest(status=status), \
                    patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite") as site, \
                    patch("zepuppeteer.tasks.colab_driver.start_runtime.check_login", AsyncMock(return_value=status)):
                site.return_value.open_notebook = AsyncMock(return_value={})
                result = await assert_task_failure(self, run(ctx), status)
                self.assertEqual(bool(result.get("sign_in_required")), status == "logged_out")
        self.page.close.assert_not_awaited()
        self.page.screenshot.assert_not_awaited()

    async def test_google_login_redirect_is_logged_out_before_editor_loads(self):
        for locale in ("en", "fa", "es", "ja"):
            for ctx in (self.ctx, self.manifest_context()):
                with self.subTest(locale=locale, expected_account=bool(ctx.profile.manifest_path)):
                    self.page.url = f"https://accounts.google.com/v3/signin/identifier?hl={locale}"
                    error = NeedsAttention("Colab requires Google sign-in or consent.")
                    site = SimpleNamespace(open_notebook=AsyncMock(side_effect=error))
                    with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site), \
                            patch("zepuppeteer.tasks.colab_driver.start_runtime.check_login", AsyncMock()) as login:
                        result = await assert_task_failure(self, run(ctx), "logged_out")
                    self.assertIs(result["needs_attention"], True)
                    self.assertIs(result["sign_in_required"], True)
                    login.assert_not_awaited()
        self.page.close.assert_not_awaited()
        self.page.screenshot.assert_not_awaited()

    async def test_other_attention_errors_are_not_reported_as_logged_out(self):
        for url in (DEFAULT_NOTEBOOK_URL, "https://consent.google.com/",
                    "https://accounts.google.com.example.test/"):
            with self.subTest(url=url):
                self.page.url = url
                error = NeedsAttention("Manual attention required.")
                site = SimpleNamespace(open_notebook=AsyncMock(side_effect=error))
                with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site):
                    result = await assert_task_failure(self, run(self.ctx))
                self.assertEqual(result["error"], str(error))
                self.assertFalse(result.get("sign_in_required"))

    async def test_manifest_selects_url_and_startup_returns_job_details(self):
        base = self.manifest_context()
        configured = "https://colab.research.google.com/drive/profile-notebook"
        override = "https://colab.research.google.com/drive/workflow-notebook"
        profile = replace(base.profile, settings={"colab": {"notebook_url": configured}})
        cases = [base, replace(base, profile=profile),
                 replace(base, profile=profile, params={"notebook_url": override})]
        for ctx in cases:
            with self.subTest(params=ctx.params):
                site = SimpleNamespace(open_notebook=AsyncMock(),
                                       run_all_and_wait_for_last_cell=AsyncMock(return_value="main-job"))
                with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site), \
                        patch("zepuppeteer.tasks.colab_driver.start_runtime.check_login", AsyncMock(return_value="logged_in")):
                    result = await run(ctx)
                self.assertEqual(result.status, "success")
                site.open_notebook.assert_awaited_once_with("https://colab.research.google.com/drive/private-notebook")
                self.assertEqual(result.outputs, {"job_started": True, "last_cell_id": "main-job"})
        self.page.screenshot.assert_not_awaited()
        self.page.close.assert_not_awaited()

    async def test_failures_leave_the_page_for_runner_evidence(self):
        site = SimpleNamespace(open_notebook=AsyncMock(side_effect=NeedsAttention("Sign in required")))
        with patch("zepuppeteer.tasks.colab_driver.start_runtime.ColabSite", return_value=site):
            await assert_task_failure(self, run(self.ctx))
        self.page.close.assert_not_awaited()
        self.page.screenshot.assert_not_awaited()

    async def test_invalid_configuration_fails_before_opening_a_tab(self):
        invalid_settings = replace(self.ctx, profile=replace(self.ctx.profile, settings={"colab": "invalid"}))
        await assert_task_failure(self, run(invalid_settings), "settings.colab must be a TOML table")
        for configuration in ('[profile.platforms]\ncolab="invalid"\n',
                              '[profile.platforms.colab]\nnotebook_name="Notebook"\n'):
            with self.subTest(configuration=configuration):
                ctx = self.manifest_context()
                ctx.profile.manifest_path.write_text(configuration)
                await assert_task_failure(self, run(ctx))
        self.browser.new_page.assert_not_awaited()
