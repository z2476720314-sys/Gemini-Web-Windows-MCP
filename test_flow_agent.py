import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_flow_queue import FixtureBrowser, FlowQueue


class FlowAgentQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.output = Path(workspace.name)
        self.browser = FixtureBrowser()
        self.page = self.browser.page
        self.queue = FlowQueue(self.output / 'flow-jobs.sqlite3', self.browser, poll_seconds=.005, generation_timeout=.10)
        self.addAsyncCleanup(self.queue.close)

        async def scan_agent(known):
            return await self.page.scan()

        self.page.scan_agent = scan_agent

    def agent_request(self):
        return {'count': 2, 'scenes': ['Blue teacup', 'Red kite'], 'output_dir': str(self.output)}

    async def test_agent_matches_by_scene_tag_and_downloads_one_archive(self):
        self.page.generated = ['kite', 'cup', 'unrelated']
        tags = {'kite': 'MCP-SCENE-002, red kite', 'cup': 'MCP-SCENE-001, blue cup'}
        original_scan = self.page.scan

        async def scan():
            snapshot = await original_scan()
            for item in snapshot['media']:
                item['title'] = tags.get(item['id'], 'Unrelated')
            return snapshot

        calls = []

        async def download_collection(media, directory, stem):
            calls.append([(item['scene'], item['id']) for item in media])
            path = directory / f'{stem}.zip'
            path.write_bytes(b'fixture archive')
            return path, {item['id']: f'{item["id"]}.jpg' for item in media}

        self.page.scan = scan
        self.page.download_collection = download_collection
        job = await self.queue.generate(self.agent_request(), 'agent-archive')
        done = await self.queue.wait(job['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(calls, [[(1, 'cup'), (2, 'kite')]])
        self.assertEqual([item['archive_entry'] for item in done['media']], ['cup.jpg', 'kite.jpg'])
        self.assertTrue(Path(done['archive_path']).is_file())
        self.assertFalse(done['can_retry_download'])
        self.assertEqual(self.page.downloads, [])

    async def test_agent_archive_retry_does_not_submit_again(self):
        self.page.generated = ['image-2', 'image-1']
        original_scan = self.page.scan

        async def scan():
            snapshot = await original_scan()
            for item in snapshot['media']:
                if item['id'].startswith('image-'):
                    item['title'] = f"MCP-SCENE-00{item['id'][-1]}: fixture"
            return snapshot

        attempts = []

        async def download_collection(media, directory, stem):
            attempts.append(stem)
            if len(attempts) == 1:
                raise OSError('Flow archive incomplete')
            path = directory / f'{stem}.zip'
            path.write_bytes(b'fixture archive')
            return path, {item['id']: f'{item["id"]}.jpg' for item in media}

        self.page.scan = scan
        self.page.download_collection = download_collection
        issued = await self.queue.generate(self.agent_request(), 'agent-download-retry')
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'download_failed')
        self.assertIn('Flow archive incomplete', done['error'])
        self.assertTrue(done['can_retry_download'])
        await self.queue.retry_download(issued['job_id'])
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.page.submissions, 1)

    async def test_agent_rejects_two_distinct_images_with_the_same_scene_tag(self):
        self.page.generated = ['one', 'two']
        original_scan = self.page.scan

        async def scan():
            snapshot = await original_scan()
            for item in snapshot['media']:
                if item['id'] in {'one', 'two'}:
                    item['title'] = 'MCP-SCENE-001: duplicate assignment'
            return snapshot

        self.page.scan = scan
        issued = await self.queue.generate(self.agent_request(), 'agent-ambiguous')
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertTrue(done['can_resume'])
        self.assertIn('ambiguous', done['error'])
        self.assertEqual(done['media'], [])

    async def test_old_failure_does_not_block_later_success_for_same_scene(self):
        state = {
            'mode': 'agent', 'requested_count': 2, '_unresolved': True, 'media': [],
            'errors': [{'id': 'failed-1', 'scene': 1, 'reason': 'previous render failed'}],
        }
        self.assertTrue(FlowQueue._record_snapshot(state, {
            'media': [
                {'id': 'new-1', 'title': 'MCP-SCENE-001: later result'},
                {'id': 'new-2', 'title': 'MCP-SCENE-002: other result'},
            ],
            'errors': [],
        }, set()))
        self.assertEqual(state['errors'], [])
        self.assertEqual([item['id'] for item in state['media']], ['new-1', 'new-2'])

    async def test_explicit_download_can_recover_confirmed_scene_after_timeout(self):
        self.page.generated = ['cup']
        original_scan = self.page.scan

        async def scan():
            snapshot = await original_scan()
            for item in snapshot['media']:
                if item['id'] == 'cup':
                    item['title'] = 'MCP-SCENE-001: confirmed result'
            return snapshot

        async def download_collection(media, directory, stem):
            self.assertEqual([item['id'] for item in media], ['cup'])
            path = directory / f'{stem}.zip'
            path.write_bytes(b'partial archive')
            return path, {'cup': 'cup.jpg'}

        self.page.scan = scan
        self.page.download_collection = download_collection
        issued = await self.queue.generate(self.agent_request(), 'agent-partial-download')
        waited = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(waited['status'], 'timed_out')
        self.assertTrue(waited['can_resume'])
        self.assertTrue(waited['can_retry_download'])
        await self.queue.retry_download(issued['job_id'])
        waited = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(waited['media'][0]['archive_entry'], 'cup.jpg')
        self.assertTrue(waited['can_resume'])
        self.assertEqual(self.page.submissions, 1)


class CollectionArchiveTests(unittest.TestCase):
    def test_original_collection_archive_covers_each_known_media_id(self):
        from zipfile import ZipFile

        from flow_browser import collection_entries

        with TemporaryDirectory() as folder:
            archive = Path(folder) / 'flow.zip'
            with ZipFile(archive, 'w') as zip_file:
                zip_file.writestr('Red_Kite_12345678.jpg', b'\xff\xd8\xff\xe1')
                zip_file.writestr('Blue_Teacup_abcdef01.png', b'\x89PNG\r\n\x1a\n')
            self.assertEqual(
                collection_entries(archive, ['abcdef01-1111-2222-3333-444444444444', '12345678-1111-2222-3333-444444444444']),
                {'abcdef01-1111-2222-3333-444444444444': 'Blue_Teacup_abcdef01.png',
                 '12345678-1111-2222-3333-444444444444': 'Red_Kite_12345678.jpg'},
            )
            with self.assertRaisesRegex(ValueError, 'expected'):
                collection_entries(archive, ['12345678-1111-2222-3333-444444444444'])