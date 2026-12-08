import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import find_msys_bash, find_pwsh
from jobs import command_argv, command_input


class PortabilityTests(unittest.TestCase):
    def test_explicit_msys2_binary_is_used(self):
        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder)
            bash = bin_dir / 'bash.exe'
            bash.touch()
            (bin_dir / 'msys-2.0.dll').touch()
            with patch.dict(os.environ, {'GEMINI_MCP_MSYS2_BASH': str(bash)}):
                self.assertEqual(find_msys_bash(), bash.resolve())

    def test_missing_explicit_powershell_fails_instead_of_using_another_install(self):
        with tempfile.TemporaryDirectory() as folder:
            absent = Path(folder) / 'pwsh.exe'
            with patch.dict(os.environ, {'GEMINI_MCP_PWSH_EXE': str(absent)}):
                with self.assertRaises(FileNotFoundError):
                    find_pwsh()

    def test_installation_can_be_launched_in_background(self):
        script = Path(__file__).with_name('bridge.py')
        result = subprocess.run([sys.executable, '-B', str(script), '--help'], check=True,
                                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertIn(b'--background', result.stdout)
        self.assertTrue(script.with_name('start-desktop.vbs').is_file())
        self.assertTrue(script.with_name('stop-desktop.cmd').is_file())

    def test_powershell_preserves_smart_quotes(self):
        with command_input('Write-Output "O’Reilly"') as stdin:
            result = subprocess.run(command_argv(find_pwsh()), stdin=stdin,
                                    capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.decode('utf-8').strip(), 'O’Reilly')


if __name__ == '__main__':
    unittest.main()
