import asyncio
from contextlib import redirect_stdout
from datetime import timedelta
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from zepuppeteer.cli import parser, run
from zepuppeteer.schedule_config import utcnow
from zepuppeteer.models import Profile, Step, Workflow
from zepuppeteer.scheduler import ScheduleStore
from zepuppeteer.telegram_bot import (
    command_reply, listener_lock, poll_commands, telegram_app_bot, telegram_scheduler_bot,
)
from zepuppeteer.telegram_commands import initialize, request_reply, run_requests


class TelegramControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = ScheduleStore(self.root / 'runs.sqlite')
        self.addCleanup(self.state.connection.close)
        initialize(self.state)
        self.profiles = self.root / 'profiles'
        (self.profiles / 'account one/src').mkdir(parents=True)
        self.config = self.root / 'config'
        (self.config / 'workflows').mkdir(parents=True)
        (self.config / 'workflows/demo.toml').write_text(
            'name="demo"\n[[steps]]\ntask="demo.fill_form"\n')
        self.enterContext(patch('zepuppeteer.telegram_bot.BOT_LOCK_DIR', self.root / 'locks'))
        self.send = self.enterContext(patch('zepuppeteer.telegram_commands._send_telegram'))
        async def inline(function, *args):
            return function(*args)
        self.enterContext(patch('zepuppeteer.telegram_bot.asyncio.to_thread', side_effect=inline))

    def request(self, text, update_id=1, **options):
        return request_reply(text, self.state, 'token', update_id,
                             profiles_dir=self.profiles, config_dir=self.config, **options)

    def rows(self):
        return self.state.connection.execute('SELECT * FROM telegram_requests ORDER BY created_at').fetchall()

    async def until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), 3)

    def test_driver_request_does_not_require_a_named_brave_profile(self):
        (self.profiles / 'account one/profile.toml').write_text(
            '[profile]\nbrave_browser_displayName="Missing Brave account"\n')
        with patch('zepuppeteer.profiles._named_brave_profile', side_effect=AssertionError('Brave lookup')):
            self.assertIn('Queued', self.request('/run demo "account one"'))

    def test_run_is_durable_deduplicated_and_restricts_paths(self):
        reply = self.request('/run demo "account one"')
        self.assertIn('Queued', reply)
        self.assertEqual(self.request('/run demo "account one"'), reply)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['status'], 'pending')
        for index, text in enumerate(('/run ../../shell "account one"', '/run demo ../account',
                                       '/run missing "account one"', '/run demo missing', '/run demo "'), 2):
            self.assertNotIn('Queued', self.request(text, index))
        self.assertEqual(len(self.rows()), 1)
        self.assertIn('pending', self.request('/requests', 10))
        with ScheduleStore(self.state.path) as reopened:
            self.assertEqual(reopened.connection.execute('SELECT COUNT(*) FROM telegram_requests').fetchone()[0], 1)

    def test_old_mutations_expire_and_stop_retries_cannot_stop_another_job(self):
        self.assertIn('five minutes old', self.request('/run demo "account one"',
            sent_at=(utcnow() - timedelta(minutes=6)).timestamp()))
        self.assertEqual(self.rows(), [])
        self.request('/run demo "account one"', 2)
        first = self.rows()[0]['id']
        self.state.connection.execute("UPDATE telegram_requests SET status='running' WHERE id=?", (first,))
        self.state.connection.commit()
        reply = self.request('/stop', 3)
        self.assertIn(first, reply)
        self.state.connection.execute("UPDATE telegram_requests SET status='cancelled' WHERE id=?", (first,))
        self.state.connection.commit()
        self.request('/run demo "account one"', 4)
        second = self.rows()[1]['id']
        self.state.connection.execute("UPDATE telegram_requests SET status='running' WHERE id=?", (second,))
        self.state.connection.commit()
        self.assertEqual(self.request('/stop', 3), reply)
        self.assertEqual(self.rows()[1]['status'], 'running')
        self.assertIn('five minutes old', self.request('/stop', 5,
            sent_at=(utcnow() - timedelta(minutes=6)).timestamp()))
        self.assertEqual(self.rows()[1]['status'], 'running')

    async def test_only_configured_chat_can_queue_and_delayed_queries_are_labelled(self):
        updates = [
            {'update_id': 1, 'message': {'chat': {'id': 999}, 'text': '/run demo "account one"'}},
            {'update_id': 2, 'message': {'chat': {'id': 123}, 'from': {'is_bot': True}, 'text': '/run demo "account one"'}},
            {'update_id': 3, 'message': {'chat': {'id': 123}, 'text': '/run demo "account one"'}},
            {'update_id': 4, 'message': {'chat': {'id': 123}, 'date': 1, 'text': '/status'}},
        ]
        with patch('zepuppeteer.telegram_bot._fetch_updates', side_effect=[updates, asyncio.CancelledError]), \
                patch('zepuppeteer.telegram_bot._send_telegram') as send, \
                patch('zepuppeteer.telegram_bot.asyncio.sleep', new_callable=AsyncMock):
            with self.assertRaises(asyncio.CancelledError):
                await poll_commands([], self.state, 'token', '123', profiles_dir=self.profiles, config_dir=self.config)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(send.call_count, 2)
        self.assertIn('Delayed command', send.call_args.args[2])
        self.assertIn('No active Zepuppeteer', send.call_args.args[2])

    async def test_worker_launches_fixed_python_arguments_and_stops_on_request(self):
        self.request('/run demo "account one"')
        identifier = self.rows()[0]['id']
        finished = asyncio.Event()
        async def wait():
            await finished.wait()
            process.returncode = 130
            return 130
        process = SimpleNamespace(returncode=None, wait=AsyncMock(side_effect=wait),
                                  terminate=Mock(side_effect=finished.set), kill=Mock(side_effect=finished.set))
        with patch('zepuppeteer.telegram_commands.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            worker = asyncio.create_task(run_requests(self.state, 'token', '123', profiles_dir=self.profiles, config_dir=self.config))
            try:
                await self.until(lambda: spawn.await_count == 1)
                self.assertEqual(spawn.call_args.args[1:6], ('-m', 'zepuppeteer', 'run', '--workflow', 'demo'))
                self.assertIn('--no-install', spawn.call_args.args)
                self.assertNotIn('shell', spawn.call_args.kwargs)
                self.request('/stop ' + identifier, 2)
                await self.until(lambda: self.rows()[0]['status'] == 'cancelled')
                process.terminate.assert_called_once()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_worker_shutdown_marks_running_interrupted_and_never_replays_it(self):
        self.request('/run demo "account one"')
        finished = asyncio.Event()
        async def wait():
            await finished.wait()
            process.returncode = 0
            return 0
        process = SimpleNamespace(returncode=None, wait=AsyncMock(side_effect=wait),
                                  terminate=Mock(side_effect=finished.set), kill=Mock(side_effect=finished.set))
        with patch('zepuppeteer.telegram_commands.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            worker = asyncio.create_task(run_requests(self.state, 'token', '123', profiles_dir=self.profiles, config_dir=self.config))
            await self.until(lambda: process.wait.await_count > 0)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual(self.rows()[0]['status'], 'interrupted')
            process.terminate.assert_called_once()
            restart = asyncio.create_task(run_requests(self.state, 'token', '123'))
            await asyncio.sleep(0.02)
            restart.cancel()
            await asyncio.gather(restart, return_exceptions=True)
            self.assertEqual(spawn.await_count, 1)

    async def test_pending_request_expires_on_restart_without_browser_launch(self):
        self.request('/run demo "account one"')
        self.state.connection.execute('UPDATE telegram_requests SET created_at=?',
                                     ((utcnow() - timedelta(minutes=6)).isoformat(),))
        self.state.connection.commit()
        with patch('zepuppeteer.telegram_commands.asyncio.create_subprocess_exec') as spawn:
            worker = asyncio.create_task(run_requests(self.state, 'token', '123'))
            await self.until(lambda: self.rows()[0]['status'] == 'expired')
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            spawn.assert_not_called()

    async def test_worker_records_success_failure_and_reports_completion(self):
        for update, returncode, expected in ((1, 0, 'success'), (2, 7, 'failed')):
            with self.subTest(returncode=returncode):
                self.request('/run demo "account one"', update)
                process = SimpleNamespace(returncode=returncode, wait=AsyncMock(return_value=returncode))
                with patch('zepuppeteer.telegram_commands.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
                    worker = asyncio.create_task(run_requests(self.state, 'token', '123',
                        profiles_dir=self.profiles, config_dir=self.config))
                    try:
                        await self.until(lambda: self.rows()[-1]['status'] == expected)
                        await self.until(lambda: self.send.call_count >= update)
                    finally:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)
                self.assertIn(expected, self.send.call_args.args[2])

    def test_standalone_history_reads_workflows_and_offline_schedule_state_without_recovering(self):
        profile = Profile('account one', self.profiles / 'account one/src')
        workflow = Workflow('demo', (Step('step', 'demo.fill_form'),))
        self.state.begin_run('done', workflow, [profile], self.root / 'artifacts')
        self.state.start_profile('done', profile.name)
        self.state.finish_profile('done', profile.name, 'success')
        self.state.finish_run('done', 'success')
        self.assertIn('account one / demo: success', command_reply('/history', [], self.state))
        self.state.connection.execute("""INSERT INTO schedule_entries
            (config,profile,task_id,fingerprint,next_run_at,status) VALUES ('test','account one','notebook','x',?,'running')""",
            (utcnow().isoformat(),))
        self.state.connection.commit()
        reply = command_reply('/status', [], self.state)
        self.assertIn('Scheduler is offline', reply)
        self.assertIn('last recorded', reply)
        row = self.state.connection.execute('SELECT status FROM schedule_entries').fetchone()
        self.assertEqual(row['status'], 'running')

    def test_listener_lock_prevents_two_consumers_and_releases_on_exit(self):
        with listener_lock('token') as first:
            self.assertTrue(first)
            with listener_lock('token') as second:
                self.assertFalse(second)
            with listener_lock('other-token') as other:
                self.assertTrue(other)
        with listener_lock('token') as restarted:
            self.assertTrue(restarted)

    async def test_runtime_is_visible_to_standalone_bot_and_clean_shutdown_is_offline(self):
        async def forever(*args, **kwargs):
            await asyncio.Event().wait()
        with patch('zepuppeteer.telegram_bot._telegram_credentials', return_value=('token', '123')), \
                patch('zepuppeteer.telegram_bot.poll_commands', side_effect=forever), \
                patch('zepuppeteer.telegram_bot.run_requests', side_effect=forever):
            async with telegram_scheduler_bot([], self.state, command='run', profiles=['account one']):
                with ScheduleStore(self.state.path) as other:
                    reply = command_reply('/status account one', [], other)
                    self.assertIn('run (account one)', reply)
            self.assertIn('No active Zepuppeteer', command_reply('/status', [], self.state))

    async def test_standby_listener_takes_over_after_owner_exits(self):
        started = asyncio.Queue()
        async def poll(*args, **kwargs):
            started.put_nowait(True)
            await asyncio.Event().wait()
        async def execute(*args, **kwargs):
            await asyncio.Event().wait()
        with patch('zepuppeteer.telegram_bot._telegram_credentials', return_value=('token', '123')), \
                patch('zepuppeteer.telegram_bot.poll_commands', side_effect=poll), \
                patch('zepuppeteer.telegram_bot.run_requests', side_effect=execute):
            first = telegram_scheduler_bot([], self.state, command='bot')
            with ScheduleStore(self.state.path) as other:
                second = telegram_scheduler_bot([], other, command='run')
                await first.__aenter__()
                await asyncio.wait_for(started.get(), 1)
                await second.__aenter__()
                try:
                    await asyncio.sleep(0.02)
                    self.assertTrue(started.empty())
                    await first.__aexit__(None, None, None)
                    await asyncio.wait_for(started.get(), 5)
                finally:
                    await second.__aexit__(None, None, None)

    async def test_missing_credentials_do_not_create_database_or_swallow_application_errors(self):
        path = self.root / 'missing/state.sqlite'
        with patch('zepuppeteer.telegram_bot._telegram_credentials', return_value=('', '')):
            with self.assertRaisesRegex(RuntimeError, 'application failed'):
                async with telegram_app_bot('run', state_db=path):
                    raise RuntimeError('application failed')
            self.assertFalse(path.exists())
            with self.assertRaisesRegex(ValueError, 'Configure'):
                async with telegram_app_bot('bot', state_db=path, required=True):
                    pass

    async def test_cli_standalone_bot_needs_no_browser_and_runtime_dry_run_has_no_listener(self):
        with patch('zepuppeteer.cli._run', new_callable=AsyncMock) as execute, \
                patch('zepuppeteer.telegram_bot._telegram_credentials', return_value=('', '')):
            await run(parser().parse_args(['run', '--workflow', 'demo', '--dry-run']))
            execute.assert_awaited_once()
        with patch('zepuppeteer.cli.discover_profiles', side_effect=AssertionError('No browser discovery')), \
                patch('zepuppeteer.telegram_bot._telegram_credentials', return_value=('', '')):
            with self.assertRaisesRegex(ValueError, 'Configure'):
                await run(parser().parse_args(['bot', '--state-db', str(self.state.path)]))
