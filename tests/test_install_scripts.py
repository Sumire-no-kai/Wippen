"""Run the platform installer against a fake uv without downloading software."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
_UV_FIXTURE = """
import json, os, sys
with open(os.environ['WIPPEN_FIXTURE_CALLS'], 'a', encoding='utf-8') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1:] == ['tool', 'dir']:
    print(os.environ['WIPPEN_FIXTURE_TOOL_ROOT'])
"""


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        directory = self.root / "a tools directory"
        directory.mkdir()
        self.calls = self.root / "calls.jsonl"
        uv_script = self.root / "fake.py"
        uv_script.write_text(_UV_FIXTURE, encoding="utf-8")
        self.marker = directory / ".wippen-install"
        if os.name == "nt":
            uv = self.root / "uv.cmd"
            uv.write_bytes(b'@echo off\r\n"%WIPPEN_FIXTURE_PYTHON%" "%WIPPEN_FIXTURE_UV%" %*\r\n')
            self.command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", str(ROOT / "install.ps1")]
        else:
            uv = self.root / "uv"
            uv.write_text('#!/bin/sh\nexec "$WIPPEN_FIXTURE_PYTHON" "$WIPPEN_FIXTURE_UV" "$@"\n', encoding="utf-8")
            uv.chmod(0o700)
            self.command = ["sh", str(ROOT / "install.sh")]
        self.environment = {
            **os.environ,
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "WIPPEN_FIXTURE_PYTHON": sys.executable,
            "WIPPEN_FIXTURE_UV": str(uv_script),
            "WIPPEN_FIXTURE_CALLS": str(self.calls),
            "WIPPEN_FIXTURE_TOOL_ROOT": str(directory),
            "WIPPEN_VERSION": "",
        }

    def _run(self, version):
        return subprocess.run(self.command, env={**self.environment, "WIPPEN_VERSION": version},
                              cwd=self.root, capture_output=True, text=True, timeout=30)

    def test_reinstall_upgrades_and_replaces_the_recorded_pin(self):
        for pin in ("0.1.0b2", ""):
            with self.subTest(pin=pin):
                result = self._run(pin)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("run wippen", result.stdout)
                requirement = f"wippen=={pin}" if pin else "wippen"
                self.assertEqual(self.marker.read_text().splitlines(), ["wippen-installer-v1", requirement])
                calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
                self.assertEqual(calls[-3:], [
                    ["tool", "install", "--no-config", "--default-index", "https://pypi.org/simple", "--upgrade",
                     "--managed-python", "--python", "3.13", "--prerelease", "if-necessary", requirement],
                    ["tool", "dir"], ["tool", "update-shell"],
                ])

    def test_invalid_pin_does_not_invoke_uv(self):
        result = self._run("--help")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exact version", result.stderr)
        self.assertFalse(self.calls.exists())
