import tempfile
import unittest
from pathlib import Path

from fastmcp import Client, FastMCP

from access_policy import AccessPolicy
from development_config import McpSource, provider_arguments
from flow_integration import flow_project_url, read_devtools_marker, register_flow_tools


class IntegrationTests(unittest.TestCase):
    def test_flow_permissions_are_checked_by_existing_policy(self):
        access = AccessPolicy(Path('access.toml'))
        self.assertEqual(access.required_permissions('flow_generate'), ('file_read', 'file_write', 'commands'))
        self.assertEqual(access.required_permissions('flow_agent_images'), ('file_read', 'file_write', 'commands'))
        self.assertEqual(access.required_permissions('flow_wait'), ('file_read',))
        self.assertEqual(access.required_permissions('flow_retry_download'), ('file_read', 'file_write', 'commands'))

    def test_only_opted_in_profile_gets_loopback_debug_port(self):
        source = McpSource('chrome_devtools', ('list_pages',), Path('node.exe'), ('server.mjs',),
                           flow_profile=Path('flow-profile'))
        current = provider_arguments(source)
        self.assertNotIn('--chromeArg=--remote-debugging-port=0', current)
        updated = provider_arguments(source, flow_debug=True)
        self.assertIn('--chromeArg=--remote-debugging-port=0', updated)
        self.assertIn('--chromeArg=--remote-debugging-address=127.0.0.1', updated)
        self.assertTrue(set(current).issubset(updated))

    def test_only_flow_project_roots_are_accepted(self):
        expected = 'https://flow.google.com/project/12345678-abcd-ef00-abcd-012345678901'
        self.assertEqual(flow_project_url(expected + '?hl=zh'), expected)
        for invalid in ('https://flow.google.com.evil.example/project/a', 'https://flow.google.com/project/non-uuid',
                        'https://accounts.google.com/', expected + '/media/x', 'http://flow.google.com/'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    flow_project_url(invalid)

    def test_debug_endpoint_does_not_use_untrusted_host(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / 'DevToolsActivePort'
            marker.write_text('12345\n/devtools/browser/12345678-abcd-ef00-abcd-012345678901\n',encoding='ascii')
            self.assertEqual(read_devtools_marker(marker)[0], 12345)
            for invalid in ('0\n/devtools/browser/abc\n', '12345\nhttps://evil.example/\n',
                            '12345\n/devtools/page/12345678-abcd-ef00-abcd-012345678901\n'):
                marker.write_text(invalid,encoding='ascii')
                with self.assertRaises(ValueError):
                    read_devtools_marker(marker)

class MCPToolContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_generate_requires_idempotency_key_before_browser_action(self):
        server = FastMCP('Flow contract')
        register_flow_tools(server, object(), object())
        async with Client(server) as client:
            absent = await client.call_tool('flow_generate', {'prompt': 'Fixture'}, raise_on_error=False)
            self.assertTrue(absent.is_error)
            self.assertIn('request_id', str(absent.content))
