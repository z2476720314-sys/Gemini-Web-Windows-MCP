import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from flow_queue import FlowQueue, FlowSubmissionDenied

PROJECT = 'https://labs.google/fx/tools/flow/project/fixture'


class FixturePage:
    def __init__(self):
        self.media = ['existing']
        self.pending = []
        self.errors = {'old-error': 'Previous request failed'}
        self.generated = []
        self.failed = {}
        self.submissions = 0
        self.downloads = []
        self.started = asyncio.Event()
        self.hold_submit = asyncio.Event()
        self.hold_submit.set()
        self.submit_error = None
        self.download_errors = {}
        self.empty_download = False
        self.denied = False

    async def prepare(self, request):
        return {'project_url': PROJECT, 'quota': '0 credits', 'remaining': '12 left'}

    async def scan(self):
        return {
            'media': [{'id': media_id} for media_id in self.media],
            'seen_ids': self.pending,
            'errors': [{'id': media_id, 'reason': reason} for media_id, reason in self.errors.items()],
        }

    async def submit(self):
        if self.denied:
            raise FlowSubmissionDenied('Flow access was revoked')
        self.submissions += 1
        self.media.extend(self.generated)
        self.errors.update(self.failed)
        self.started.set()
        await self.hold_submit.wait()
        if self.submit_error:
            raise RuntimeError(self.submit_error)

    async def download(self, media_id, directory, stem):
        self.downloads.append(media_id)
        if media_id in self.download_errors:
            raise OSError(self.download_errors[media_id])
        path = directory / f'{stem}.png'
        path.write_bytes(b'' if self.empty_download else b'fixture image')
        return path


class FixtureBrowser:
    def __init__(self):
        self.page = FixturePage()
        self.opened = []
        self.active = False

    @asynccontextmanager
    async def open(self, project_url):
        if self.active:
            raise AssertionError('browser operations overlapped')
        self.opened.append(project_url)
        self.active = True
        try:
            yield self.page
        finally:
            self.active = False


class FlowQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.output = Path(workspace.name)
        self.database = self.output / 'state' / 'flow-jobs.sqlite3'
        self.browser = FixtureBrowser()
        self.page = self.browser.page
        self.queue = self.open_queue()

    def open_queue(self):
        queue = FlowQueue(self.database, self.browser, poll_seconds=0.005, generation_timeout=0.10)
        self.addAsyncCleanup(queue.close)
        return queue

    def request(self, **changes):
        return {
            'prompt': 'A peach on a plate',
            'model': 'Fixture Image Model',
            'aspect_ratio': '4:3',
            'count': 1,
            'references': [],
            'output_dir': str(self.output),
            **changes,
        }

    async def test_returns_queued_and_downloads_only_new_media_with_quota(self):
        self.page.generated = ['new-image']
        issued = await self.queue.generate(self.request(), 'first')
        self.assertEqual(issued['status'], 'queued')
        self.assertEqual(self.page.submissions, 0)

        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(done['quota'], '0 credits')
        self.assertEqual(done['remaining'], '12 left')
        self.assertEqual(done['project_url'], PROJECT)
        self.assertEqual(done['errors'], [])
        self.assertEqual(self.page.downloads, ['new-image'])
        self.assertEqual(done['media'][0]['id'], 'new-image')
        self.assertEqual(Path(done['media'][0]['path']).read_bytes(), b'fixture image')

    async def test_idempotency_and_caller_timeout_while_browser_still_active(self):
        self.page.generated = ['new-image']
        self.page.hold_submit.clear()
        first = await self.queue.generate(self.request(), 'idempotent')
        second = await self.queue.generate(self.request(), 'idempotent')
        self.assertEqual(first['job_id'], second['job_id'])
        with self.assertRaises(ValueError):
            await self.queue.generate(self.request(prompt='Other scene'), 'idempotent')

        await asyncio.wait_for(self.page.started.wait(), timeout=1)
        pending = await self.queue.wait(first['job_id'], 0.01)
        self.assertIn(pending['status'], ('submitted', 'running'))
        self.page.hold_submit.set()

        done = await self.queue.wait(first['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.submissions, 1)

    async def test_generation_timeout_rescans_the_same_project_without_clicking(self):
        issued = await self.queue.generate(self.request(), None)
        timed_out = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(timed_out['status'], 'timed_out')
        self.assertTrue(timed_out['can_resume'])

        self.page.media.append('late-image')
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.submissions, 1)
        self.assertEqual(self.browser.opened, [None, PROJECT])

    async def test_interruption_during_submit_resumes_from_preclick_checkpoint(self):
        self.page.generated = ['image-created-before-disconnect']
        self.page.hold_submit.clear()
        issued = await self.queue.generate(self.request(), 'survives-restart')
        await asyncio.wait_for(self.page.started.wait(), timeout=1)
        await self.queue.close()

        self.queue = self.open_queue()
        done = await self.queue.wait(issued['job_id'], 1)
        duplicate = await self.queue.generate(self.request(), 'survives-restart')
        self.assertEqual(duplicate['job_id'], issued['job_id'])
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.submissions, 1)
        self.assertEqual(self.page.downloads, ['image-created-before-disconnect'])
        self.assertEqual(self.browser.opened, [None, PROJECT])

    async def test_submit_exception_uses_existing_result_and_preserves_reason(self):
        self.page.generated = ['new-image']
        self.page.submit_error = 'Connection closed while acknowledging click'
        issued = await self.queue.generate(self.request(), None)
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(done['submission_error'], self.page.submit_error)
        self.assertEqual(self.page.submissions, 1)

    async def test_keeps_partial_original_and_upstream_failure_reason(self):
        self.page.generated = ['new-image']
        self.page.failed = {'new-error': 'Flow: image blocked by the safety filter'}
        issued = await self.queue.generate(self.request(count=2), None)
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'partial')
        self.assertEqual(done['errors'], [{'id': 'new-error', 'reason': self.page.failed['new-error']}])
        self.assertEqual([media['id'] for media in done['media']], ['new-image'])
        self.assertTrue(Path(done['media'][0]['path']).is_file())
        self.assertFalse(done['can_resume'])

    async def test_retry_download_uses_the_known_media_and_leaves_successes_alone(self):
        self.page.generated = ['first-image', 'second-image']
        self.page.download_errors = {'second-image': 'Original menu was temporarily unavailable'}
        issued = await self.queue.generate(self.request(count=2), None)
        partial = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(partial['status'], 'partial')
        self.assertEqual(partial['media'][1]['download_error'], self.page.download_errors['second-image'])
        self.assertTrue(partial['can_retry_download'])

        self.page.download_errors.clear()
        self.page.media.insert(0, 'unrelated-later-image')
        await self.queue.retry_download(issued['job_id'])
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.downloads, ['first-image', 'second-image', 'second-image'])
        self.assertEqual(self.page.submissions, 1)
        self.assertEqual(done['media'][0]['path'], partial['media'][0]['path'])

    async def test_preexisting_pending_media_cannot_be_assigned_when_it_finishes(self):
        self.page.pending = ['old-in-progress']
        self.page.generated = ['old-in-progress', 'new-image']
        issued = await self.queue.generate(self.request(), None)
        done = await self.queue.wait(issued['job_id'], 1)

        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.downloads, ['new-image'])

    async def test_ambiguous_extra_media_are_not_assigned_to_the_job(self):
        self.page.generated = ['first-new-image', 'other-new-image']
        issued = await self.queue.generate(self.request(), None)
        ambiguous = await self.queue.wait(issued['job_id'], 1)

        self.assertEqual(ambiguous['status'], 'interrupted')
        self.assertTrue(ambiguous['can_resume'])
        self.assertEqual(ambiguous['media'], [])
        self.assertEqual(self.page.downloads, [])

    async def test_a_zero_byte_download_is_recoverable_without_regeneration(self):
        self.page.generated = ['new-image']
        self.page.empty_download = True
        issued = await self.queue.generate(self.request(), None)
        failed = await self.queue.wait(issued['job_id'], 1)

        self.assertEqual(failed['status'], 'download_failed')
        self.assertTrue(failed['can_retry_download'])
        self.assertNotIn('path', failed['media'][0])
        self.assertIn('nonempty', failed['media'][0]['download_error'])

        self.page.empty_download = False
        await self.queue.retry_download(issued['job_id'])
        done = await self.queue.wait(issued['job_id'], 1)
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(self.page.submissions, 1)

    async def test_denial_before_click_does_not_leave_an_unresolved_submission(self):
        self.page.denied = True
        issued = await self.queue.generate(self.request(project_url=PROJECT), None)
        denied = await self.queue.wait(issued['job_id'], 1)

        self.assertEqual(denied['status'], 'failed')
        self.assertEqual(denied['error'], 'Flow access was revoked')
        self.assertFalse(denied['can_resume'])
        self.assertEqual(self.page.submissions, 0)

        self.page.denied = False
        self.page.generated = ['permitted-image']
        later = await self.queue.generate(self.request(project_url=PROJECT), None)
        self.assertEqual((await self.queue.wait(later['job_id'], 1))['status'], 'complete')

    async def test_does_not_submit_other_job_in_project_with_unresolved_results(self):
        first = await self.queue.generate(self.request(project_url=PROJECT), None)
        later = await self.queue.generate(self.request(project_url=PROJECT, prompt='Later scene'), None)
        first_state = await self.queue.wait(first['job_id'], 1)
        later_state = await self.queue.wait(later['job_id'], 1)

        self.assertEqual(first_state['status'], 'timed_out')
        self.assertEqual(later_state['status'], 'failed')
        self.assertIn(first['job_id'], later_state['error'])
        self.assertEqual(self.page.submissions, 1)


if __name__ == '__main__':
    unittest.main()
