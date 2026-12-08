import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from bridge import Workspace, find_pwsh, new_server
from job_receipts import JobReceipts


class JobReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_find_one_job_and_reject_changed_parameters(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            workspace = folder / 'workspace'
            workspace.mkdir()
            server = new_server(Workspace(workspace), find_pwsh(), job_receipt_db=folder / 'jobs.db')
            request = {'command': "Add-Content -LiteralPath result.txt -Value 'once'; Write-Output done", 'request_id': 'turn-001'}
            async with Client(server) as first:
                started = (await first.call_tool('run_pwsh', request)).data
            # A new client on the same service can recover the persisted receipt.
            server = new_server(Workspace(workspace), find_pwsh(), job_receipt_db=folder / 'jobs.db')
            async with Client(server) as second:
                replay = (await second.call_tool('run_pwsh', request)).data
                self.assertEqual(replay['job_id'], started['job_id'])
                listing = (await second.call_tool('list_jobs', {})).data
                self.assertEqual([item['job_id'] for item in listing['jobs']], [started['job_id']])
                self.assertNotIn('command', listing['jobs'][0])
                with self.assertRaisesRegex(ToolError, 'different'):
                    await second.call_tool('run_pwsh', request | {'command': 'Write-Output different'})
            self.assertEqual((workspace / 'result.txt').read_text().splitlines(), ['once'])

    async def test_restart_marks_active_background_job_interrupted_without_relaunch(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            workspace = folder / 'workspace'
            workspace.mkdir()
            request = {'command': 'Start-Sleep -Seconds 20', 'request_id': 'active-002'}
            server = new_server(Workspace(workspace), find_pwsh(), job_receipt_db=folder / 'jobs.db')
            async with Client(server) as first:
                started = (await first.call_tool('start_job', request)).data
                self.assertEqual(started['status'], 'running')
            server = new_server(Workspace(workspace), find_pwsh(), job_receipt_db=folder / 'jobs.db')
            async with Client(server) as second:
                replay = (await second.call_tool('start_job', request)).data
                self.assertEqual(replay['job_id'], started['job_id'])
                self.assertEqual(replay['status'], 'interrupted')
                status = (await second.call_tool('job_status', {'job_id': replay['job_id'], 'include_output': True})).data
                self.assertFalse(status['output_available'])

    async def test_database_write_failure_still_allows_process_termination(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            server = new_server(Workspace(folder), find_pwsh())
            async with Client(server) as client:
                started = (await client.call_tool('start_job', {
                    'command': 'Start-Sleep -Seconds 9; Set-Content should_not_exist.txt wrong'
                })).data
                with patch.object(JobReceipts, 'update', side_effect=sqlite3.OperationalError('simulated disk failure')):
                    stopped = (await client.call_tool('stop_job', {'job_id': started['job_id']})).data
                self.assertIn(stopped['status'], ('stopping', 'stopped'))
                for _ in range(20):
                    status = (await client.call_tool('job_status', {'job_id': started['job_id']})).data
                    if status['status'] == 'stopped':
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(status['status'], 'stopped')
                self.assertFalse((folder / 'should_not_exist.txt').exists())
