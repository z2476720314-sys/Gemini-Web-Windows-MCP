import codecs
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from bridge import Workspace
from local_file_ops import _copy_file
from project_tools import register_project_tools


class ProjectBatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(
            tempfile.TemporaryDirectory(dir='E:/DevCaches', prefix='gemini-project-batch-')
        ))
        self.workspace = self.scratch / 'workspace'
        self.workspace.mkdir()
        self.backups = self.scratch / 'state' / 'file-edit-backups'
        self.backups.parent.mkdir()
        self.server = FastMCP('project-batch-test')
        register_project_tools(self.server, Workspace(self.workspace), backup_dir=self.backups)

    async def test_batch_reads_ordered_line_ranges_and_preserves_per_path_errors(self):
        (self.workspace / 'a.txt').write_bytes(codecs.BOM_UTF8 + '一\r\n二\r\n三'.encode())
        (self.workspace / 'b.txt').write_bytes(b'beta\n')
        (self.workspace / 'binary.bin').write_bytes(b'text\0binary')
        (self.workspace / '.local').mkdir()
        (self.workspace / '.local' / 'owner.txt').write_bytes(b'do not expose')
        (self.scratch / 'outside.txt').write_bytes(b'do not expose')
        async with Client(self.server) as client:
            data = (await client.call_tool('read_files_batch', {'files': [
                {'path': 'a.txt', 'start': 2, 'end': 3},
                {'path': 'missing.txt'},
                {'path': 'a.txt', 'start': 4, 'end': 1},
                {'path': 'binary.bin'},
                {'path': '.local/owner.txt'},
                {'path': '../outside.txt'},
                {'path': 'b.txt'},
            ]})).data
        rows = data['results']
        self.assertEqual(rows[0], {'path': 'a.txt', 'lines': [
            {'line': 2, 'text': '二'}, {'line': 3, 'text': '三'},
        ]})
        self.assertTrue(all('error' in row for row in rows[1:6]))
        self.assertEqual(rows[6], {'path': 'b.txt', 'lines': [{'line': 1, 'text': 'beta'}]})
        self.assertFalse(data['truncated'])
        self.assertNotIn('do not expose', str(data))

    async def test_batch_budget_counts_serialized_escaping_and_keeps_small_later_files(self):
        for name in ('first', 'second'):
            (self.workspace / name).write_text('\\' * 10_000, encoding='utf-8')
        (self.workspace / 'last').write_text('fits', encoding='utf-8')
        async with Client(self.server) as client:
            data = (await client.call_tool('read_files_batch', {
                'files': [{'path': name} for name in ('first', 'second', 'last')],
            })).data
            with self.assertRaises(ToolError):
                await client.call_tool('read_files_batch', {'files': [{'path': 'first'}] * 17})
        self.assertTrue(data['truncated'])
        self.assertIn('lines', data['results'][0])
        self.assertIn('error', data['results'][1])
        self.assertEqual(data['results'][2]['lines'][0]['text'], 'fits')
        self.assertLessEqual(len(json.dumps(data).encode()), 32 * 1024)

    async def test_replace_previews_then_backs_up_and_preserves_bom_and_crlf(self):
        target = self.workspace / 'text.txt'
        before = codecs.BOM_UTF8 + b'head\r\nold line\r\nsecond\r\ntail'
        target.write_bytes(before)
        Path(f'{target}:fixture').write_bytes(b'alternate data')
        args = {'path': 'text.txt', 'old_text': 'old line\nsecond', 'new_text': 'new line\nthird'}
        async with Client(self.server) as client:
            preview = (await client.call_tool('replace_text_block', args)).data
            self.assertEqual(preview['status'], 'preview')
            self.assertIn('-old line', preview['diff'])
            self.assertIn('+new line', preview['diff'])
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse(self.backups.exists())
            result = (await client.call_tool('replace_text_block', dict(args, preview=False))).data
        self.assertEqual(result['status'], 'applied')
        backup = self.backups / result['backup_id'] / 'original'
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(Path(f'{backup}:fixture').read_bytes(), b'alternate data')
        self.assertEqual(target.read_bytes(), codecs.BOM_UTF8 + b'head\r\nnew line\r\nthird\r\ntail')
        self.assertEqual(Path(f'{target}:fixture').read_bytes(), b'alternate data')

    async def test_replace_rejects_ambiguous_including_overlapping_and_missing_blocks(self):
        target = self.workspace / 'text.txt'
        target.write_bytes(b'ababa')
        async with Client(self.server) as client:
            for old in ('aba', 'missing', ''):
                with self.subTest(old=old), self.assertRaises(ToolError):
                    await client.call_tool('replace_text_block', {
                        'path': target.name, 'old_text': old, 'new_text': 'fix', 'preview': False,
                    })
        self.assertEqual(target.read_bytes(), b'ababa')
        self.assertFalse(self.backups.exists())

    async def test_replace_bounds_diff_and_keeps_worktree_for_preview(self):
        target = self.workspace / 'text.txt'
        target.write_bytes(b'x\n')
        async with Client(self.server) as client:
            data = (await client.call_tool('replace_text_block', {
                'path': target.name, 'old_text': 'x', 'new_text': '姓' * 20_000,
            })).data
        self.assertTrue(data['truncated'])
        self.assertLessEqual(len(data['diff'].encode()), 32 * 1024)
        self.assertEqual(target.read_bytes(), b'x\n')

    async def test_replace_preserves_concurrent_bytes_detected_during_staging(self):
        target = self.workspace / 'text.txt'
        target.write_bytes(b'old')
        def copy_then_edit(source, destination, info):
            _copy_file(source, destination, info)
            target.write_bytes(b'external edit')

        async with Client(self.server) as client:
            with patch('project_tools._copy_file', side_effect=copy_then_edit):
                with self.assertRaises(ToolError):
                    await client.call_tool('replace_text_block', {
                        'path': target.name, 'old_text': 'old', 'new_text': 'new', 'preview': False,
                    })
        self.assertEqual(target.read_bytes(), b'external edit')

    async def test_replace_backup_failure_keeps_source(self):
        target = self.workspace / 'text.txt'
        target.write_bytes(b'old')
        self.backups.write_bytes(b'not a directory')
        async with Client(self.server) as client:
            with self.assertRaises(ToolError):
                await client.call_tool('replace_text_block', {
                    'path': target.name, 'old_text': 'old', 'new_text': 'new', 'preview': False,
                })
        self.assertEqual(target.read_bytes(), b'old')
        self.assertEqual(self.backups.read_bytes(), b'not a directory')

    async def test_batch_and_replace_block_hard_link_alias_to_private_file(self):
        target = self.scratch / 'private.txt'
        target.write_bytes(b'private file')
        alias = self.workspace / 'hardlink.txt'
        os.link(target, alias)
        async with Client(self.server) as client:
            data = (await client.call_tool('read_files_batch', {'files': [{'path': alias.name}]})).data
            self.assertIn('error', data['results'][0])
            with self.assertRaises(ToolError):
                await client.call_tool('replace_text_block', {
                    'path': alias.name, 'old_text': 'private', 'new_text': 'other',
                })
        self.assertEqual(target.read_bytes(), b'private file')

    async def test_absolute_paths_use_authorized_provider_only_without_task_selection(self):
        target = self.scratch / 'external.txt'
        target.write_bytes(b'outside workspace')
        args = {'path': str(target), 'old_text': 'outside', 'new_text': 'authorized'}
        async with Client(self.server) as client:
            data = (await client.call_tool('read_files_batch', {'files': [{'path': str(target)}]})).data
            self.assertIn('error', data['results'][0])
            with self.assertRaises(ToolError):
                await client.call_tool('replace_text_block', args)

        served = Workspace(self.scratch, protected_paths=(self.backups.parent,))
        requests = []

        @contextmanager
        def authorize_absolute(path, *, write):
            requests.append((path, write))
            if path != str(target):
                raise ValueError('Outside the authorized file scope.')
            yield served, target.name

        server = FastMCP('project-batch-absolute-test')
        register_project_tools(server, Workspace(self.workspace), backup_dir=self.backups,
                               absolute_workspace_for=authorize_absolute)
        async with Client(server) as client:
            data = (await client.call_tool('read_files_batch', {'files': [{'path': str(target)}]})).data
            self.assertEqual(data['results'][0]['lines'], [{'line': 1, 'text': 'outside workspace'}])
            with self.assertRaises(ToolError):
                await client.call_tool('replace_text_block', dict(args, task_id='unknown'))
            result = (await client.call_tool('replace_text_block', dict(args, preview=False))).data
            self.assertEqual(result['path'], str(target))
        self.assertEqual(target.read_bytes(), b'authorized workspace')
        self.assertEqual((self.backups / result['backup_id'] / 'original').read_bytes(), b'outside workspace')
        self.assertEqual(requests, [(str(target), False), (str(target), True)])
