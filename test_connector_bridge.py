import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2

from fastmcp import Client, FastMCP
from starlette.testclient import TestClient

from bridge import Workspace, find_pwsh, http_app, new_server
from connector_oauth import GeminiOAuthProvider, OAuthState
from access_policy import AccessPolicy
from development_config import DevelopmentConfig
from mcp_control import _oauth_probe


class ConnectorBridgeTests(unittest.TestCase):
    def test_legacy_and_oauth_are_separate_routes_using_same_server(self):
        with tempfile.TemporaryDirectory() as directory:
            auth = GeminiOAuthProvider('https://bridge.example', OAuthState(Path(directory) / 'oauth.db'))
            app = http_app(FastMCP('combined'), 'fake-test-key', 18768, desktop_tunnel=True, oauth=auth)
            initialize = {
                'jsonrpc': '2.0', 'id': 3, 'method': 'initialize',
                'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                           'clientInfo': {'name': 'smoke', 'version': '1'}},
            }
            headers = {'Accept': 'application/json, text/event-stream'}
            with TestClient(app, base_url='http://127.0.0.1:18768') as client:
                resp = client.post('/fake-test-key/mcp', json=initialize, headers=headers)
                self.assertEqual(resp.json()['result']['serverInfo']['name'], 'combined')
                self.assertEqual(client.get('/healthz').json(), {'status': 'ready'})
                metadata = client.get('/.well-known/oauth-protected-resource/mcp')
                self.assertEqual(metadata.json()['resource'], 'https://bridge.example/mcp')
                denied = client.post('/mcp', json=initialize, headers=headers)
                self.assertEqual(denied.status_code, 401)
                self.assertIn('resource_metadata="https://bridge.example/.well-known/oauth-protected-resource/mcp"',
                              denied.headers['www-authenticate'])
                self.assertNotIn('fake-test-key', metadata.text)

    def test_batch_and_edit_preview_apply_permissions(self):
        policy = AccessPolicy(Path('unused.toml'))
        self.assertEqual(policy.required_permissions('read_files_batch'), ('file_read',))
        self.assertEqual(policy.required_permissions('replace_text_block', {'preview': True}), ('file_read',))
        self.assertEqual(policy.required_permissions('replace_text_block', {'preview': False}), ('file_read', 'file_write'))
        self.assertEqual(policy.required_permissions('replace_text_block', {'preview': 'false'}), ('file_read', 'file_write'))

    def test_doctor_detects_discovery_that_has_no_mcp_route(self):
        origin = 'https://bridge.example'

        def respond(request):
            if request.url.path == '/.well-known/oauth-protected-resource/mcp':
                return httpx2.Response(200, json={'resource': origin + '/mcp', 'authorization_servers': [origin]})
            if request.url.path == '/.well-known/oauth-authorization-server':
                return httpx2.Response(200, json={'registration_endpoint': origin + '/register',
                                              'code_challenge_methods_supported': ['S256']})
            return httpx2.Response(404)

        client = httpx2.Client(base_url=origin, transport=httpx2.MockTransport(respond))
        with patch('mcp_control.httpx2.Client', return_value=client):
            self.assertEqual(_oauth_probe(origin), {
                'status': 'failed', 'reason': 'oauth_mcp_challenge_missing', 'http_status': 404,
            })


class LiveToolWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_and_edit_reuse_absolute_file_boundary(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent.parent) as directory:
            base = Path(directory)
            work = base / 'workspace'
            work.mkdir()
            state = base / '.state-test'
            state.mkdir()
            target = base / 'outside.txt'
            target.write_text('old value', encoding='utf-8')
            protected = state / 'connection-key'
            protected.write_text('only-a-synthetic-marker', encoding='utf-8')
            server = new_server(Workspace(work), find_pwsh(), development=DevelopmentConfig(local_files=True),
                                job_receipt_db=state / 'jobs.db')
            async with Client(server) as client:
                batch = (await client.call_tool('read_files_batch', {
                    'files': [{'path': str(target)}, {'path': str(protected)}],
                })).data
                self.assertIn('old value', str(batch))
                self.assertNotIn('only-a-synthetic-marker', str(batch))
                edit = (await client.call_tool('replace_text_block', {
                    'path': str(target), 'old_text': 'old value', 'new_text': 'new value', 'preview': False,
                })).data
                self.assertEqual(edit['status'], 'applied')
                self.assertEqual(target.read_text(encoding='utf-8'), 'new value')
                self.assertEqual((state / 'file-edit-backups' / edit['backup_id'] / 'original').read_text(encoding='utf-8'),
                                 'old value')
