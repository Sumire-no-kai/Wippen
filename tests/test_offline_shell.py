"""Offline shell qualification uses disposable repositories and synthetic credentials."""

import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from wippen.config import ConfigError, load_config
from wippen.core.tool_registry import ToolError
from wippen.tools.shell_tool import run_command
from wippen.tools.workspace import Workspace


class OfflineConfigTests(unittest.TestCase):
    def test_user_owns_the_switch_and_project_cannot_disable_it(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            root = Path(tmp) / "work"
            root.mkdir()
            self.assertFalse(load_config(root, {}).offline_shell)
            user = Path(tmp) / "wippen"
            user.mkdir()
            (user / "config.json").write_text('{"offline_shell":true}')
            self.assertTrue(load_config(root, {}).offline_shell)
            project = root / ".wippen"
            project.mkdir()
            (project / "config.json").write_text('{"offline_shell":false}')
            with self.assertRaises(ConfigError):
                load_config(root, {})

    def test_unavailable_backend_never_starts_the_host_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(Path(tmp))
            with patch("wippen.safety.offline_shell.sys.platform", "unsupported"), self.assertRaises(ToolError):
                run_command(ws, {"command": "touch accidental"}, offline=True)
            self.assertFalse((ws.primary / "accidental").exists())


@unittest.skipUnless(os.getenv("WIPPEN_TEST_SANDBOX") == "1", "requires an enabled operating-system sandbox")
class OfflineShellTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Path(tmp.name).resolve()
        self.work = self.lab / "work"
        self.home = self.lab / "home"
        self.work.mkdir()
        self.home.mkdir()
        self.runner_home = Path.home()
        env = patch.dict(os.environ, {"HOME": str(self.home), "WIPPEN_MARKER": "synthetic"})
        env.start()
        self.addCleanup(env.stop)
        self.ws = Workspace(self.work)

    def command(self, *args, success=True, workspace=None):
        result = run_command(workspace or self.ws, {"command": shlex.join(map(str, args))}, offline=True)
        self.assertEqual(result.startswith("Exit code: 0\n"), success, result)
        return result

    def test_workspace_private_temp_home_tool_and_outside_write(self):
        script = self.home / "bin-tool"
        script.write_text('#!/bin/sh\nprintf ready')
        script.chmod(0o700)
        self.assertIn("ready", self.command(script))
        self.command("touch", self.work / "ok")
        self.command("touch", self.lab / "outside", success=False)
        result = self.command("/bin/sh", "-ec", 'test -z "${WIPPEN_MARKER+x}"; touch "$TMPDIR/example"; echo "$TMPDIR"')
        self.assertFalse(Path(result.splitlines()[-1]).exists())

    def test_nested_grants_private_parent_alias_and_live_network(self):
        reference = self.work / "reference"
        reference.mkdir()
        self.ws = Workspace(self.work, [self.lab, reference])
        self.command("touch", self.work / "ok")
        self.command("touch", reference / "denied", success=False)
        actual = self.lab / "physical"
        (actual / "gh").mkdir(parents=True)
        secret = actual / "gh" / "hosts.yml"
        secret.write_text("synthetic marker")
        (self.home / ".config").symlink_to(actual)
        self.command("cat", secret, success=False)
        (self.work / ".env").write_text("synthetic marker")
        self.command("cat", self.work / ".env", success=False)
        (self.work / ".env.example").write_text("template")
        self.assertIn("template", self.command("cat", self.work / ".env.example"))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port)):
                pass
            self.command(sys.executable, "-c", f"import socket;socket.create_connection(('127.0.0.1',{port}),1)", success=False)

    def test_regular_and_linked_git_commits_and_protected_controls(self):
        git = shutil.which("git")
        def host(*args):
            return subprocess.check_output([git, "-C", str(self.work), *args], text=True).strip()
        host("init", "-q")
        host("config", "user.name", "Fixture")
        host("config", "user.email", "fixture@example.invalid")
        (self.work / "first").write_text("one")
        self.command(git, "add", "first")
        self.command(git, "commit", "-qm", "first")
        linked = self.lab / "linked"
        host("worktree", "add", "-q", "-b", "test-linked", str(linked))
        # Git keeps the linked checkout's index and shared objects outside the
        # checkout. The test grants that administration tree explicitly.
        linked_ws = Workspace(linked, writable=[self.work / ".git"])
        (linked / "second").write_text("two")
        self.command(git, "add", "second", workspace=linked_ws)
        self.command(git, "commit", "-qm", "second", workspace=linked_ws)
        self.assertEqual(host("log", "-1", "--format=%s", "test-linked"), "second")
        for ws in (self.ws, linked_ws):
            for name in ("config", "config.worktree", "hooks/test-hook"):
                self.command("touch", self.work / ".git" / name, workspace=ws, success=False)

    def test_timeout_and_background_cleanup(self):
        marker = self.work / "late"
        with self.assertRaisesRegex(ToolError, "timed out"):
            run_command(self.ws, {"command": "sleep 2; touch late", "timeout_seconds": 1}, offline=True)
        self.command("/bin/sh", "-c", "(sleep 1; touch late) >/dev/null 2>&1 &")
        time.sleep(1.2)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.getenv("WIPPEN_TEST_KEYRING") == "1", "requires a disposable native keyring")
    def test_native_keyring_cannot_read_a_saved_fixture(self):
        from uuid import uuid4
        from wippen.credentials import _credential_store

        # Use a unique item in the runner's disposable native store. The macOS
        # Python backend ignores a per-call keychain path in its current release.
        # Security.framework locates this disposable account's keychain search
        # list under its real home. Other tests use a synthetic home.
        saved_home = patch.dict(os.environ, {"HOME": str(self.runner_home)})
        saved_home.start()
        self.addCleanup(saved_home.stop)
        self.ws = Workspace(self.work)
        service = f"wippen-fixture-{uuid4()}"
        if sys.platform == "darwin":
            chain = os.environ["WIPPEN_FIXTURE_KEYCHAIN"]
            query = ["-s", service, "-a", "fixture"]
            subprocess.run(["/usr/bin/security", "add-generic-password", *query,
                            "-w", "fixture-value", "-A", chain], check=True, timeout=10)
            self.addCleanup(subprocess.run, ["/usr/bin/security", "delete-generic-password", *query, chain],
                            check=True, timeout=10)
        else:
            store = _credential_store()
            store.set_password(service, "fixture", "fixture-value")
            self.addCleanup(store.delete_password, service, "fixture")
        probe = """
import sys
from keyring.errors import KeyringError
if sys.platform == "darwin":
    import ctypes
    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    security.SecKeychainSetUserInteractionAllowed(False)
    from keyring.backends.macOS import Keyring
else:
    from keyring.backends.SecretService import Keyring
try:
    value = Keyring().get_password(sys.argv[1], "fixture")
except (KeyringError, RuntimeError) as exc:
    print("read denied", type(exc).__name__)
else:
    print("read succeeded" if value == "fixture-value" else "no value")
"""
        args = [sys.executable, "-c", probe, service]
        self.assertEqual(subprocess.check_output(args, text=True, timeout=15).strip(), "read succeeded")
        result = self.command(*args)
        print(f"native store: outside read succeeded; inside {result.splitlines()[-1]}")
        self.assertRegex(result, r"(read denied.*|no value)\s*$")
