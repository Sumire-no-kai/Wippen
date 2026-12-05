"""Run the platform installer against a fake uv without downloading software."""

import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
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

    def test_installer_managed_update_invokes_uv_and_keeps_pins(self):
        install = self._run("")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.calls.unlink()
        prefix = self.marker.parent / "wippen"
        prefix.mkdir()
        (prefix / "uv-receipt.toml").touch()
        driver = self.root / "update.py"
        driver.write_text("""
import sys
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import Mock, patch
from wippen import release
prefix, ready, finish = map(Path, sys.argv[1:])
with patch.object(sys, 'prefix', str(prefix)), patch.object(release, 'distribution', return_value=Mock(version='0.1.0b2')):
    code = release.update([])
ready.touch()
if code == 0 and sys.platform == 'win32':
    deadline = monotonic() + 15
    while not finish.exists() and monotonic() < deadline:
        sleep(.03)
raise SystemExit(code)
""", encoding="utf-8")
        state = self.root / "state"
        environment = {**self.environment, "PYTHONPATH": str(ROOT), "XDG_STATE_HOME": str(state)}
        ready, finish = self.root / "ready", self.root / "finish"
        command = [sys.executable, str(driver), str(prefix), str(ready), str(finish)]

        def wait_for(path):
            deadline = monotonic() + 15
            while not path.exists() and monotonic() < deadline:
                sleep(.03)
            self.assertTrue(path.exists(), f"Expected {path.name}")

        with subprocess.Popen(command, env=environment, cwd=self.root, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                wait_for(ready)
                if os.name == "nt":
                    self.assertFalse(self.calls.exists(), "uv must wait for the updating process to exit")
            finally:
                finish.touch()
                output, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, output + error)
        if os.name == "nt":
            log = state / "wippen" / "update.log"
            deadline = monotonic() + 15
            while monotonic() < deadline:
                if log.exists() and "The update finished with exit code 0." in log.read_text(encoding="utf-8"):
                    break
                sleep(.03)
            else:
                self.fail(log.read_text(encoding="utf-8") if log.exists() else "The updater did not create its log")
        self.assertEqual(json.loads(self.calls.read_text()), [
            "tool", "upgrade", "--no-config", "--default-index", "https://pypi.org/simple", "--prerelease", "if-necessary", "wippen",
        ])
        self.calls.unlink()
        self.marker.write_text("wippen-installer-v1\nwippen==0.1.0b2\n")
        result = subprocess.run(command, env=environment, cwd=self.root, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pinned to 0.1.0b2", result.stdout)
        self.assertFalse(self.calls.exists())


    @unittest.skipUnless(os.name == "nt", "requires native Windows launchers")
    def test_waits_for_the_console_launcher_through_a_venv_redirector(self):
        from venv import EnvBuilder

        from pip._vendor.distlib.scripts import ScriptMaker

        venv = self.root / "venv"
        EnvBuilder().create(venv)
        probe = self.root / "update_probe.py"
        probe.write_text("""
import json, os, sys
from pathlib import Path
from wippen import windows_update as update

def main():
    handles = [update._open(update._PROCESS_ACCESS, False, os.getpid())]
    try:
        update._append_launcher_handles(handles, Path(sys.prefix))
        print(json.dumps([update._process_image(handle).name.lower() for handle in handles]))
    finally:
        for handle in handles:
            update._close(handle)
""", encoding="utf-8")
        script = ScriptMaker(None, str(self.root))
        script.executable = str(venv / "Scripts" / "python.exe")
        script.variants = {""}
        launcher, = script.make("wippen = update_probe:main")
        result = subprocess.run([launcher], cwd=self.root, capture_output=True, text=True, timeout=30,
                                env={**self.environment, "PYTHONPATH": os.pathsep.join(map(str, (self.root, ROOT)))})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["python.exe", "python.exe", "wippen.exe"])
