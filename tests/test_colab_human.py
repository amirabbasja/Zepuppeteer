"""Visual Colab contracts; local fixtures never access a real Google account."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.cli import main
from zepuppeteer.models import NeedsAttention, Profile, Step, TaskContext, Workflow
from zepuppeteer.tasks.colab_human.session import cell_marker, load_settings, training_markers
from zepuppeteer.tasks.colab_human.start_runtime import run as start
from zepuppeteer.tasks.colab_human.stop_runtime import run as stop
from zepuppeteer.tasks.colab_human.runtime_keep_alive import run as keep_alive
from zepuppeteer.workflows import load_workflow, resolve_tasks, task_platform, workflow_backend


class HumanFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifest = self.root / 'profiles/test/profile.toml'
        self.manifest.parent.mkdir(parents=True)
        (self.manifest.parent / 'camoufox').mkdir()
        self.manifest.write_text('[profile.platforms.colab]\n'
            'login_username="account@example.test"\nnotebook_name="Test"\n'
            'notebook_url="https://colab.research.google.com/drive/test"\nauto_connect=true\n')
        self.browser = SimpleNamespace(capture=AsyncMock(return_value=(800, 600)), act=AsyncMock(), close=AsyncMock())
        self.profile = Profile('test', self.manifest.parent / 'camoufox', manifest_path=self.manifest)
        self.ctx = TaskContext(self.browser, self.profile, {'training_numbers': [1, 2]}, {},
                               self.root / 'artifacts', 'test', 'start')


class MarkerTests(HumanFixture, unittest.TestCase):
    def test_human_mode_does_not_require_an_account_email(self):
        self.manifest.write_text('[profile.platforms.colab]\nnotebook_name="Test"\n'
                                 'notebook_url="https://colab.research.google.com/drive/test"\n')
        self.assertEqual(load_settings(self.ctx)['notebook_name'], 'Test')

    def test_only_first_nonblank_line_identifies_a_cell(self):
        self.assertEqual(cell_marker('\n\n#training-4\nprint(1)'), '#training-4')
        self.assertEqual(cell_marker(['#config\n', 'x = 1']), '#config')
        for source in ('x = 1\n#cleanup', '# Status update Comments', '#training-0', '#training-1 extra'):
            self.assertIsNone(cell_marker(source))

    def test_reference_notebook_supplies_numeric_training_order(self):
        reference = self.root / 'train.ipynb'
        reference.write_text(json.dumps({'cells': [{'cell_type': 'code', 'source': source}
            for source in ['#config', '#training-10', '\n#training-2', '#cleanup']]}))
        ctx = replace(self.ctx, params={})
        self.assertEqual(training_markers(ctx, {'notebook_reference': str(reference)}), ['#training-2', '#training-10'])
        with self.assertRaisesRegex(ValueError, 'absent'):
            training_markers(self.ctx, {'notebook_reference': str(reference)})

    def test_duplicate_reference_markers_and_invalid_training_numbers_are_rejected(self):
        for numbers in ([], [True], [0], [1, 1], '1', [float('inf')]):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                training_markers(replace(self.ctx, params={'training_numbers': numbers}), {})
        reference = self.root / 'train.ipynb'
        reference.write_text(json.dumps({'cells': [{'cell_type': 'code', 'source': source}
            for source in ['#config', '#training-1', '#training-1', '#cleanup']]}))
        with self.assertRaisesRegex(ValueError, 'unique'):
            training_markers(replace(self.ctx, params={}), {'notebook_reference': str(reference)})

    def test_namespaced_workflows_resolve_to_separate_backends(self):
        for prefix, backend in [('colab_driver', 'driver'), ('colab_human', 'desktop')]:
            for suffix in ('', '_session', '_runtime_keep_alive', '_stop_runtime'):
                workflow = load_workflow(f'config/workflows/{prefix}{suffix}.toml')
                self.assertEqual(workflow.name, prefix + suffix)
                self.assertEqual(workflow_backend(workflow), backend)
                self.assertTrue(all(name.startswith(prefix + '.') for name in resolve_tasks(workflow)))
        for task in ('colab_driver.start_runtime', 'colab_human.start_runtime'):
            self.assertEqual(task_platform(task), 'colab')
        with self.assertRaisesRegex(ValueError, 'cannot mix'):
            resolve_tasks(Workflow('mixed', (Step('a', 'colab_human.start_runtime'), Step('b', 'colab_driver.stop_runtime'))))


class TaskTests(HumanFixture, unittest.IsolatedAsyncioTestCase):
    async def test_startup_clicks_run_all_without_training_numbers_or_individual_cell_stages(self):
        results = [
            {'notebook_verified': True, 'runtime_status': 'connected', 'remaining_seconds': 3600},
            {'run_all_clicked': True}]
        with patch('zepuppeteer.tasks.colab_human.start_runtime.perform', AsyncMock(side_effect=results)) as perform:
            result = await start(replace(self.ctx, params={}))
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.outputs['run_all_clicked'])
        self.assertNotIn('config_completed', result.outputs)
        self.assertNotIn('training_cells', result.outputs)
        self.assertEqual([call.args[-1] for call in perform.await_args_list], ['verify', 'run-all'])

    async def test_unverified_runtime_does_not_click_run_all(self):
        for invalid in ({'notebook_verified': False}, {'runtime_status': 'disconnected'}, {'remaining_seconds': 0}):
            verified = {'notebook_verified': True, 'runtime_status': 'connected', 'remaining_seconds': 3600, **invalid}
            with self.subTest(invalid=invalid), patch(
                    'zepuppeteer.tasks.colab_human.start_runtime.perform', AsyncMock(return_value=verified)) as perform:
                result = await start(self.ctx)
                self.assertFalse(result.success)
                perform.assert_awaited_once()
                self.assertEqual(perform.await_args.args[-1], 'verify')

    async def test_updating_status_preserves_existing_training_without_run_all(self):
        verified = {'notebook_verified': True, 'runtime_status': 'connected', 'remaining_seconds': 3600,
                    'training_output_updating': True, 'training_status_artifact': '/tmp/status.txt'}
        with patch('zepuppeteer.tasks.colab_human.start_runtime.perform', AsyncMock(return_value=verified)) as perform:
            result = await start(replace(self.ctx, params={}))
        self.assertTrue(result.success, result.error)
        self.assertFalse(result.outputs['run_all_clicked'])
        self.assertTrue(result.outputs['training_output_updating'])
        perform.assert_awaited_once()

    async def test_unconfirmed_run_all_click_is_not_reported_as_success(self):
        results = [{'notebook_verified': True, 'runtime_status': 'connected', 'remaining_seconds': 3600},
                   {'run_all_clicked': False}]
        with patch('zepuppeteer.tasks.colab_human.start_runtime.perform', AsyncMock(side_effect=results)) as perform:
            result = await start(self.ctx)
        self.assertFalse(result.success)
        self.assertEqual(perform.await_count, 2)

    async def test_shutdown_waits_for_cleanup_before_deleting_runtime(self):
        results = [{'runtime_status': 'connected', 'interrupted': True, 'idle': True},
                   {'marker': '#cleanup', 'completed': True},
                   {'runtime_status': 'disconnected', 'runtime_stopped': True}]
        with patch('zepuppeteer.tasks.colab_human.stop_runtime.perform', AsyncMock(side_effect=results)) as perform:
            result = await stop(replace(self.ctx, params={}))
        self.assertTrue(result.success, result.error)
        self.assertEqual([call.args[-1] for call in perform.await_args_list], ['interrupt', 'cleanup', 'disconnect'])
        self.assertTrue(result.outputs['cleanup_completed'])

    async def test_uncertain_cleanup_never_requests_runtime_deletion(self):
        results = [{'runtime_status': 'connected', 'interrupted': True, 'idle': True},
                   {'marker': '#cleanup', 'completed': False}]
        with patch('zepuppeteer.tasks.colab_human.stop_runtime.perform', AsyncMock(side_effect=results)) as perform:
            result = await stop(self.ctx)
        self.assertFalse(result.success)
        self.assertEqual(perform.await_count, 2)

    async def test_keep_alive_performs_one_non_editing_action(self):
        with patch('zepuppeteer.tasks.colab_human.runtime_keep_alive.perform', AsyncMock(return_value={
            'runtime_status': 'connected', 'action_completed': True, 'task_number': 1})) as perform:
            result = await keep_alive(replace(self.ctx, params={'task_number': 1}))
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.outputs['actions_performed'], 1)
        self.assertEqual(perform.call_args.kwargs['task_number'], 1)

    async def test_expired_keep_alive_does_not_open_notebook(self):
        from datetime import datetime, timezone
        with patch('zepuppeteer.tasks.colab_human.runtime_keep_alive.perform', AsyncMock()) as perform:
            result = await keep_alive(replace(self.ctx, params={}, stop_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        self.assertTrue(result.success)
        self.assertEqual(result.outputs['actions_performed'], 0)
        perform.assert_not_awaited()

    async def test_keep_alive_rejects_actions_outside_the_two_human_actions(self):
        with patch('zepuppeteer.tasks.colab_human.runtime_keep_alive.perform', AsyncMock()) as perform:
            for number in (0, 3, 4, 5, True):
                with self.subTest(number=number):
                    result = await keep_alive(replace(self.ctx, params={'task_number': number}))
                    self.assertFalse(result.success)
                    self.assertIn('must be 1', result.error)
        perform.assert_not_awaited()






class HumanCLITests(HumanFixture, unittest.TestCase):
    def test_human_workflow_never_starts_playwright(self):
        workflow = Workflow('visual', (Step('stop', 'colab_human.stop_runtime'),))
        task = AsyncMock(return_value={'success': True, 'error': ''})
        with patch.dict(sys.modules, {'playwright': None, 'playwright.async_api': None}), \
                patch.dict(os.environ, {'DISPLAY': ':1'}), \
                patch('zepuppeteer.cli.load_workflow', return_value=workflow), \
                patch('zepuppeteer.cli.resolve_tasks', return_value={'colab_human.stop_runtime': task}), \
                patch('zepuppeteer.cli.find_camoufox', return_value='/camoufox'), \
                patch('zepuppeteer.cli.find_brave', side_effect=AssertionError('No Brave lookup')), \
                patch('zepuppeteer.desktop.DesktopBrowser.open', AsyncMock(return_value=self.browser)) as launch, \
                patch('zepuppeteer.cli.os.getuid', return_value=1000), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            main(['run', '--workflow', 'visual', '--profiles-dir', str(self.root / 'profiles'),
                  '--state-db', str(self.root / 'state.sqlite'), '--artifacts-dir', str(self.root / 'runs')])
        task.assert_awaited_once()
        launch.assert_awaited_once()
        self.assertEqual(launch.call_args.args[0], '/camoufox')
        self.assertEqual(launch.call_args.args[1].user_data_dir, self.manifest.parent / 'camoufox')
        self.browser.close.assert_awaited_once()


class NamespaceRecoveryTests(HumanFixture, unittest.TestCase):
    def test_namespace_rename_preserves_schedule_fingerprint(self):
        from dataclasses import asdict
        from datetime import time
        import hashlib
        from zoneinfo import ZoneInfo
        from zepuppeteer.schedule_config import Recurrence, ScheduledJob
        old = Workflow('colab_session', (Step('start', 'colab.start_runtime'),))
        new = Workflow('colab_driver_session', (Step('start', 'colab_driver.start_runtime'),))
        recurrence = Recurrence('daily', ZoneInfo('UTC'), time(9))
        job = ScheduledJob('schedule.json', self.profile, 'standard', 'session', recurrence, new)
        definition = {'schedule': recurrence.as_dict(), 'workflow': asdict(old)}
        legacy_fingerprint = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
        self.assertEqual(job.fingerprint, legacy_fingerprint)
        human = replace(job, workflow=Workflow('colab_human', (Step('start', 'colab_human.start_runtime'),)))
        self.assertNotEqual(human.fingerprint, legacy_fingerprint)

    def test_namespace_rename_keeps_completed_checkpoint_steps(self):
        from zepuppeteer.state import StateStore
        old = Workflow('colab_session', (Step('start', 'colab.start_runtime'), Step('stop', 'colab.stop_runtime')))
        new = Workflow('colab_driver_session', (Step('start', 'colab_driver.start_runtime'), Step('stop', 'colab_driver.stop_runtime')))
        with StateStore(self.root / 'state.sqlite') as state:
            state.begin_run('saved', old, [self.profile], self.root / 'saved')
            state.start_step('saved', self.profile.name, 'start', self.root / 'saved/start')
            state.finish_step('saved', self.profile.name, 'start', 'success', outputs={'job_started': True})
            checkpoint = state.workflow_checkpoint('saved', new, [self.profile])
            self.assertEqual(checkpoint['workflow'], 'colab_driver_session')
            step = state.connection.execute("SELECT * FROM step_runs WHERE step_id='start'").fetchone()
            self.assertEqual((step['task'], step['status'], step['attempts']), ('colab_driver.start_runtime', 'success', 1))
            self.assertTrue(json.loads(step['outputs_json'])['job_started'])


class NativeRunnerTests(HumanFixture, unittest.IsolatedAsyncioTestCase):
    async def test_failed_native_task_keeps_failure_record_and_closes_owned_browser(self):
        from zepuppeteer.runner import run_workflow
        from zepuppeteer.state import StateStore
        self.browser.capture.side_effect = NeedsAttention('Display unavailable')
        workflow = Workflow('visual', (Step('start', 'colab_human.start_runtime'),))
        with StateStore(self.root / 'state.sqlite') as state, \
                patch('zepuppeteer.desktop.DesktopBrowser.open', AsyncMock(return_value=self.browser)), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            summary = await run_workflow(None, [self.profile], '/camoufox', workflow,
                {'colab_human.start_runtime': AsyncMock(side_effect=NeedsAttention('Ambiguous marker'))},
                state, self.root / 'runs', attention_notifications=False)
        self.assertEqual(summary.status, 'failed')
        self.browser.close.assert_awaited_once()
        records = list((self.root / 'runs').rglob('failure.json'))
        self.assertEqual(len(records), 1)
        evidence = json.loads(records[0].read_text())
        self.assertIn('Ambiguous marker', evidence['error'])
        self.assertIn('Display unavailable', evidence['pages'][0]['screenshot_error'])

    async def test_vpn_requirement_is_verified_before_screenshots_or_inference(self):
        from zepuppeteer.tasks.colab_human.session import perform
        with patch('zepuppeteer.tasks.colab_human.session.vpn_required', return_value=True), \
                patch('zepuppeteer.tasks.colab_human.session.ColabOCR') as controller:
            with self.assertRaisesRegex(NeedsAttention, 'no active profile tunnel'):
                await perform(self.ctx, {'notebook_url': 'https://colab.research.google.com/drive/test'}, 'verify')
        self.browser.capture.assert_not_awaited()
        controller.assert_not_called()

