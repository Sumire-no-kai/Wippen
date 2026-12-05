"""Native command runner tests using only temporary local fixtures."""

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wippen.core.tool_registry import ToolError
from wippen.tools.shell_tool import run_command
from wippen.tools.workspace import TEXT_LIMIT, Workspace


@unittest.skipUnless(sys.platform == "win32", "requires Windows PowerShell and Job Objects")
class WindowsShellTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = Workspace(self.root)

    def test_filters_keys_even_when_the_config_requested_confinement(self):
        with patch.dict(os.environ, {"WIPPEN_FIXTURE_API_KEY": "secret", "WIPPEN_FIXTURE_API_TOKEN": "secret",
                                     "WIPPEN_FIXTURE_VISIBLE": "kept"}):
            output = run_command(self.workspace, {"command": (
                "if ($env:WIPPEN_FIXTURE_API_KEY -or $env:WIPPEN_FIXTURE_API_TOKEN) { exit 14 }; "
                "[Console]::Write($env:WIPPEN_FIXTURE_VISIBLE)"
            )}, offline=True)
        self.assertEqual(output, "Exit code: 0\nkept")

    def test_supervisor_does_not_start_through_the_virtual_environment_launcher(self):
        redirector = self.root / "Scripts" / "python.exe"
        with patch.object(sys, "executable", str(redirector)):
            output = run_command(self.workspace, {"command": "[Console]::Write('in the job')"})
        self.assertEqual(output, "Exit code: 0\nin the job")

    def test_non_ascii_output_reaches_wippen_as_utf8(self):
        # The hosted runners use an English code page, so without UTF-8 output these characters arrive as '?'.
        output = run_command(self.workspace, {"command": "[Console]::Write('é 中文 '); Write-Output 'café 数据'"})
        self.assertTrue(output.startswith("Exit code: 0\né 中文 café 数据"), output)
        self.assertNotIn("CLIXML", output)

    def test_errors_are_plain_text(self):
        output = run_command(self.workspace, {"command": "Get-Item -LiteralPath 'missing-wippen-fixture'"})
        self.assertIn("missing-wippen-fixture", output)
        self.assertNotIn("CLIXML", output)

    def test_reports_exit_and_truncates_merged_output(self):
        output = run_command(self.workspace, {"command": (
            f"[Console]::Write('head'); [Console]::Write('x' * {TEXT_LIMIT}); "
            "[Console]::Error.Write('tail'); exit 7"
        )})
        self.assertTrue(output.startswith("Exit code: 7\nhead"), output[:80])
        self.assertIn("[Omitted 8 output bytes", output)
        self.assertTrue(output.endswith("tail"), output[-80:])

    def test_times_out_a_blocked_command(self):
        with self.assertRaisesRegex(ToolError, "timed out after 1 seconds"):
            run_command(self.workspace, {"command": "Start-Sleep -Seconds 20", "timeout_seconds": 1})

    def test_cancellation_stops_the_process_tree(self):
        from ctypes import WinDLL, wintypes

        fixture = self.root / "children.py"
        fixture.write_text(
            "import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
            "path = pathlib.Path('child.pid')\n"
            "path.with_suffix('.tmp').write_text(str(child.pid))\n"
            "path.with_suffix('.tmp').replace(path)\n"
            "time.sleep(20)\n",
            encoding="utf-8",
        )
        kernel = WinDLL("kernel32", use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
        open_process.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = wintypes.HANDLE, wintypes.DWORD
        wait.restype = wintypes.DWORD
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        handle = None

        def cancelled():
            nonlocal handle
            marker = self.root / "child.pid"
            if marker.exists():
                handle = open_process(0x100000, False, int(marker.read_text()))
                self.assertTrue(handle)
            return bool(handle)

        interpreter = sys.executable.replace("'", "''")
        try:
            with self.assertRaises(KeyboardInterrupt):
                run_command(self.workspace, {"command": f"& '{interpreter}' '.\\children.py'", "timeout_seconds": 12},
                            cancelled=cancelled)
            self.assertEqual(wait(handle, 3000), 0)
        finally:
            if handle:
                close(handle)
