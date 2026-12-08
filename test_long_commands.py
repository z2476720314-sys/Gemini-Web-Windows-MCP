import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from fastmcp import Client

from bridge import Workspace, find_msys_bash, find_pwsh, new_server
from development_config import DevelopmentConfig


class LongCommandTests(unittest.IsolatedAsyncioTestCase):
    async def _exercise(self, shell, executable, command, expected_exit):
        if executable is None:
            self.skipTest(f'{shell} is not installed')
        with tempfile.TemporaryDirectory(prefix='gemini commands ') as directory:
            workspace = Workspace(Path(directory))
            server = new_server(workspace, executable, unattended_bash=True, development=DevelopmentConfig())
            async with Client(server) as client:
                result = (await client.call_tool(f'run_{shell}', {'command': command})).data
                self.assertEqual(result['exit_code'], expected_exit, result)
                self.assertEqual(result['stdout'].strip(), '长命令 “成功”')
                job = (await client.call_tool('start_job', {'command': command, 'shell': shell})).data
                deadline = time.monotonic() + 10
                while job['status'] == 'running' and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    job = (await client.call_tool('job_status', {'job_id': job['job_id']})).data
                self.assertEqual(job['exit_code'], expected_exit, job)
                output = (await client.call_tool('read_job_output', {'job_id': job['job_id']})).data
                self.assertIn('长命令 “成功”', output['output'])

    async def test_bash_runs_long_multiline_script_in_foreground_and_background(self):
        command = '# ' + '测' * 48_000 + "\r\nprintf '%s\\n' '长命令 “成功”'\nexit 17"
        command = 'if [ "$?" != 0 ]; then exit 23; fi\n' + command
        await self._exercise('bash', find_msys_bash(), command, 17)

    async def test_pwsh_runs_long_multiline_script_in_foreground_and_background(self):
        command = '# ' + '测' * 48_000 + "\r\nWrite-Output '长命令 “成功”'\nexit 19"
        await self._exercise('pwsh', find_pwsh(), command, 19)

