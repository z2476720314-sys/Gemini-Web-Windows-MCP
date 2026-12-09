import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from development_config import load_development_config, provider_arguments
from mcp_control import flow_login


class FlowProfileTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base / 'workspace'
        self.state = self.base / 'state'
        self.work.mkdir()
        self.state.mkdir()
        (self.state / 'node.exe').touch()
        self.config = self.state / 'development.toml'

    def write(self, args, name='chrome_devtools'):
        entries = ', '.join(repr(arg) for arg in ('browser.mjs', *args))
        self.config.write_text(
            f"[[mcp]]\nname='{name}'\ncommand='node.exe'\n"
            f"args=[{entries}]\ntools=['new_page','take_snapshot']\n",
            encoding='utf-8',
        )

    def provider(self):
        return load_development_config(self.config, self.work).providers[0]

    def test_opt_in_preserves_existing_launch_configuration(self):
        self.write(('--isolated', '--no-usage-statistics', '--no-javascript-evaluation'))
        (self.state / 'chrome-flow.enabled').touch()
        provider = self.provider()
        self.assertEqual(provider.command, self.state / 'node.exe')
        self.assertEqual(provider.tools, ('new_page', 'take_snapshot'))
        self.assertEqual(provider_arguments(provider), [
            'browser.mjs', '--no-usage-statistics', '--no-javascript-evaluation', '--headless',
            f'--userDataDir={self.state / "flow-chrome-profile"}',
        ])

    def test_these_other_sessions_keep_their_arguments(self):
        (self.state / 'chrome-flow.enabled').touch()
        for flags in (('--auto-connect',), ('--browser-url=http://127.0.0.1:9222',),
                      ('--user-data-dir=OtherProfile', '--headless'), ('--chrome-arg=--user-data-dir=OtherProfile',),
                      ('--chromeArg', '--profile-directory=OtherProfile'), ('--config=custom-chrome.json',)):
            self.write(flags)
            self.assertEqual(provider_arguments(self.provider()), ['browser.mjs', *flags])
        self.write(('--isolated',), name='a_different_provider')
        self.assertEqual(provider_arguments(self.provider()), ['browser.mjs', '--isolated'])

    def test_only_marker_activates_the_persistent_directory(self):
        self.write(('--isolated',))
        self.assertEqual(provider_arguments(self.provider()), ['browser.mjs', '--isolated', '--headless'])

    def test_unresolved_external_settings_preserve_current_provider(self):
        (self.state / 'chrome-flow.enabled').touch()
        self.write(('--isolated',))
        settings = self.base / 'Google' / 'cd4a' / 'config.json'
        settings.parent.mkdir(parents=True)
        settings.write_text('{}', encoding='utf-8')
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.base)}):
            self.assertEqual(provider_arguments(self.provider()), ['browser.mjs', '--isolated', '--headless'])

    def test_a_failed_login_launch_does_not_enable_the_profile(self):
        self.write(('--isolated',))
        launcher = Mock()
        launcher.poll.return_value = 1
        with patch('mcp_control._find_chrome', return_value=self.base / 'chrome.exe'), patch(
            'mcp_control._profile_is_open', return_value=False,
        ), patch('mcp_control.subprocess.Popen', return_value=launcher):
            with self.assertRaisesRegex(ValueError, 'did not open'):
                flow_login(self.state, self.work)
        self.assertFalse((self.state / 'chrome-flow.enabled').exists())

    def test_login_marker_follows_confirmed_profile_start(self):
        self.write(('--isolated',))
        with patch('mcp_control._find_chrome', return_value=self.base / 'chrome.exe'), patch(
            'mcp_control._profile_is_open', side_effect=(False, True),
        ), patch('mcp_control.subprocess.Popen', return_value=Mock()):
            self.assertEqual(flow_login(self.state, self.work), 0)
        self.assertTrue((self.state / 'chrome-flow.enabled').is_file())
