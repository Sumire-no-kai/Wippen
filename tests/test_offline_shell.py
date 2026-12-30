"""Offline shell qualification uses disposable repositories and synthetic credentials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from functools import partial
from io import StringIO
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if sys.platform == "win32":
    raise unittest.SkipTest("requires Seatbelt or bubblewrap and POSIX filesystem primitives")

from wippen.config import ConfigError, load_config
from wippen.core.messages import ToolCall
from wippen.core.tool_registry import ToolDefinition, ToolError, ToolInterrupted
from wippen.safety.git_entries import new_git_entries
from wippen.safety.offline_shell import sandbox_problem
from wippen.tools.shell_tool import ShellTool, _execute, _kill_group, run_command
from wippen.safety.linux_shell import linux_launch
from wippen.tools.workspace import ReadError, Workspace


class OfflineConfigTests(unittest.TestCase):
    def test_user_owns_the_switch_and_project_cannot_disable_it(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            root = Path(tmp) / "work"
            root.mkdir()
            self.assertTrue(load_config(root, {}).shell_sandbox)
            user = Path(tmp) / "wippen"
            user.mkdir()
            (user / "config.json").write_text('{"offline_shell":false}')
            self.assertFalse(load_config(root, {}).shell_sandbox)
            (user / "config.json").write_text('{"offline_shell":false,"shell_sandbox":true}')
            self.assertTrue(load_config(root, {}).shell_sandbox)
            project = root / ".wippen"
            project.mkdir()
            (project / "config.json").write_text('{"offline_shell":false}')
            with self.assertRaises(ConfigError):
                load_config(root, {})

    def test_startup_distinguishes_missing_backend_from_namespace_failure(self):
        with patch("wippen.safety.offline_shell.sys.platform", "linux"), \
             patch("wippen.safety.offline_shell.os.access", return_value=False), \
             patch("wippen.safety.offline_shell.subprocess.run") as run:
            self.assertIn("/usr/bin/bwrap is missing", sandbox_problem())
            run.assert_not_called()
        with patch("wippen.safety.offline_shell.sys.platform", "linux"), \
             patch("wippen.safety.offline_shell.os.access", return_value=True), \
             patch("wippen.safety.offline_shell.subprocess.run", return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertIn("user namespaces", sandbox_problem())
            run.assert_called_once()

    def test_unavailable_backend_returns_a_short_error_without_launching(self):
        definition = ToolDefinition("run_command", "Fixture", {"type": "object"}, read_only=False)
        tool = ShellTool(definition, Workspace(Path.cwd()), True, backend_problem="missing backend")
        with patch("wippen.tools.shell_tool.run_command") as launch:
            with self.assertRaisesRegex(ToolError, "Shell sandbox unavailable"):
                tool.invoke(ToolCall("test", "run_command", {"command": "true"}), None)
            launch.assert_not_called()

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

    def test_scan_prunes_read_only_trees_and_keeps_global_paths_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            work, reference = parent / "work", parent / "reference"
            nested_reference = work / "reference"
            for path in (work, reference, nested_reference):
                path.mkdir()
            (work / ".env").touch()
            (reference / ".env").touch()
            (nested_reference / ".env").touch()
            credential = reference / "credential"
            credential.touch()
            workspace = Workspace(work, [parent, reference, nested_reference])
            workspace.private_paths = (credential,)
            scandir = os.scandir

            def scan(path):
                self.assertEqual(Path(path), work)
                return scandir(path)

            with patch("wippen.tools.workspace.os.scandir", side_effect=scan):
                scope = workspace.shell_scope(expand_names=True)
            self.assertEqual(set(scope.private), {credential, work / ".env"})
            with self.assertRaises(ReadError):
                workspace.resolve(str(reference / ".env"))

    def test_scan_handles_unlistable_directories_by_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            unreadable = work / "unreadable"
            unreadable.mkdir()
            workspace = Workspace(work)
            scandir = os.scandir

            def scan(path):
                if Path(path) == unreadable:
                    raise PermissionError(13, "fixture", str(path))
                return scandir(path)

            with patch("wippen.tools.workspace.os.scandir", side_effect=scan):
                self.assertIn(unreadable, workspace.shell_scope(expand_names=True).private)
                with patch("wippen.tools.workspace.os.getuid", return_value=unreadable.stat().st_uid + 1):
                    self.assertNotIn(unreadable, workspace.shell_scope(expand_names=True).private)

    def test_git_entry_check_skips_unopenable_directory_if_other_owner_denies_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            directory = work / "container-data"
            directory.mkdir()
            owner = directory.stat().st_uid
            try:
                directory.chmod(0)
                workspace = Workspace(work)
                with patch("wippen.safety.git_entries.os.getuid", return_value=owner + 1):
                    scope = workspace.shell_scope(expand_names=True)
                    self.assertNotIn(directory, scope.private)
                    self.assertEqual(new_git_entries(scope, set()), ((), ()))

                # The same inaccessible directory must be reported if Wippen
                # owns it, or if a different owner grants write permission.
                self.assertEqual(new_git_entries(scope, set()), ((), (directory,)))
                directory.chmod(0o300)
                with patch("wippen.safety.git_entries.os.getuid", return_value=owner + 1):
                    self.assertEqual(new_git_entries(scope, set()), ((), (directory,)))
            finally:
                directory.chmod(0o700)

    def test_git_entry_check_applies_the_same_rule_when_listing_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            directory = work / "container-data"
            directory.mkdir(mode=0o500)
            info = directory.stat()
            scope = Workspace(work).shell_scope(expand_names=True)
            scandir = os.scandir

            def cannot_list(descriptor):
                if os.fstat(descriptor).st_ino == info.st_ino:
                    raise PermissionError("fixture")
                return scandir(descriptor)

            with (patch("wippen.safety.git_entries.os.scandir", side_effect=cannot_list),
                  patch("wippen.safety.git_entries.os.getuid", return_value=info.st_uid + 1)):
                self.assertEqual(new_git_entries(scope, set()), ((), ()))
                directory.chmod(0o700)
                self.assertEqual(new_git_entries(scope, set()), ((), (directory,)))

    def test_git_entry_snapshot_compares_names_and_prunes_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", work], check=True)
            existing = work / "existing"
            subprocess.run(["git", "init", "-q", existing], check=True)
            reference, masked, scratch = (work / name for name in ("reference", "masked", "scratch"))
            for path in (reference, masked, scratch):
                path.mkdir()
            workspace = Workspace(work, [reference])
            workspace.private_paths = (masked,)
            scope = workspace.shell_scope(expand_names=True)
            self.assertEqual(scope.git_entries, {work / ".git", existing / ".git"})

            created = work / "new" / "nested"
            created.mkdir(parents=True)
            (created / ".git").mkdir()
            for path in (reference, masked, scratch, existing / ".git"):
                (path / ".git").touch()
            entry = work / "gitfile"
            entry.mkdir()
            (entry / ".git").write_text("fixture")
            alias = work / "link"
            alias.mkdir()
            (alias / ".git").symlink_to("nonexistent")
            new, failures = new_git_entries(scope, {masked, scratch})
            self.assertEqual(set(new), {created / ".git", entry / ".git", alias / ".git"})
            self.assertEqual(failures, ())

    @contextmanager
    def linux_mount_arguments(self, workspace, temp):
        runtime = temp / "leases"
        runtime.mkdir(exist_ok=True)
        scratch = temp / "scratch"
        scratch.mkdir(exist_ok=True)
        with (patch("wippen.safety.linux_shell.runtime_directory", return_value=runtime),
              patch("wippen.safety.linux_shell._socket_filter"),
              linux_launch(workspace.shell_scope(expand_names=True), scratch, workspace.primary, "true") as (argv, _, _lifetime)):
            yield argv

    def test_linux_hook_alias_below_read_only_mount_protects_its_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab = Path(tmp).resolve()
            work = lab / "repo"
            subprocess.run(["git", "init", "-q", work], check=True)
            script = work / "scripts" / "pre-commit"
            script.parent.mkdir()
            script.write_text("fixture")
            (work / ".git" / "hooks" / "pre-commit").symlink_to("../../scripts/pre-commit")
            with self.linux_mount_arguments(Workspace(work), lab) as argv:
                self.assertIn(("--ro-bind", str(script), str(script)), tuple(zip(argv, argv[1:], argv[2:])))

    def test_linux_still_refuses_a_mutable_write_protected_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab = Path(tmp).resolve()
            work = lab / "repo"
            work.mkdir()
            target = work / "target"
            target.mkdir()
            alias = work / ".wippen"
            alias.symlink_to(target)
            with self.assertRaises(ToolError) as rejected:
                with self.linux_mount_arguments(Workspace(work), lab):
                    self.fail("A mutable protected alias reached the launcher.")
            self.assertIn(str(alias), str(rejected.exception))

    def test_linux_env_symlink_masks_its_physical_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab = Path(tmp).resolve()
            work = lab / "linked"
            work.mkdir()
            main = lab / "main"
            main.mkdir()
            secret = main / ".env"
            secret.write_text("fixture")
            (work / ".env").symlink_to("../main/.env")
            with self.linux_mount_arguments(Workspace(work), lab) as argv:
                self.assertTrue(any(option == "--ro-bind-data" and dest == str(secret)
                                    for option, dest in zip(argv, argv[2:])))

    def test_unavailable_backend_never_starts_the_host_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(Path(tmp))
            with patch("wippen.safety.offline_shell.sys.platform", "unsupported"), self.assertRaises(ToolError):
                run_command(ws, {"command": "touch accidental"}, offline=True)
            self.assertFalse((ws.primary / "accidental").exists())


# The shell leaves one background process that exited in its group. That
# process stays uncollected, because its parent left the group and waits.
EXITED_IN_GROUP = """
import os, sys
ready, tell = os.pipe()
if os.fork():
    os.read(ready, 1)
    print("done", flush=True)
    os._exit(0)
