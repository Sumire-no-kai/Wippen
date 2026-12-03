"""Offline shell qualification uses disposable repositories and synthetic credentials."""

from concurrent.futures import ThreadPoolExecutor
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

    def test_empty_git_common_pointer_is_not_a_usable_mount_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            pointer = Path(tmp) / ".git" / "commondir"
            pointer.touch()
            failed = subprocess.run(["git", "-C", tmp, "status", "--porcelain"],
                                    capture_output=True, env={**os.environ, "LC_ALL": "C"})
            self.assertEqual(failed.returncode, 128)
            self.assertIn(b"commondir", failed.stderr)
            pointer.unlink()
            subprocess.run(["git", "-C", tmp, "status", "--porcelain"], check=True)

    def test_a_one_way_gitfile_cannot_grant_an_external_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work = base / "work"
            work.mkdir()
            common = base / "external"
            admin = common / "worktrees" / "trial"
            admin.mkdir(parents=True)
            for name in ("objects", "refs"):
                (common / name).mkdir()
            (common / "HEAD").write_text("ref: refs/heads/main")
            (admin / "HEAD").write_text("ref: refs/heads/trial")
            (admin / "commondir").write_text("../..")
            (admin / "gitdir").write_text(str(base / "another" / ".git"))
            (work / ".git").write_text(f"gitdir: {admin}")
            self.assertEqual(Workspace(work).shell_scope().writable, (work,))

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
        self._git_operations()

    @unittest.skipUnless(sys.platform == "linux", "Linux mount lifecycle")
    def test_existing_common_pointer_is_preserved(self):
        self._git_operations(existing_pointer=True)
        self.assertEqual((self.work / ".git" / "commondir").read_text(), ".\n")

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_host_git_during_regular_and_submodule_pointer_leases(self):
        def git(repo, *args):
            return subprocess.check_output(
                ["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                text=True, timeout=15,
            ).strip()

        source = self.lab / "module-source"
        source.mkdir()
        git(source, "init", "-q")
        git(source, "commit", "--allow-empty", "-qm", "module")
        git(self.work, "init", "-q")
        git(self.work, "config", "fixture.marker", "present")
        git(self.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "deps/lib")
        git(self.work, "commit", "-qm", "include module")
        linked = self.lab / "linked"
        git(self.work, "worktree", "add", "-qb", "linked", str(linked))
        linked_pointer = Path(git(linked, "rev-parse", "--absolute-git-dir")) / "commondir"
        linked_before = (linked_pointer.stat().st_ino, linked_pointer.read_bytes())
        admin = self.work / ".git"
        pointers = (admin / "commondir", admin / "modules" / "deps" / "lib" / "commondir")
        for pointer in pointers:
            self.assertFalse(pointer.exists())

        sync = self.lab / "signals"
        sync.mkdir()
        self.ws = Workspace(self.work, writable=[sync])
        script = 'touch "$1/ready"; while [ ! -f "$1/done" ]; do sleep 0.02; done'
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(self.command, "/bin/sh", "-ec", script, "fixture", sync)
            try:
                deadline = time.monotonic() + 8
                while not (sync / "ready").exists():
                    if run.done():
                        run.result()
                    if time.monotonic() >= deadline:
                        self.fail("The sandbox did not reach its ready marker.")
                    time.sleep(0.02)

                for pointer in pointers:
                    self.assertEqual(pointer.read_bytes(), b".")
                self.assertEqual((linked_pointer.stat().st_ino, linked_pointer.read_bytes()), linked_before)
                self.assertEqual(git(self.work, "status", "--porcelain"), "")
                self.assertEqual(git(self.work / "deps/lib", "status", "--porcelain"), "")
                self.assertEqual(git(self.work, "rev-parse", "--git-common-dir"), str(admin))
                origin = git(self.work, "config", "--local", "--show-origin", "--get", "fixture.marker")
                self.assertEqual(origin.split(), [f"file:{admin}/config", "present"])
                (self.work / "new").write_text("host edit")
                git(self.work, "add", "new")
                git(self.work, "commit", "-qm", "host commit during sandbox")
                self.assertEqual(git(self.work, "log", "-1", "--format=%s"), "host commit during sandbox")
                self.assertIn(f"worktree {linked}", git(self.work, "worktree", "list", "--porcelain"))
            finally:
                (sync / "done").touch()
            run.result(timeout=8)
        for pointer in pointers:
            self.assertFalse(pointer.exists())
        self.assertEqual((linked_pointer.stat().st_ino, linked_pointer.read_bytes()), linked_before)
        self.assertEqual(git(self.work, "rev-parse", "--git-common-dir"), ".git")
        self.assertEqual(git(self.work, "status", "--porcelain"), "")

    def _git_operations(self, existing_pointer=False):
        git = shutil.which("git")
        def host(*args):
            return subprocess.check_output([git, "-C", str(self.work), *args], text=True).strip()
        host("init", "-q")
        if existing_pointer:
            (self.work / ".git" / "commondir").write_text(".\n")
        host("config", "user.name", "Fixture")
        host("config", "user.email", "fixture@example.invalid")
        (self.work / "first").write_text("one")
        self.command(git, "add", "-A")
        self.assertEqual(host("diff", "--cached", "--name-only"), "first")
        self.command(git, "commit", "-qm", "first")
        for branch in ("config", "feature/config", "hooks", "gitdir"):
            self.command(git, "branch", branch)
        self.command(git, "tag", "config")
        linked = self.lab / "linked"
        host("worktree", "add", "-q", "-b", "test-linked", str(linked))
        linked_ws = Workspace(linked)
        (linked / "second").write_text("two")
        self.command(git, "add", "second", workspace=linked_ws)
        self.command(git, "commit", "-qm", "second", workspace=linked_ws)
        self.assertEqual(host("log", "-1", "--format=%s", "test-linked"), "second")
        private_admin = Path(subprocess.check_output([git, "-C", linked, "rev-parse", "--absolute-git-dir"], text=True).strip())
        self.command("touch", private_admin / "config.worktree", workspace=linked_ws, success=False)
        self.command("touch", linked / ".git", workspace=linked_ws, success=False)
        self.command("mv", self.work / ".git", self.work / "renamed", success=False)
        for ws in (self.ws, linked_ws):
            for name in ("config", "config.worktree", "hooks/test-hook"):
                self.command("touch", self.work / ".git" / name, workspace=ws, success=False)

    @unittest.skipUnless(sys.platform == "linux", "Linux host mount targets")
    def test_concurrent_shells_hold_the_same_missing_target(self):
        target = self.work / "protected"
        self.ws.protected_write = (target,)

        def start(pool, name):
            argv = ["/bin/sh", "-ec", f"touch {name}.ready; while [ ! -f {name}.done ]; do sleep 0.02; done"]
            future = pool.submit(self.command, *argv)
            deadline = time.monotonic() + 8
            while not (self.work / f"{name}.ready").exists():
                if future.done():
                    future.result()
                if time.monotonic() >= deadline:
                    self.fail("The sandbox did not reach its ready marker.")
                time.sleep(0.02)
            return future

        with ThreadPoolExecutor(2) as pool:
            try:
                first = start(pool, "first")
                second = start(pool, "second")
                self.assertEqual(target.read_bytes(), b"")
                (self.work / "first.done").touch()
                first.result(timeout=8)
                self.assertEqual(target.read_bytes(), b"")
            finally:
                (self.work / "first.done").touch()
                (self.work / "second.done").touch()
            second.result(timeout=8)
        self.assertFalse(target.exists())

    def test_repository_in_private_temporary_directory(self):
        self.command("/bin/sh", "-ec", 'git init -q "$TMPDIR/fixture"; git -C "$TMPDIR/fixture" status --porcelain')

    def test_nested_protected_ancestors_stay_in_place(self):
        first = self.work / "cache"
        second = first / "project"
        state = second / "state"
        second.mkdir(parents=True)
        self.ws.protected_write = (state,)
        self.command("touch", state, success=False)
        for parent in (second, first):
            self.command("mv", parent, parent.with_name("renamed"), success=False)
            self.assertTrue(parent.is_dir())
        self.assertFalse(state.exists())

    def test_timeout_and_background_cleanup(self):
        with self.assertRaisesRegex(ToolError, "timed out"):
            run_command(self.ws, {"command": "sleep 2; touch late-timeout", "timeout_seconds": 1}, offline=True)
        self.command("/bin/sh", "-c", "(sleep 1; touch late-background) >/dev/null 2>&1 &")
        time.sleep(1.2)
        self.assertFalse((self.work / "late-timeout").exists())
        self.assertFalse((self.work / "late-background").exists())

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
import os
import sys
from keyring.errors import KeyringError
denied = (KeyringError, RuntimeError)
if sys.platform == "darwin":
    import ctypes
    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    security.SecKeychainSetUserInteractionAllowed(False)
    from keyring.backends.macOS import Keyring
else:
    from keyring.backends.SecretService import Keyring
    from secretstorage.exceptions import SecretServiceNotAvailableException
    # Supply the known fixture bus address on both sides. This verifies the
    # socket boundary even if a process already knows the session address.
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = sys.argv[2]
    denied += (SecretServiceNotAvailableException, PermissionError)
try:
    value = Keyring().get_password(sys.argv[1], "fixture")
except denied as exc:
    print("read denied", type(exc).__name__)
else:
    print("read succeeded" if value == "fixture-value" else "no value")
"""
        args = [sys.executable, "-c", probe, service]
        if sys.platform == "linux":
            args.append(os.environ["DBUS_SESSION_BUS_ADDRESS"])
        self.assertEqual(subprocess.check_output(args, text=True, timeout=15).strip(), "read succeeded")
        result = self.command(*args)
        print(f"native store: outside read succeeded; inside {result.splitlines()[-1]}")
        self.assertRegex(result, r"(read denied.*|no value)\s*$")
