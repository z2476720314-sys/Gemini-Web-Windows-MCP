import unittest
from pathlib import Path
from types import SimpleNamespace

from fastmcp.exceptions import ToolError

from bridge import DESKTOP_LOCK, ProtectBashApproval
from development_config import McpSource, provider_arguments


class BackgroundTests(unittest.IsolatedAsyncioTestCase):
    def test_only_dedicated_chrome_defaults_to_headless(self):
        browser = McpSource('chrome_devtools', (), Path('node.exe'), ('chrome-devtools-mcp', '--isolated'))
        self.assertEqual(provider_arguments(browser)[-1], '--headless')
        visible = McpSource(browser.name, (), browser.command, (*browser.args, '--headless=false'))
        self.assertEqual(provider_arguments(visible), list(visible.args))
        attached = McpSource(browser.name, (), browser.command, (*browser.args, '--autoConnect'))
        self.assertEqual(provider_arguments(attached), list(attached.args))
        unrelated = McpSource('serena', (), Path('some.exe'), ('--isolated',))
        self.assertEqual(provider_arguments(unrelated), list(unrelated.args))

    async def test_desktop_observation_works_during_input_lock(self):
        middleware = ProtectBashApproval()

        async def safe_observation(_):
            return 'observed'

        with DESKTOP_LOCK:
            for name in ('WaitFor', 'Snapshot', 'Screenshot', 'DisplayInventory', 'ControlStatus'):
                response = await middleware.on_call_tool(SimpleNamespace(message=SimpleNamespace(name=name)), safe_observation)
                self.assertEqual(response, 'observed')
            for name in ('Click', 'Type'):
                with self.assertRaises(ToolError):
                    await middleware.on_call_tool(SimpleNamespace(message=SimpleNamespace(name=name)), safe_observation)
