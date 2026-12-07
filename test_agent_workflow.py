import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client

from bridge import Workspace, find_pwsh, new_server
from development_config import DevelopmentConfig, load_development_config
from project_tools import _git_environment, _git_executable


class AgentWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.scratch / 'repo'
        self.repo.mkdir()
        self.rules = self.repo / 'AGENTS.md'
        self.rules.write_text('Follow the project rules.', encoding='utf-8')
        (self.repo / 'README.md').write_text('Fixture project description', encoding='utf-8')
        (self.repo / 'tracked.txt').write_text('before\n', encoding='utf-8')
        self.git('init', '-q')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        skill = self.scratch / 'test-driven-development'
        skill.mkdir()
        (skill / 'SKILL.md').write_text('---\nname: test-driven-development\ndescription: Use tests.\n---\nRun a focused test.',
                                        encoding='utf-8')
        self.skills = {'test-driven-development': skill}
        self.access = self.scratch / 'access.toml'
        self.permissions(True)

    def git(self, *arguments):
        subprocess.run([_git_executable(), '-c', 'user.name=Test', '-c', 'user.email=fixture@localhost', *arguments],
                       cwd=self.repo, env=_git_environment(), check=True, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)

    def permissions(self, read):
        self.access.write_text(f'[access]\nfile_read={str(read).lower()}\nfile_write=true\ncommands=true\n', encoding='utf-8')

    def server(self, projects=None):
        config = DevelopmentConfig(skills=self.skills, projects=projects or {'app': self.repo})
        return new_server(Workspace(self.repo), find_pwsh(), development=config,
                          task_home=self.scratch / 'tasks', access_path=self.access)

    async def wait_for_job(self, client, job_id):
        for _ in range(100):
            reply = await client.call_tool('job_status', {'job_id': job_id})
            if reply.data['status'] == 'completed':
                return
            await asyncio.sleep(.05)
        self.fail('Fixture command did not complete')

    async def test_preflight_leaves_rules_skills_and_checkpoints_on_demand(self):
        async with Client(self.server()) as client:
            args = {'summary': 'Update the tracked file', 'request_id': 'one-task'}
            start = (await client.call_tool('prepare_agent_task', args)).data
            self.assertEqual(start['status'], 'active')
            self.assertEqual(start['projects'][0]['git']['changes'], [])
            self.assertNotIn('context', start['projects'][0])
            self.assertNotIn('skills', start)
            replay = (await client.call_tool('prepare_agent_task', args)).data
            self.assertEqual(replay['task_id'], start['task_id'])
            await client.call_tool('checkpoint_task', {'task_id': start['task_id'], 'note': 'Checkpoint', 'next_step': 'Run tests'})
            continued = (await client.call_tool('prepare_agent_task', {'task_id': start['task_id']})).data
            self.assertNotIn('next_step', continued)
            self.assertEqual(continued['task_id'], start['task_id'])
            info = (await client.call_tool('project_info', {'task_id': start['task_id']})).data
            self.assertIn('Follow the project rules', info['context']['AGENTS.md'])
            skill = await client.call_tool('read_skill', {'name': 'test-driven-development'})
            self.assertIn('Run a focused test', skill.data)
            resumed = (await client.call_tool('resume_task', {'task_id': start['task_id']})).data
            self.assertEqual(resumed['task']['next_step'], 'Run tests')

    async def test_review_reports_actual_job_results_and_both_diffs(self):
        async with Client(self.server()) as client:
            task = (await client.call_tool('prepare_agent_task', {'summary': 'Check changes'})).data['task_id']
            initial = (await client.call_tool('review_agent_task', {'task_id': task})).data
            self.assertEqual(initial['verification']['status'], 'not_run')
            tracked = self.repo / 'tracked.txt'
            tracked.write_text('in staging\n', encoding='utf-8')
            self.git('add', 'tracked.txt')
            tracked.write_text('in worktree\n', encoding='utf-8')
            (self.repo / 'draft.txt').write_text('new item', encoding='utf-8')
            failed = (await client.call_tool('start_job', {'task_id': task, 'command': "Write-Output fixture; exit 5"})).data
            await self.wait_for_job(client, failed['job_id'])
            args = {'task_id': task, 'verification_jobs': [failed['job_id']]}
            failed_review = (await client.call_tool('review_agent_task', args)).data
            self.assertEqual(failed_review['verification']['status'], 'failed')
            self.assertEqual(failed_review['verification']['jobs'][0]['exit_code'], 5)
            project = failed_review['projects'][0]
            self.assertIn('+in staging', project['diff']['staged']['text'])
            self.assertIn('+in worktree', project['diff']['unstaged']['text'])
            self.assertIn('?? draft.txt', project['git']['changes'])
            passed = (await client.call_tool('start_job', {'task_id': task, 'command': "Write-Output fixture; exit 0"})).data
            await self.wait_for_job(client, passed['job_id'])
            args['verification_jobs'] = [passed['job_id']]
            review = (await client.call_tool('review_agent_task', args)).data
            self.assertEqual(review['verification']['status'], 'passed')
            self.assertEqual(review['verification']['jobs'][0]['exit_code'], 0)
            self.assertEqual(review['status'], 'active')

    async def test_project_selection_and_access_policy(self):
        other = self.scratch / 'other'
        other.mkdir()
        async with Client(self.server({'app': self.repo,'other': other})) as client:
            choice = (await client.call_tool('prepare_agent_task', {'summary': 'Check a repo'})).data
            self.assertEqual(choice['status'], 'choose_project')
            self.assertEqual({row['project_id'] for row in choice['projects']}, {'app','other'})
            task = (await client.call_tool('prepare_agent_task', {'summary': 'Choose app', 'project_ids':['app']})).data
            self.permissions(False)
            for name, args in [
                ('prepare_agent_task', {'summary':'Denied', 'project_ids':['app']}),
                ('review_agent_task', {'task_id':task['task_id']}),
            ]:
                result = await client.call_tool(name, args, raise_on_error=False)
                self.assertTrue(result.is_error)

    async def test_empty_task_id_does_not_resume_an_active_task(self):
        async with Client(self.server()) as client:
            await client.call_tool('prepare_agent_task', {'summary': 'Active task'})
            for name in ('prepare_agent_task', 'review_agent_task'):
                result = await client.call_tool(name, {'task_id': ''}, raise_on_error=False)
                self.assertTrue(result.is_error)

    def test_removed_optional_skill_does_not_prevent_starting(self):
        settings = self.scratch / 'development.toml'
        settings.write_text('[skills]\nmissing = "removed-skill"\ntest-driven-development = "test-driven-development"\n'
                            '[skill_catalog]\nroots = ["removed-catalog"]\n', encoding='utf-8')
        config = load_development_config(settings, self.repo)
        self.assertEqual(set(config.skills), {'test-driven-development'})
