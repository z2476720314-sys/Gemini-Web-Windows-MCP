import asyncio
import shlex
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from bridge import Workspace, find_msys_bash, find_pwsh, new_server
from development_config import DevelopmentConfig
from jobs import _launch_job


class CommandJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        bash = find_msys_bash()
        self.server = new_server(
            Workspace(self.root), bash or find_pwsh(), unattended_bash=True,
            development=DevelopmentConfig(), secondary_shell=find_pwsh() if bash else None,
        )

    async def completed(self, client, job_id, cursor=None):
        params = {'job_id': job_id, 'include_output': True}
        if cursor is not None:
            params['cursor'] = cursor
        deadline = time.monotonic() + 14
        while True:
            job = (await client.call_tool('job_status', params)).data
            if job['status'] not in ('running', 'stopping'):
                return job
            self.assertLess(time.monotonic(), deadline, job)
            await asyncio.sleep(0.08)

    async def test_long_command_hands_off_once_without_blocking_other_commands(self):
        async with Client(self.server) as client:
            command = ('Add-Content -LiteralPath launch.txt -Value once; Write-Output before; '
                       'Start-Sleep -Seconds 8; Write-Output after; exit 17')
            task = asyncio.create_task(client.call_tool('run_pwsh', {'command': command}))
            deadline = time.monotonic() + 4
            while not (self.root / 'launch.txt').exists():
                self.assertLess(time.monotonic(), deadline)
                await asyncio.sleep(0.05)
            try:
                quick = (await client.call_tool('run_pwsh', {'command': 'Write-Output independent'})).data
                self.assertEqual(quick['stdout'].strip(), 'independent')
            finally:
                running = (await task).data
            self.assertEqual(running.get('status'), 'running', running)
            final = await self.completed(client, running['job_id'])
            self.assertEqual(final['exit_code'], 17)
            self.assertIn('after', final['output'])
            self.assertEqual((self.root / 'launch.txt').read_text().splitlines(), ['once'])

    async def test_one_job_status_call_can_return_done_state_and_output(self):
        async with Client(self.server) as client:
            job = (await client.call_tool('start_job', {
                'command': 'Write-Output merged; [Console]::Error.WriteLine("diagnostic"); exit 7', 'shell': 'pwsh',
            })).data
            final = await self.completed(client, job['job_id'], cursor=0)
            self.assertEqual(final['exit_code'], 7)
            self.assertIn('merged', final['output'])
            self.assertIn('diagnostic', final['output'])
            status = (await client.call_tool('job_status', {'job_id': job['job_id']})).data
            self.assertNotIn('output', status)

    async def test_execution_deadline_still_stops_command_after_handoff(self):
        async with Client(self.server) as client:
            script = 'Write-Output started; Start-Sleep -Seconds 20; Set-Content missed_deadline.txt unexpected'
            started = (await client.call_tool('run_pwsh', {'command': script, 'timeout_seconds': 7})).data
            self.assertEqual(started.get('status'), 'running', started)
            final = await self.completed(client, started['job_id'])
            self.assertTrue(final['timed_out'])
            self.assertNotEqual(final['exit_code'], 0)
            self.assertEqual(final['status'], 'stopped')
            self.assertFalse((self.root / 'missed_deadline.txt').exists())

    async def test_quick_command_keeps_separate_streams_and_exit_code(self):
        async with Client(self.server) as client:
            result = (await client.call_tool('run_pwsh', {
                'command': 'Write-Output one; [Console]::Error.WriteLine("two"); exit 9',
            })).data
            self.assertEqual(result['exit_code'], 9)
            self.assertFalse(result['timed_out'])
            self.assertEqual(result['stdout'].strip(), 'one')
            self.assertEqual(result['stderr'].strip(), 'two')

    async def test_optional_output_obeys_file_read_access(self):
        config = self.root / 'access.toml'
        config.write_text('[access]\nfile_read=false\nfile_write=true\ncommands=true\n')
        server = new_server(Workspace(self.root), find_pwsh(), access_path=config, unattended_bash=True)
        async with Client(server) as client:
            start = (await client.call_tool('start_job', {'command': 'Write-Output protected'})).data
            args = {'job_id': start['job_id']}
            result = (await client.call_tool('job_status', args)).data
            self.assertNotIn('output', result)
            for output_args in ({'include_output': True}, {'cursor': 0}):
                with self.subTest(output_args=output_args):
                    with self.assertRaisesRegex(ToolError, 'file_read disabled'):
                        await client.call_tool('job_status', args | output_args)
            deadline = time.monotonic() + 5
            while result['status'] == 'running':
                self.assertLess(time.monotonic(), deadline)
                await asyncio.sleep(0.05)
                result = (await client.call_tool('job_status', args)).data

    async def test_cancel_during_approval_does_not_spawn_a_command(self):
        bash = find_msys_bash()
        if bash is None:
            self.skipTest('MSYS2 Bash is not installed')
        for name in ('run_bash', 'start_job'):
            with self.subTest(tool=name):
                entered, release, left = Event(), Event(), Event()

                def approval(*_):
                    entered.set()
                    self.assertTrue(release.wait(timeout=5))
                    left.set()
                    return True

                with patch('bridge.BashApproval', return_value=approval):
                    server = new_server(Workspace(self.root), bash, development=DevelopmentConfig())
                async with Client(server), asyncio.timeout(10):
                    with patch('jobs._launch_job', wraps=_launch_job) as spawn:
                        call = asyncio.create_task(server.call_tool(name, {'command': ': > cancelled.txt'}))
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 4))
                            call.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await call
                        finally:
                            release.set()
                        self.assertTrue(await asyncio.to_thread(left.wait, 4))
                        await asyncio.sleep(0.2)
                        self.assertEqual(spawn.call_count, 0, 'Cancellation must prevent process creation')
                        self.assertFalse((self.root / 'cancelled.txt').exists())

    async def test_child_tree_timeout_and_interleaved_unicode_output(self):
        if find_msys_bash() is None:
            self.skipTest('MSYS2 Bash is not installed')
        body = (
            'import os, subprocess, sys, time\n'
            'os.write(1, bytes.fromhex("e4"))\n'
            'time.sleep(0.25)\n'
            'os.write(2, b"separate stderr")\n'
            'time.sleep(0.25)\n'
            'os.write(1, bytes.fromhex("b8ad"))\n'
            'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
        )
        async with Client(self.server) as client:
            started = (await client.call_tool('run_bash', {
                'command': f'exec python -c {shlex.quote(body)}', 'timeout_seconds': 7,
            })).data
            self.assertEqual(started.get('status'), 'running', started)
            final = await self.completed(client, started['job_id'])
            self.assertEqual(final['status'], 'stopped')
            self.assertTrue(final['timed_out'])
            self.assertNotEqual(final['exit_code'], 0)
            self.assertIn('中', final['output'])
            self.assertIn('separate stderr', final['output'])
            self.assertNotIn('\ufffd', final['output'])
