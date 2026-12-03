import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.models import NeedsAttention, Profile, SignInRequired, Step, TaskResult, Workflow, task_result
from zepuppeteer.telegram.notifications import deliver_sign_in_notices
from zepuppeteer.runner import run_workflow
from zepuppeteer.schedule_config import load_schedule
from zepuppeteer.state import StateStore, read_history
from zepuppeteer.workflows import load_workflow, parse_workflow, resolve_tasks, workflow_path


class WorkflowConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-config-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "workflow.toml"

    def load(self, text):
        self.path.write_text(text)
        return load_workflow(self.path)

    def test_demo_resolves_and_step_ids_support_repeated_tasks(self):
        workflow = load_workflow("config/workflows/demo.toml")
        self.assertEqual(set(resolve_tasks(workflow)), {"demo.fill_form", "demo.verify_result"})
        workflow = self.load('[[steps]]\nid="first"\ntask="demo.fill_form"\n'
                             '[[steps]]\nid="second"\ntask="demo.fill_form"\ninput_from="first"\n')
        self.assertEqual(workflow.steps[1].input_from, "first")
        self.assertEqual(workflow_path("demo", "config"), Path("config/workflows/demo.toml"))
        self.assertEqual(workflow_path(str(self.path), "unused"), self.path)

    def test_invalid_plans_are_rejected_before_a_browser_can_launch(self):
        cases = [
            ('name="empty"', "at least one"),
            ('policy="continue"\n[[steps]]\ntask="demo.fill_form"', "Unknown workflow"),
            ('on_profile_failure="ignore"\n[[steps]]\ntask="demo.fill_form"', "on_profile_failure"),
            ('[[steps]]\ntask="../escape"', "dotted Python"),
            ('[[steps]]\ntask="demo.fill_form"\ninput_from="future"', "earlier step"),
            ('[[steps]]\ntask="demo.fill_form"\n[[steps]]\ntask="demo.fill_form"', "duplicate"),
            ('[[steps]]\ntask="demo.fill_form"\nretries=1', "retry_safe"),
            ('[[steps]]\ntask="demo.fill_form"\nretries=true', "nonnegative integer"),
            ('[[steps]]\ntask="demo.fill_form"\nretry_safe="yes"', "boolean"),
            ('[[steps]]\ntask="demo.fill_form"\ntimeout_seconds=0', "positive"),
            ('[[steps]]\ntask="demo.fill_form"\ntimeout_seconds=inf', "finite"),
            ('[[steps]]\ntask="demo.fill_form"\nretry_delay_seconds=-1', "nonnegative"),
            ('[[steps]]\ntask="demo.fill_form"\nparam={x=1}', "Unknown step"),
            ('[[steps]]\ntask="demo.fill_form"\nparams=[]', "params"),
            ('[[steps]]\ntask="demo.fill_form"\n[steps.params]\ndate=2026-01-01', "JSON-compatible"),
        ]
        for source, message in cases:
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, message):
                self.load(source)

    def test_colab_parameter_defaults_and_fractional_minutes(self):
        default = load_workflow("config/workflows/colab_driver_session.toml")
        custom = load_workflow("config/workflows/colab_driver_session.toml",
                               params={"keep_alive_every_minutes": [8.5, 15.5]})
        self.assertEqual(default.steps[1].params,
                         {"every_minutes": [15, 15], "task_number": "random"})
        self.assertEqual(default.steps[1].timeout_seconds, 691200)
        self.assertEqual(custom.steps[1].params,
                         {"every_minutes": [8.5, 15.5], "task_number": "random"})
        self.assertTrue(custom.steps[1].wait_until_stop)
        self.assertTrue(custom.steps[2].always_run)

    def test_colab_task_number_accepts_fixed_actions_or_random(self):
        for number in (1, 2, 3, 4, 5, "random"):
            with self.subTest(number=number):
                workflow = load_workflow("config/workflows/colab_driver_session.toml", params={"task_number": number})
                self.assertEqual(workflow.steps[1].params["task_number"], number)
        for number in (None, True, False, 0, 6, 1.0, "1", "other", []):
            with self.subTest(number=number), self.assertRaisesRegex(ValueError, "must be one of"):
                load_workflow("config/workflows/colab_driver_session.toml", params={"task_number": number})

    def test_invalid_parameter_choices_are_rejected(self):
        for definition in ({"default": "random", "choices": []},
                           {"default": "random", "choices": "random"},
                           {"default": 0, "choices": [1, "random"]},
                           {"choices": [1, "random"]},
                           {"default": 1, "choices": [1], "extra": True}):
            with self.subTest(definition=definition), self.assertRaisesRegex(ValueError, "parameter 'action'"):
                parse_workflow({"parameters": {"action": definition}, "steps": [{"task": "demo.fill_form"}]})

    def test_parameter_references_preserve_types_and_do_not_mutate_inputs(self):
        definition = {"parameters": {"options": {"enabled": True}, "items": [1, 2]},
                      "steps": [{"task": "demo.fill_form", "params": {
                          "nested": {"options": {"parameter": "options"}},
                          "items": [{"parameter": "items"}]}}]}
        workflow = parse_workflow(definition, params={"items": [3]})
        self.assertEqual(workflow.steps[0].params,
                         {"nested": {"options": {"enabled": True}}, "items": [[3]]})
        workflow.steps[0].params["nested"]["options"]["enabled"] = False
        self.assertEqual(parse_workflow(definition).steps[0].params,
                         {"nested": {"options": {"enabled": True}}, "items": [[1, 2]]})

    def test_invalid_workflow_parameter_definitions_and_references(self):
        cases = [
            ({"parameters": []}, "must be objects"),
            ({"parameters": {"bad name": 1}}, "parameter name"),
            ({"parameters": {"seconds": float("inf")}}, "JSON compliant"),
            ({"steps": [{"task": "demo.fill_form", "timeout_seconds": {"parameter": "missing"}}]},
             "Unknown workflow parameter reference"),
            ({"steps": [{"task": "demo.fill_form", "timeout_seconds": {
                "parameter": "seconds", "multiply": "60"}}]}, "numeric values"),
            ({"steps": [{"task": "demo.fill_form", "timeout_seconds": {
                "parameter": "seconds", "unknown": 1}}]}, "Unknown parameter reference options"),
            ({"steps": [{"task": "demo.fill_form", "timeout_seconds": {
                "parameter": "seconds", "multiply": 0}}]}, "positive"),
        ]
        for changes, message in cases:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                parse_workflow({"parameters": {"seconds": 5},
                                "steps": [{"task": "demo.fill_form"}], **changes})
        for params in ([], {"missing": 1}, {"seconds": True}, {"seconds": "5"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                parse_workflow({"parameters": {"seconds": 5},
                                "steps": [{"task": "demo.fill_form"}]}, params=params)

    def test_task_contract_is_validated(self):
        workflow = Workflow("test", (Step("one", "demo.fill_form"),))
        for task in [lambda ctx: TaskResult(), AsyncMock()]:
            # AsyncMock accepts one argument; a plain synchronous function must fail.
            with patch("zepuppeteer.workflows.importlib.import_module", return_value=SimpleNamespace(run=task)):
                if isinstance(task, AsyncMock):
                    self.assertIs(resolve_tasks(workflow)["demo.fill_form"], task)
                else:
                    with self.assertRaisesRegex(ValueError, "async def run"):
                        resolve_tasks(workflow)
        async def invalid(first, second):
            pass
        with patch("zepuppeteer.workflows.importlib.import_module", return_value=SimpleNamespace(run=invalid)):
            with self.assertRaisesRegex(ValueError, "one TaskContext"):
                resolve_tasks(workflow)


class WorkflowRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("zepuppeteer.camoufox_browser._options", side_effect=lambda **options: options))
        self.notifier = AsyncMock(return_value=True)
        notifier_patch = patch("zepuppeteer.runner.notify_attention", self.notifier)
        notifier_patch.start()
        self.addCleanup(notifier_patch.stop)
        temporary = tempfile.TemporaryDirectory(prefix="zepuppeteer-runner-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = StateStore(self.root / "runs.sqlite")
        self.addCleanup(self.state.connection.close)
        self.profiles = [Profile(name, self.root / name, settings={"execution": {"retry_delay_seconds": 0,
                                                                                "max_retry_delay_seconds": 0}})
                         for name in ["one", "two"]]
        self.contexts = [self.context(), self.context()]
        self.launch = AsyncMock(side_effect=self.contexts)
        self.playwright = SimpleNamespace(firefox=SimpleNamespace(launch_persistent_context=self.launch))

    def context(self):
        return SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock(), pages=[],
                               tracing=SimpleNamespace(start=AsyncMock(), stop=AsyncMock()))

    async def execute(self, steps, tasks, *, policy="continue", profiles=None, scheduled_at=None, scheduled_stop_at=None):
        return await run_workflow(self.playwright, self.profiles if profiles is None else profiles,
                                  "/brave", Workflow("test", tuple(steps), policy), tasks,
                                  self.state, self.root / "artifacts", scheduled_at=scheduled_at, scheduled_stop_at=scheduled_stop_at)

    def details(self, run_id=None):
        run_id = run_id or read_history(self.state.path)[0]["id"]
        return read_history(self.state.path, run_id=run_id)

    async def test_plain_dictionary_results_are_returned_in_summary_and_history(self):
        task = AsyncMock(return_value={"success": True, "error": "", "outputs": {"value": 3}})
        summary = await self.execute([Step("one", "task")], {"task": task}, profiles=self.profiles[:1])
        result = summary.results["one"]["one"]
        self.assertIs(result["success"], True)
        self.assertEqual(result["error"], "")
        self.assertEqual(result["outputs"], {"value": 3})
        self.assertEqual(self.details(summary.run_id)["steps"][0]["result"], result)

    async def test_sign_out_skips_every_later_step_and_other_profiles_can_finish(self):
        send = self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(return_value=True)))
        @task_result
        async def check(ctx):
            if ctx.profile.name == "one":
                raise SignInRequired("Colab requires sign-in.")
            return TaskResult()
        later = AsyncMock(return_value=TaskResult())
        steps = [Step("check", "colab_driver.start_runtime", retries=3, retry_safe=True),
                 Step("train", "other"), Step("stop", "other", always_run=True)]
        summary = await self.execute(steps, {steps[0].task: check, "other": later}, policy="stop")
        self.assertEqual((summary.failed, summary.succeeded), (1, 1))
        self.assertEqual([r["status"] for r in summary.results["one"].values()], ["failed", "skipped", "skipped"])
        self.assertEqual([call.args[0].profile.name for call in later.await_args_list], ["two", "two"])
        self.assertEqual([c.args[0] for c in send.await_args_list], ["one"] * 3)
        notices = [c.args[1] for c in send.await_args_list]
        self.assertIn("Profile paused", notices[0])
        for step, message in zip(("train", "stop"), notices[1:]):
            self.assertIn("Task skipped", message)
            self.assertIn(f"Step: {step}\n", message)
            self.assertIn("Reason: Colab requires sign-in.", message)
        self.assertEqual(self.launch.await_count, 2)
        with StateStore(self.state.path) as restarted:
            workflow = Workflow("other-workflow", (Step("later", "other"),))
            async def again():
                return await run_workflow(self.playwright, self.profiles[:1], "/browser", workflow, {"other": later},
                                          restarted, self.root / "artifacts", attention_notifications=False)
            skipped = await again()
            self.assertEqual((skipped.status, skipped.skipped), ("skipped", 1))
            self.assertEqual(self.details(skipped.run_id)["steps"][0]["attempts"], 0)
            self.assertEqual(self.launch.await_count, 2)
            self.assertEqual(send.await_count, 4)
            self.assertTrue(restarted.resume_profile("one"))
            self.launch.side_effect = None
            self.launch.return_value = self.context()
            self.assertEqual((await again()).status, "success")
            self.assertEqual(self.launch.await_count, 3)
            self.assertEqual(send.await_count, 4)

    async def test_undelivered_skip_is_retried_once_across_connections(self):
        send = self.enterContext(patch("zepuppeteer.telegram.notifications._notify", AsyncMock(side_effect=[True, False])))
        await self.execute([Step("check", "check"), Step("after", "after")],
                           {"check": AsyncMock(side_effect=SignInRequired("Signed out"))}, profiles=self.profiles[:1])
        self.assertEqual(send.await_count, 2)
        entered, release = asyncio.Event(), asyncio.Event()
        async def send_again(profile, message):
            self.assertIn("Step: after", message)
            entered.set()
            await release.wait()
            return True
        send.side_effect = send_again
        with StateStore(self.state.path) as other:
            first = asyncio.create_task(deliver_sign_in_notices(other))
            await asyncio.wait_for(entered.wait(), 2)
            await deliver_sign_in_notices(self.state)
            release.set()
            await first
            await deliver_sign_in_notices(other)
        self.assertEqual(send.await_count, 3)

    async def test_reported_failure_preserves_exact_attention_text_and_skips_remaining_steps(self):
        task = AsyncMock(return_value={"success": False, "error": "Complete MFA for this profile."})
        later = AsyncMock(return_value={"success": True, "error": ""})
        summary = await self.execute([Step("one", "colab_driver.start_runtime", retries=3, retry_safe=True),
                                      Step("later", "later")],
                                     {"colab_driver.start_runtime": task, "later": later}, profiles=self.profiles[:1])
        task.assert_awaited_once()
        later.assert_not_awaited()
        self.notifier.assert_awaited_once_with(self.profiles[0], "colab", "Complete MFA for this profile.")
        result = summary.results["one"]["one"]
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"], "Complete MFA for this profile.")
        self.assertEqual(summary.results["one"]["later"]["status"], "skipped")

    async def test_decorated_ordinary_failure_does_not_send_attention_alert(self):
        @task_result
        async def task(ctx):
            raise ValueError("The configuration is invalid.")
        summary = await self.execute([Step("one", "task")], {"task": task}, profiles=self.profiles[:1])
        self.assertIs(summary.results["one"]["one"]["success"], False)
        self.assertEqual(summary.results["one"]["one"]["error"], "The configuration is invalid.")
        self.notifier.assert_not_awaited()

    async def test_scheduled_execution_disables_immediate_retries(self):
        task = AsyncMock(side_effect=RuntimeError("Temporary error"))
        summary = await run_workflow(self.playwright, self.profiles[:1], "/brave",
            Workflow("scheduled", (Step("one", "task", retries=3, retry_safe=True),)), {"task": task},
            self.state, self.root / "artifacts", retry_tasks=False)
        self.assertEqual(summary.failed, 1)
        task.assert_awaited_once()
        self.assertEqual(self.details(summary.run_id)["steps"][0]["attempts"], 1)

    async def test_scheduler_shutdown_preserves_pending_steps_for_restart(self):
        workflow = Workflow("scheduled", (Step("first", "first"), Step("active", "active"), Step("last", "last")))
        first = AsyncMock(return_value=TaskResult(outputs={"saved": True}))
        active = AsyncMock(side_effect=asyncio.CancelledError)
        last = AsyncMock(return_value=TaskResult())
        async def run(state):
            return await run_workflow(self.playwright, self.profiles[:1], "/brave", workflow,
                {"first": first, "active": active, "last": last}, state, self.root / "artifacts",
                trace=False, run_id="scheduled-checkpoint", resume=True)
        with self.assertRaises(asyncio.CancelledError):
            await run(self.state)
        details = self.details("scheduled-checkpoint")
        self.assertEqual([step["status"] for step in details["steps"]], ["success", "cancelled", "pending"])
        last.assert_not_awaited()
        active.side_effect = None
        active.return_value = TaskResult()
        with StateStore(self.state.path) as reopened:
            result = await run(reopened)
        self.assertEqual(result.status, "success")
        first.assert_awaited_once()
        self.assertEqual(active.await_count, 2)
        last.assert_awaited_once()
        self.assertEqual([step["attempts"] for step in self.details(result.run_id)["steps"]], [1, 2, 1])

    async def test_pipeline_passes_outputs_and_opens_each_profile_only_once(self):
        seen = []
        async def first(ctx):
            if ctx.profile.name == "two":
                self.contexts[0].close.assert_awaited_once()
            seen.append((ctx.profile.name, ctx.step_id))
            self.assertEqual(ctx.params, {"prefix": "hello"})
            ctx.params["prefix"] = "mutated"
            self.assertTrue(ctx.artifact_dir.is_dir())
            return TaskResult(outputs={"value": ctx.profile.name})
        async def second(ctx):
            seen.append((ctx.profile.name, ctx.step_id))
            self.assertEqual(ctx.inputs, {"value": ctx.profile.name})
            return TaskResult(outputs={"verified": True})
        result = await self.execute([Step("first", "first", {"prefix": "hello"}),
                                     Step("second", "second", input_from="first")],
                                    {"first": first, "second": second})
        self.assertEqual(seen, [("one", "first"), ("one", "second"), ("two", "first"), ("two", "second")])
        self.assertEqual((result.status, result.succeeded, result.failed), ("success", 2, 0))
        details = self.details(result.run_id)
        self.assertTrue(all(item["status"] == "success" for item in details["steps"]))
        self.assertEqual(details["steps"][1]["outputs"], {"verified": True})
        self.launch.assert_awaited()
        self.assertEqual(self.launch.await_count, 2)
        for context in self.contexts:
            context.close.assert_awaited_once()

    async def test_scheduled_colab_driver_session_stops_at_clock_cutoff(self):
        from zepuppeteer.tasks.colab_driver.runtime_keep_alive import run as keep_alive

        module = "zepuppeteer.tasks.colab_driver.runtime_keep_alive"
        schedule_path = self.root / "schedule.json"
        schedule_path.write_text(json.dumps({
            "schemes": {"colab": {"tasks": {"session": {
                "workflow": "colab_driver_session", "type": "daily", "start_time": "09:00", "stop_time": "10:00",
                "params": {"keep_alive_every_minutes": [8, 15],
                           "task_number": "random"}}}}},
            "profiles": {"one": {"scheme": "colab"}},
        }))
        workflow = load_schedule(schedule_path, self.profiles)[0].workflow
        elapsed = 0
        anchor = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
        actions = []
        page = SimpleNamespace(close=AsyncMock())

        async def start(ctx):
            nonlocal elapsed
            elapsed += 180  # Startup counts toward the fixed clock cutoff.
            return TaskResult(outputs={"job_started": True})

        async def sleep(delay):
            nonlocal elapsed
            elapsed += delay

        async def action(page, *, random):
            self.assertTrue(random)
            actions.append(elapsed)
            return (len(actions) - 1) % 5 + 1

        async def stop(ctx):
            self.assertEqual(elapsed, 3600)
            self.assertEqual(ctx.inputs["actions_performed"], 6)
            page.close.assert_awaited_once()
            return TaskResult(outputs={"runtime_stopped": True})

        with patch("zepuppeteer.runner.utcnow", side_effect=lambda: anchor + timedelta(seconds=elapsed)), \
                patch(f"{module}.utcnow", side_effect=lambda: anchor + timedelta(seconds=elapsed)), \
                patch(f"{module}.time", SimpleNamespace(monotonic=lambda: elapsed)), \
                patch(f"{module}.asyncio", SimpleNamespace(sleep=sleep)), \
                patch(f"{module}.open_verified_notebook", AsyncMock(return_value=page)), \
                patch(f"{module}.check_runtime_connection", AsyncMock(return_value="connected")), \
                patch(f"{module}.keepAlive", side_effect=action), \
                patch(f"{module}.random.uniform", side_effect=[480, 900, 600, 480, 600, 900]):
            result = await self.execute(workflow.steps, {
                "colab_driver.start_runtime": start, "colab_driver.runtime_keep_alive": keep_alive, "colab_driver.stop_runtime": stop,
            }, profiles=self.profiles[:1], scheduled_at=anchor, scheduled_stop_at=anchor + timedelta(hours=1))
        self.assertEqual(result.status, "success")
        self.assertEqual(actions, [180, 660, 1560, 2160, 2640, 3240])
        self.assertIs(result.results["one"]["stop"]["outputs"]["runtime_stopped"], True)

    async def test_clock_cutoff_cancels_blocked_start_and_runs_stop(self):
        cutoff = datetime.now(timezone.utc) + timedelta(seconds=0.05)
        cancelled = asyncio.Event()

        async def start(ctx):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        stop = AsyncMock(return_value=TaskResult())
        result = await self.execute([
            Step("start", "start", {"stop_at_time": cutoff.isoformat()}, timeout_seconds=10),
            Step("stop", "stop", input_from="start", always_run=True),
        ], {"start": start, "stop": stop}, profiles=self.profiles[:1])
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.unfinished)
        self.assertTrue(cancelled.is_set())
        stop.assert_awaited_once()

    async def test_resume_reuses_original_stop_clock_even_after_midnight(self):
        workflow = load_workflow("config/workflows/colab_driver_session.toml")
        anchor = datetime(2026, 11, 28, 10, 40, tzinfo=timezone.utc)
        run_id = "clock-recovery"
        directory = self.root / "artifacts" / run_id
        self.state.begin_run(run_id, workflow, self.profiles[:1], directory)
        self.state.start_profile(run_id, "one")
        self.state.start_step(run_id, "one", "start", directory / "start")
        self.state.finish_step(run_id, "one", "start", "success", outputs={"job_started": True})
        self.state.start_step(run_id, "one", "keep_alive", directory / "keep_alive")
        start, keep_alive = AsyncMock(), AsyncMock()
        stop = AsyncMock(return_value=TaskResult())
        with patch("zepuppeteer.runner.utcnow", return_value=anchor + timedelta(days=1)):
            result = await run_workflow(self.playwright, self.profiles[:1], "/brave", workflow,
                {"colab_driver.start_runtime": start, "colab_driver.runtime_keep_alive": keep_alive, "colab_driver.stop_runtime": stop},
                self.state, self.root / "artifacts", trace=False, run_id=run_id, resume=True,
                scheduled_at=anchor, scheduled_stop_at=anchor + timedelta(hours=1))
        self.assertEqual(result.status, "success")
        self.assertFalse(result.unfinished)
        start.assert_not_awaited()
        keep_alive.assert_not_awaited()
        stop.assert_awaited_once()
        self.launch.assert_awaited_once()
        self.assertEqual(self.details(run_id)["steps"][-1]["status"], "success")

    async def test_overdue_recovery_resumes_remaining_regular_steps_from_the_checkpoint(self):
        workflow = Workflow("overdue", (Step("first", "first"),
            Step("second", "second", input_from="first"), Step("third", "third", input_from="second")))
        run_id = "overdue-remaining"
        directory = self.root / "artifacts" / run_id
        self.state.begin_run(run_id, workflow, self.profiles[:1], directory)
        self.state.start_profile(run_id, "one")
        self.state.start_step(run_id, "one", "first", directory / "first")
        self.state.finish_step(run_id, "one", "first", "success", outputs={"saved": 42})
        self.state.start_step(run_id, "one", "second", directory / "second")
        first = AsyncMock()

        async def second(ctx):
            self.assertEqual(ctx.inputs, {"saved": 42})
            self.assertTrue(ctx.resuming)
            return TaskResult(outputs={"continued": True})

        third = AsyncMock(return_value=TaskResult())
        cutoff = datetime(2026, 11, 28, 11, 40, tzinfo=timezone.utc)
        with patch("zepuppeteer.runner.utcnow", return_value=cutoff + timedelta(days=1)):
            result = await run_workflow(self.playwright, self.profiles[:1], "/brave", workflow,
                {"first": first, "second": second, "third": third}, self.state, self.root / "artifacts",
                run_id=run_id, resume=True, trace=False, scheduled_stop_at=cutoff)
        self.assertEqual(result.status, "success")
        first.assert_not_awaited()
        third.assert_awaited_once()
        self.assertEqual(third.await_args.args[0].inputs, {"continued": True})
        self.assertEqual([row["attempts"] for row in self.details(run_id)["steps"]], [1, 2, 1])

    async def test_resume_before_cutoff_keeps_deadline_and_does_not_repeat_start(self):
        workflow = load_workflow("config/workflows/colab_driver_session.toml")
        anchor = datetime(2026, 11, 29, 10, 40, tzinfo=timezone.utc)
        run_id = "clock-resume"
        seen = []
        start = AsyncMock(return_value=TaskResult(outputs={"job_started": True}))

        async def keep_alive(ctx):
            seen.append((ctx.stop_at, ctx.resuming))
            if len(seen) == 1:
                raise asyncio.CancelledError
            return TaskResult()

        stop = AsyncMock(return_value=TaskResult())
        async def run():
            return await run_workflow(self.playwright, self.profiles[:1], "/brave", workflow,
                {"colab_driver.start_runtime": start, "colab_driver.runtime_keep_alive": keep_alive, "colab_driver.stop_runtime": stop},
                self.state, self.root / "artifacts", trace=False, run_id=run_id, resume=True,
                scheduled_at=anchor, scheduled_stop_at=anchor + timedelta(hours=1))
        with patch("zepuppeteer.runner.utcnow", return_value=anchor + timedelta(minutes=10)):
            with self.assertRaises(asyncio.CancelledError):
                await run()
        with patch("zepuppeteer.runner.utcnow", return_value=anchor + timedelta(minutes=40)):
            result = await run()
        cutoff = anchor + timedelta(hours=1)
        self.assertEqual(seen, [(cutoff, False), (cutoff, True)])
        self.assertEqual(result.status, "success")
        start.assert_awaited_once()
        stop.assert_awaited_once()

    async def test_recovery_retries_a_failure_committed_just_before_the_crash(self):
        workflow = Workflow("failure-boundary", (Step("first", "first"),
            Step("second", "second", input_from="first")))
        cutoff = datetime(2026, 11, 29, 11, 40, tzinfo=timezone.utc)
        for minutes in (-10, 10):
            with self.subTest(minutes=minutes):
                run_id = f"failed-before-crash-{minutes}"
                directory = self.root / "artifacts" / run_id
                self.state.begin_run(run_id, workflow, self.profiles[:1], directory)
                self.state.start_profile(run_id, "one")
                self.state.start_step(run_id, "one", "first", directory / "first")
                self.state.finish_step(run_id, "one", "first", "success", outputs={"saved": 42})
                self.state.start_step(run_id, "one", "second", directory / "second")
                self.state.finish_step(run_id, "one", "second", "failed", error="network unavailable")
                self.state.finish_profile(run_id, "one", "failed", "network unavailable")
                self.state.finish_run(run_id, "failed", preserve_pending=True)
                first = AsyncMock()
                second = AsyncMock(return_value=TaskResult())
                with patch("zepuppeteer.runner.utcnow", return_value=cutoff + timedelta(minutes=minutes)):
                    result = await run_workflow(self.playwright, self.profiles[:1], "/brave", workflow,
                        {"first": first, "second": second}, self.state, self.root / "artifacts",
                        run_id=run_id, resume=True, trace=False, scheduled_stop_at=cutoff)
                self.assertEqual(result.status, "success")
                first.assert_not_awaited()
                second.assert_awaited_once()
                self.assertEqual(second.await_args.args[0].inputs, {"saved": 42})
                self.assertEqual(second.await_args.args[0].stop_at, cutoff if minutes < 0 else None)
                self.assertEqual(self.details(run_id)["steps"][1]["attempts"], 2)

    async def test_failure_skips_remaining_steps_and_continues_next_profile(self):
        async def first(ctx):
            if ctx.profile.name == "one":
                raise RuntimeError("website failure")
            return TaskResult()
        second = AsyncMock(return_value=TaskResult())
        result = await self.execute([Step("first", "first"), Step("second", "second")],
                                    {"first": first, "second": second})
        self.assertEqual((result.status, result.succeeded, result.failed), ("failed", 1, 1))
        details = self.details(result.run_id)
        self.assertEqual([s["status"] for s in details["steps"]], ["failed", "skipped", "success", "success"])
        first = details["steps"][0]
        evidence = json.loads((Path(first["artifact_dir"]) / "failure.json").read_text())
        self.assertIn("website failure", evidence["error"])
        self.contexts[0].tracing.stop.assert_awaited_once_with(path=str(Path(first["artifact_dir"]) / "trace.zip"))
        second.assert_awaited_once()

    async def test_stop_policy_records_unstarted_profiles_as_skipped(self):
        task = AsyncMock(side_effect=RuntimeError("failed"))
        result = await self.execute([Step("one", "task")], {"task": task}, policy="stop")
        self.assertEqual((result.failed, result.skipped), (1, 1))
        self.launch.assert_awaited_once()
        self.assertEqual([p["status"] for p in self.details()["profiles"]], ["failed", "skipped"])

    async def test_retry_has_separate_artifacts_and_persists_attempt_count(self):
        calls = []
        async def task(ctx):
            calls.append(ctx.artifact_dir)
            if len(calls) == 1:
                raise RuntimeError("temporary")
            return TaskResult(outputs={"ok": True})
        result = await self.execute([Step("one", "task", retries=1, retry_safe=True, retry_delay_seconds=0)],
                                    {"task": task}, profiles=self.profiles[:1])
        self.assertEqual(result.status, "success")
        self.assertNotEqual(calls[0], calls[1])
        step, = self.details()["steps"]
        self.assertEqual(step["attempts"], 2)
        self.assertIsNone(step["error"])
        self.assertTrue((calls[0] / "failure.json").is_file())

    async def test_manual_attention_is_never_retried(self):
        task = AsyncMock(side_effect=NeedsAttention("MFA required"))
        result = await self.execute([Step("one", "task", retries=3, retry_safe=True)],
                                    {"task": task}, profiles=self.profiles[:1])
        self.assertEqual(result.failed, 1)
        task.assert_awaited_once()

    async def test_scheduler_can_disable_runner_attention_alerts(self):
        task = AsyncMock(side_effect=NeedsAttention("MFA required"))
        summary = await run_workflow(self.playwright, self.profiles[:1], "/brave",
            Workflow("scheduled", (Step("one", "colab_driver.start_runtime"),)), {"colab_driver.start_runtime": task},
            self.state, self.root / "artifacts", retry_tasks=False, attention_notifications=False)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.results["one"]["one"]["error"], "MFA required")
        self.notifier.assert_not_awaited()

    async def test_manual_attention_sends_one_profile_platform_description_alert(self):
        task = AsyncMock(side_effect=NeedsAttention("Runtime disconnected"))
        result = await self.execute(
            [Step("open", "colab_driver.start_runtime", retries=3, retry_safe=True)],
            {"colab_driver.start_runtime": task}, profiles=self.profiles[:1])
        self.assertEqual(result.failed, 1)
        self.notifier.assert_awaited_once_with(self.profiles[0], "colab", "Runtime disconnected")
        self.assertIn("Runtime disconnected", self.details()["steps"][0]["error"])

    async def test_ordinary_failure_does_not_send_attention_alert(self):
        task = AsyncMock(side_effect=RuntimeError("Unexpected website error"))
        await self.execute([Step("open", "colab_driver.start_runtime")],
                           {"colab_driver.start_runtime": task}, profiles=self.profiles[:1])
        self.notifier.assert_not_awaited()

    async def test_retry_exhaustion_preserves_original_failure_when_evidence_fails(self):
        self.contexts[0].tracing.start.side_effect = RuntimeError("trace unavailable")
        task = AsyncMock(side_effect=RuntimeError("website failed"))
        summary = await self.execute([Step("one", "task", retries=1, retry_safe=True, retry_delay_seconds=0)],
                                      {"task": task}, profiles=self.profiles[:1])
        self.assertEqual(summary.failed, 1)
        self.assertEqual(task.await_count, 2)
        step, = self.details()["steps"]
        self.assertEqual(step["attempts"], 2)
        self.assertIn("website failed", step["error"])
        self.contexts[0].tracing.stop.assert_not_awaited()

    async def test_timeout_cancels_the_task_and_records_failure(self):
        ended = asyncio.Event()
        async def task(ctx):
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()
        result = await self.execute([Step("one", "task", timeout_seconds=0.01)],
                                    {"task": task}, profiles=self.profiles[:1])
        self.assertEqual(result.failed, 1)
        self.assertTrue(ended.is_set())
        self.assertIn("exceeded", self.details()["steps"][0]["error"])
        self.contexts[0].close.assert_awaited_once()

    async def test_cancellation_finishes_history_and_closes_the_active_browser(self):
        entered = asyncio.Event()
        async def task(ctx):
            entered.set()
            await asyncio.Event().wait()
        operation = asyncio.create_task(self.execute([Step("one", "task")], {"task": task}))
        await entered.wait()
        operation.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await operation
        details = self.details()
        self.assertEqual(details["status"], "cancelled")
        self.assertEqual([p["status"] for p in details["profiles"]], ["cancelled", "skipped"])
        self.assertEqual([s["status"] for s in details["steps"]], ["cancelled", "skipped"])
        self.contexts[0].close.assert_awaited_once()

    async def test_cancellation_during_cleanup_still_waits_for_browser_close(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def close():
            entered.set()
            await release.wait()
        self.contexts[0].close.side_effect = close
        operation = asyncio.create_task(self.execute([Step("one", "task")],
            {"task": AsyncMock(return_value=TaskResult())}, profiles=self.profiles[:1]))
        await entered.wait()
        operation.cancel()
        await asyncio.sleep(0)
        self.assertFalse(operation.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await operation
        self.assertEqual(self.details()["profiles"][0]["status"], "cancelled")
        self.contexts[0].close.assert_awaited_once()

    async def test_skip_only_skips_steps_that_require_the_skipped_output(self):
        tasks = {"skip": AsyncMock(return_value=TaskResult(status="skipped", message="Nothing to export")),
                 "dependent": AsyncMock(), "independent": AsyncMock(return_value=TaskResult())}
        result = await self.execute([Step("skip", "skip"), Step("dep", "dependent", input_from="skip"),
                                     Step("other", "independent")], tasks, profiles=self.profiles[:1])
        self.assertEqual(result.status, "success")
        tasks["dependent"].assert_not_awaited()
        tasks["independent"].assert_awaited_once()
        self.assertEqual([s["status"] for s in self.details()["steps"]], ["skipped", "skipped", "success"])

    async def test_invalid_results_are_not_recorded_as_success(self):
        for result in [None, TaskResult(status="failed"), TaskResult(outputs={"path": Path("bad")}),
                       TaskResult(outputs={"value": float("nan")})]:
            with self.subTest(result=result):
                self.launch.side_effect = [self.context()]
                summary = await self.execute([Step("one", "task")],
                    {"task": AsyncMock(return_value=result)}, profiles=self.profiles[:1])
                self.assertEqual(summary.failed, 1)
                self.assertEqual(self.details(summary.run_id)["steps"][0]["status"], "failed")

    async def test_launch_setup_and_cleanup_failures_are_recorded_and_do_not_leak(self):
        self.launch.side_effect = [RuntimeError("busy profile"), self.contexts[1]]
        summary = await self.execute([Step("one", "task")], {"task": AsyncMock(return_value=TaskResult())})
        self.assertEqual((summary.failed, summary.succeeded), (1, 1))
        self.assertEqual(self.details(summary.run_id)["steps"][0]["status"], "skipped")
        self.launch.side_effect = [self.contexts[0]]
        await self.execute([Step("one", "task")], {"task": AsyncMock(return_value=TaskResult())},
                           profiles=self.profiles[:1])
        self.contexts[0].close.assert_awaited_once()
        self.contexts[0].add_init_script.assert_not_awaited()
        self.contexts[0].close.side_effect = RuntimeError("close failed")
        self.launch.side_effect = [self.contexts[0]]
        summary = await self.execute([Step("one", "task")],
            {"task": AsyncMock(return_value=TaskResult())}, profiles=self.profiles[:1])
        self.assertEqual(summary.failed, 1)
        self.assertIn("Browser cleanup", self.details(summary.run_id)["profiles"][0]["error"])