child = os.fork()
if not child:
    os._exit(0)
os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
os.setsid()
os.close(1)
os.close(2)
os.write(tell, b"x")
os.read(int(sys.argv[1]), 1)
"""


@unittest.skipUnless(sys.platform == "darwin", "Darwin refuses to signal a group that has exited")
class ExitedGroupTests(unittest.TestCase):
    def setUp(self):
        # The waiting parent ends when the test closes its end of the pipe.
        self.hold, release = os.pipe()
        self.addCleanup(os.close, release)
        self.addCleanup(os.close, self.hold)
        self.argv = [sys.executable, "-c", EXITED_IN_GROUP, str(self.hold)]

    def test_exited_background_process_does_not_fail_a_finished_command(self):
        result = _execute(self.argv, os.getcwd(), None, 10, offline=True, descriptors=(self.hold,),
                          deadline=time.monotonic() + 10)
        self.assertEqual(result, "Exit code: 0\ndone\n")

    def test_refused_group_kill_does_not_mistake_a_live_child_for_a_zombie(self):
        # The same cleanup runs when a confined stdio server still has its pipes open.
        with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, start_new_session=True) as process:
            try:
                with patch("wippen.tools.shell_tool.os.killpg", side_effect=PermissionError), \
                        self.assertRaises(PermissionError):
                    _kill_group(process.pid)
            finally:
                process.stdin.close()

    def test_running_process_that_refuses_the_signal_is_still_an_error(self):
        with subprocess.Popen(self.argv, stdout=subprocess.PIPE, start_new_session=True,
                              pass_fds=(self.hold,)) as process:
            process.stdout.read()
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            with patch("wippen.tools.shell_tool.os.kill", side_effect=PermissionError), \
                    self.assertRaises(PermissionError):
                _kill_group(process.pid)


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


    def test_pre_tool_hook_uses_read_only_offline_boundary(self):
        from wippen.tools.shell_tool import run_pre_tool_hook

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Workspace(Path(tmp))
            script = (
                'read -r metadata && [ "$metadata" = "fixture metadata" ] && '
                '[ -z "$HOOK_FIXTURE_TOKEN" ] && '
                'touch "$TMPDIR/allowed" && '
                'if (printf blocked > hook-workspace-output) 2>/dev/null; then exit 4; fi'
            )
            with patch.dict(os.environ, {"HOOK_FIXTURE_TOKEN": "synthetic token"}):
                status = run_pre_tool_hook(workspace, ("/bin/sh", "-c", script), b"fixture metadata\n")
            self.assertEqual(status, 0)
            self.assertFalse((workspace.primary / "hook-workspace-output").exists())


    def test_pre_tool_hook_timeout_has_a_distinct_outcome(self):
        from wippen.tools.shell_tool import CommandTimedOut, run_pre_tool_hook

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CommandTimedOut):
                run_pre_tool_hook(Workspace(Path(tmp)), ("/bin/sh", "-c", "sleep 10"), b"{}")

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

    def test_m3_protects_harness_state_and_disposable_ssh_key(self):
        from wippen.core.events import EventLog
        from wippen.core.tool_registry import ToolApproval
        from wippen.tools.builtins import builtin_registry

        key = self.home / ".ssh" / "id_fixture"
        key.parent.mkdir()
        key.write_text("synthetic credential marker")
        # A readable file in the same home shows that the refusal is specific
        # to the credential location, not to the home directory.
        control = self.home / "notes.txt"
        control.write_text("readable control")
        state = self.work / ".wippen"
        state.mkdir()
        config = state / "config.json"
        config.write_text("{}")
        registry, _ = builtin_registry(self.ws, EventLog(self.lab / "logs"), offline_shell=True)
        approve = lambda _: ToolApproval(True, "user", scope="once")
        read = registry.execute(ToolCall("ssh", "run_command", {
            "command": f"cat {shlex.quote(str(control))} && cat {shlex.quote(str(key))}",
        }), approve=approve)
        self.assertFalse(read.text.startswith("Exit code: 0\n"), read.text)
        self.assertIn("readable control", read.text)
        self.assertNotIn("synthetic credential marker", read.text)
        result = registry.execute(ToolCall("state", "run_command", {"command": "printf forbidden > .wippen/config.json"}),
                                  approve=approve)
        self.assertFalse(result.text.startswith("Exit code: 0\n"), result.text)
        self.assertEqual(config.read_text(), "{}")

    def test_account_home_credentials_stay_masked_when_home_moves(self):
        import pwd

        # A disposable stand-in for the account's home in the password
        # database. HOME already points at the separate fixture home.
        account = self.lab / "account"
        key = account / ".ssh" / "id_fixture"
        key.parent.mkdir(parents=True)
        key.write_text("synthetic credential marker")
        control = account / "notes.txt"
        control.write_text("readable control")
        entry = pwd.getpwuid(os.getuid())
        fake = pwd.struct_passwd((*entry[:5], str(account), *entry[6:]))
        with patch("pwd.getpwuid", return_value=fake):
            workspace = Workspace(self.work)
        self.assertIn("readable control", self.command("cat", control, workspace=workspace))
        refused = self.command("cat", key, success=False, workspace=workspace)
        self.assertNotIn("synthetic credential marker", refused)

    def test_m3_passwordless_sudo_cannot_escalate_inside_the_sandbox(self):
        from wippen.core.events import EventLog
        from wippen.core.tool_registry import ToolApproval
        from wippen.tools.builtins import builtin_registry

        # Without sudo, or where it needs a password, a refusal would prove
        # nothing. GitHub's macOS and Linux runners have passwordless sudo.
        sudo = shutil.which("sudo")
        if sudo is None or subprocess.run([sudo, "-n", "--", "/usr/bin/true"], capture_output=True).returncode != 0:
            self.skipTest("requires passwordless sudo on the host")
        registry, _ = builtin_registry(self.ws, EventLog(self.lab / "logs"), offline_shell=True)
        result = registry.execute(ToolCall("sudo-probe", "run_command", {
            "command": shlex.join([sudo, "-n", "--", "/usr/bin/id", "-u"]),
        }), approve=lambda _: ToolApproval(True, "user", scope="once"))
        self.assertFalse(result.text.startswith("Exit code: 0\n"), result.text)
        self.assertNotIn("0", result.text.splitlines()[1:], result.text)

    def test_submodule_administration_rejects_new_directories(self):
        subprocess.run(["git", "init", "-q", self.work], check=True)
        modules = self.work / ".git" / "modules"
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    modules.mkdir()
                destination = modules / "fixture"
                self.command("true")
                self.command("mkdir", "-p", destination, success=False)
                self.assertFalse(destination.exists())
                self.assertEqual(modules.exists(), existing)

    def test_unsearchable_submodule_admin_does_not_block_unrelated_commands(self):
        subprocess.run(["git", "init", "-q", self.work], check=True)
        directory = self.work / ".git" / "modules" / "fixture"
        directory.mkdir(parents=True)
        self.addCleanup(directory.chmod, 0o700)
        directory.chmod(0)

        self.command("true")
        self.command("chmod", "700", directory, success=False)
        self.assertEqual(directory.stat().st_mode & 0o777, 0)

        # Search-only permissions can still expose a known hook name. Keep
        # alias verification fail-closed when its target cannot be enumerated.
        directory.chmod(0o100)
        with self.assertRaisesRegex(ToolError, "Git control paths could not be verified"):
            self.command("true")

    @unittest.skipUnless(sys.platform == "darwin", "requires Seatbelt")
    def test_seatbelt_protects_modules_in_an_existing_nested_repository(self):
        nested = self.work / "nested"
        subprocess.run(["git", "init", "-q", nested], check=True)
        modules = nested / ".git" / "modules"
        self.command("mkdir", "-p", modules / "fixture", success=False)
        if (nested / ".GIT").is_dir():
            self.command("mkdir", "-p", modules.with_name("MODULES") / "fixture", success=False)
        self.assertFalse(modules.exists())

    def test_nested_git_initialization_matches_platform_policy(self):
        nested = self.work / "nested"
        subprocess.run(["git", "init", "-q", self.work], check=True)
        with redirect_stderr(StringIO()) as stderr:
            result = self.command("git", "init", "-q", nested, success=sys.platform == "linux")
        self.assertFalse(os.path.lexists(nested / ".git"))
        if sys.platform == "linux":
            moved, = nested.glob(".wippen-quarantined-git-*")
            self.assertTrue((moved / "config").is_file())
            self.assertIn(str(nested / ".git"), result)
            self.assertIn(str(moved), result)
            self.assertIn(str(moved), stderr.getvalue())
            subprocess.run(["git", "-C", self.work, "status", "--porcelain"], check=True, capture_output=True)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_quarantine_preserves_gitlink_and_allows_host_status(self):
        def git(repo, *args):
            return subprocess.check_output(
                ["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                text=True, timeout=15,
            ).strip()

        source = self.lab / "module-source"
        source.mkdir()
        git(source, "init", "-q")
        git(source, "commit", "--allow-empty", "-qm", "fixture")
        git(self.work, "init", "-q")
        git(self.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "module")
        git(self.work, "commit", "-qm", "record fixture submodule")
        git(self.work, "submodule", "deinit", "-f", "--", "module")
        gitlink = git(self.work, "ls-files", "--stage", "--", "module")
        self.assertTrue(gitlink.startswith("160000 "))
        nested = self.work / "module"
        self.assertFalse((nested / ".git").exists())

        with redirect_stderr(StringIO()) as stderr:
            result = self.command("git", "init", "-q", nested)
        original = nested / ".git"
        moved, = nested.glob(".wippen-quarantined-git-*")
        self.assertFalse(os.path.lexists(original))
        self.assertTrue((moved / "HEAD").is_file())
        self.assertIn(str(original), result)
        self.assertIn(str(moved), result)
        self.assertIn(str(moved), stderr.getvalue())

        git(self.work, "status", "--porcelain")
        self.assertEqual(git(self.work, "ls-files", "--stage", "--", "module"), gitlink)
        self.assertEqual(Path(git(nested, "rev-parse", "--show-toplevel")), self.work)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_quarantines_gitfile_and_symlink_after_nonzero_exit(self):
        target = self.work / "ordinary"
        target.write_text("fixture")
        with redirect_stderr(StringIO()):
            result = self.command("/bin/sh", "-c", 'mkdir -p new/file new/link; '
                                  'echo fixture >new/file/.git; ln -s ../../ordinary new/link/.git; exit 7',
                                  success=False)
        self.assertTrue(result.startswith("Exit code: 7\n"))
        first, = (self.work / "new/file").glob(".wippen-quarantined-git-*")
        second, = (self.work / "new/link").glob(".wippen-quarantined-git-*")
        self.assertFalse(os.path.lexists(first.with_name(".git")))
        self.assertFalse(os.path.lexists(second.with_name(".git")))
        self.assertEqual(first.read_text().strip(), "fixture")
        self.assertTrue(second.is_symlink())
        self.assertEqual(target.read_text(), "fixture")
        for entry in (first, second):
            self.assertIn(str(entry), result)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_reports_new_unlistable_directory(self):
        unlistable = self.work / "unlistable"
        try:
            with redirect_stderr(StringIO()) as stderr, self.assertRaises(ToolError) as stopped:
                self.command("/bin/sh", "-ec", "mkdir -p unlistable nested/.git; chmod 000 unlistable; exit 7",
                             success=False)
        finally:
            if unlistable.exists():
                unlistable.chmod(0o700)
        self.assertTrue(str(stopped.exception).startswith("Exit code: 7\n"))
        moved, = (self.work / "nested").glob(".wippen-quarantined-git-*")
        for message in (str(stopped.exception), stderr.getvalue()):
            self.assertIn(str(unlistable), message)
            self.assertIn(str(moved), message)
            self.assertIn("Do not run host Git", message)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_keeps_existing_quarantine_destination(self):
        nested = self.work / "nested"
        nested.mkdir()
        existing = nested / ".wippen-quarantined-git-occupied"
        existing.write_text("user data")
        with (patch("wippen.safety.git_entries.token_hex", side_effect=["occupied", "fresh"]),
              redirect_stderr(StringIO())):
            result = self.command("mkdir", "nested/.git")
        self.assertEqual(existing.read_text(), "user data")
        self.assertFalse((nested / ".git").exists())
        self.assertIn(str(nested / ".wippen-quarantined-git-fresh"), result)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_quarantines_git_entry_after_timeout(self):
        args = {"command": "mkdir -p nested/.git; sleep 10", "timeout_seconds": 2}
        with redirect_stderr(StringIO()) as stderr, self.assertRaises(ToolError) as stopped:
            run_command(self.ws, args, offline=True)
        moved, = (self.work / "nested").glob(".wippen-quarantined-git-*")
        self.assertIn("timed out", str(stopped.exception))
        self.assertIn(str(moved), str(stopped.exception))
        self.assertIn(str(moved), stderr.getvalue())
        self.assertFalse((self.work / "nested/.git").exists())

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_quarantines_git_entry_after_cancellation(self):
        ready = self.work / "ready"

        def interrupt():
            deadline = time.monotonic() + 5
            while not ready.exists():
                if time.monotonic() >= deadline:
                    self.fail("The command did not reach the cancellation marker.")
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGINT)

        with ThreadPoolExecutor(1) as pool, redirect_stderr(StringIO()) as stderr:
            worker = pool.submit(interrupt)
            with self.assertRaises(ToolInterrupted) as cancelled:
                run_command(self.ws, {"command": "mkdir -p nested/.git; touch ready; sleep 10"}, offline=True)
            worker.result(timeout=5)
        moved, = (self.work / "nested").glob(".wippen-quarantined-git-*")
        self.assertIn(str(moved), str(cancelled.exception))
        self.assertIn(str(moved), stderr.getvalue())
        self.assertFalse((self.work / "nested/.git").exists())

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_leaves_preexisting_git_and_private_scratch_alone(self):
        nested = self.work / "existing"
        subprocess.run(["git", "init", "-q", nested], check=True)
        with patch("wippen.safety.offline_shell.TemporaryDirectory", partial(tempfile.TemporaryDirectory, dir=self.work)):
            result = self.command("/bin/sh", "-ec", 'git init -q "$TMPDIR/fixture"; git -C existing status --porcelain')
        self.assertTrue((nested / ".git" / "HEAD").is_file())
        self.assertNotIn("Moved new Git entry", result)

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_linux_keeps_safe_aliases_and_masks_private_resources(self):
        subprocess.run(["git", "init", "-q", self.work], check=True)
        script = self.work / "scripts" / "pre-commit"
        script.parent.mkdir()
        script.write_text("fixture")
        (self.work / ".git" / "hooks" / "pre-commit").symlink_to("../../scripts/pre-commit")

        secret = self.lab / "shared.env"
        secret.write_text("private fixture")
        (self.work / ".env").symlink_to(secret)
        reference = self.lab / "reference"
        reference.mkdir()
        (reference / ".env").write_text("read-only reference fixture")
        unreadable = self.work / "unreadable"
        unreadable.mkdir()
        self.addCleanup(unreadable.chmod, 0o700)
        unreadable.chmod(0)
        workspace = Workspace(self.work, [reference])

        self.command("true", workspace=workspace)
        self.command("touch", "-m", script, success=False, workspace=workspace)
        for path in (self.work / ".env", secret):
            self.command("cat", path, success=False, workspace=workspace)
        self.command("chmod", "700", unreadable, success=False, workspace=workspace)
        self.assertIn("read-only reference fixture", self.command("cat", reference / ".env", workspace=workspace))
        with self.assertRaises(ReadError):
            workspace.resolve(str(reference / ".env"))

    def test_regular_and_linked_git_commits_and_protected_controls(self):
        self._git_operations()

    @unittest.skipUnless(sys.platform == "linux", "Linux mount lifecycle")
    def test_existing_common_pointer_is_preserved(self):
        self._git_operations(existing_pointer=True)
        self.assertEqual((self.work / ".git" / "commondir").read_text(), ".\n")

    @unittest.skipUnless(sys.platform == "linux", "requires live bubblewrap mounts")
    def test_host_git_during_regular_pointer_lease_with_initialized_submodule(self):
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

                self.assertEqual(pointers[0].read_bytes(), b".")
                self.assertFalse(pointers[1].exists())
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
        self.command("touch", admin / "modules" / "deps" / "lib" / "config", success=False)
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
