"""Check approval classification without executing a destructive command."""

import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import MandatoryApproval, ToolApproval
from wippen.repl.audit import audit_rows
from wippen.safety.destructive_commands import destructive_command
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.builtins import builtin_registry
from wippen.tools.child_limits import ChildTree
from wippen.tools.workspace import Workspace


def operation(command, **options):
    match = destructive_command(command, **options)
    return match.operation if match is not None else None


class DestructiveCommandTests(unittest.TestCase):
    def test_posix_wrappers_options_and_compound_commands(self):
        for command, match in (
            ("rm -f file", "rm with force"),
            ("/bin/rm -rf folder", "rm with force"),
            ("rm --force file", "rm with force"),
            ("true; /bin/rm -f file", "rm with force"),
            ("printf text && sudo -n env A=B rm -f file", "rm with force"),
            ("sudo -u builder rm -rf build", "rm with force"),
            ("command rm -rf build", "rm with force"),
            ("command -p rm -rf build", "rm with force"),
            ("printf '%s\\0' *.pyc | xargs -0 rm -f", "rm with force"),
            ("xargs -n 1 -I {} rm -f {}", "rm with force"),
            ("find . -name '*.pyc' -exec rm -f {} +", "rm with force"),
            ("find . -name '*.pyc' -exec rm -f {} \\;", "rm with force"),
            ("find . -type d -execdir git clean -fd \\;", "git clean with force"),
            ("false || git -C dir reset --hard", "git reset --hard"),
            ("env -u HOME X=y git --work-tree=dir clean -fd", "git clean with force"),
            ("printf input | git -c x.y=z push --force-with-lease=branch", "git push with force"),
            ("git push --force remote", "git push with force"),
            ("git push -f origin", "git push with force"),
            ("git push origin +branch", "git push with force"),
        ):
            with self.subTest(command=command):
                self.assertEqual(operation(command), match)

    def test_commands_inside_shell_control_flow_and_nested_scripts(self):
        for command, match in (
            ("if [ -d build ]; then rm -rf build; fi", "rm with force"),
            ("if ! rm -rf build; then echo failed; fi", "rm with force"),
            ("if true; then :; elif true; then git reset --hard; else rm -f x; fi", "git reset --hard"),
            ("if true; then :; else rm -f x; fi", "rm with force"),
            ('for f in *.pyc; do rm -f "$f"; done', "rm with force"),
            ("while read f; do rm -f \"$f\"; done < list", "rm with force"),
            ("until false; do git clean -fdx; done", "git clean with force"),
            ("case $1 in clean) rm -rf build;; esac", "rm with force"),
            ("{ rm -rf x; }", "rm with force"),
            ("(cd build && rm -rf x)", "rm with force"),
            ("! rm -rf x", "rm with force"),
            ("time rm -rf x", "rm with force"),
            ("time -p git push --force", "git push with force"),
            ('bash -c "rm -rf x"', "rm with force"),
            ("sh -c 'rm -rf x'", "rm with force"),
            ('zsh -c "rm -rf x"', "rm with force"),
            ("/bin/dash -ec 'git reset --hard'", "git reset --hard"),
            ("bash -l -o pipefail -c 'git push -f origin'", "git push with force"),
            ("sudo sh -c 'cd /srv && rm -rf cache'", "rm with force"),
            ("trap 'rm -rf $tmp' EXIT", "rm with force"),
            ("trap -- 'rm -rf $tmp' EXIT INT", "rm with force"),
            ("cat <<EOF\nit's prose\nEOF\nrm -rf build", "rm with force"),
            ("cat <<'EOF' > notes.md\ndon't\nEOF\ngit clean -f", "git clean with force"),
        ):
            with self.subTest(command=command):
                self.assertEqual(operation(command), match)

    def test_match_names_the_segment_that_matched(self):
        for command, segment in (
            ("git status && git clean -fd", "git clean -fd"),
            ("if [ -d build ]; then rm -rf build; fi", "then rm -rf build"),
            ("bash -c 'make && rm -rf dist'", "rm -rf dist"),
            ("cat <<EOF\nit's\nEOF\nrm -rf build", "rm -rf build"),
        ):
            with self.subTest(command=command):
                self.assertEqual(destructive_command(command).segment, segment)

    def test_nearby_forms_do_not_trigger(self):
        for command in (
            "rm -r folder", "rm -- -f", "git reset --soft", "git clean -n", "git push", "git push -o +option origin",
            "git push +local-remote", "grep -rf patterns file", "echo rm -rf build", "git log --force",
            "git rm -f file", "docker rm -f container", "cp -f a b", "tar -xf archive.tar",
            'printf "%s" "x; rm -f file"', "true # rm -f file", "rm -f file && 'unterminated",
            "echo 'rm -rf x'", "bash script.sh", "bash -c", "sh -n -c", "command -v rm", "command -V rm",
            "trap 'echo rm -rf x' EXIT", "trap - EXIT", "trap -p", "xargs echo rm -f", "find . -name rm -print",
            "find . -exec echo rm -f {} +", "if [ -f x ]; then echo done; fi", "cat <<EOF\nit's\nEOF\necho done",
        ):
            with self.subTest(command=command):
                self.assertIsNone(destructive_command(command))

    def test_powershell_case_aliases_and_parameter_prefixes(self):
        for name in ("Remove-Item", "ri", "del", "erase", "rd", "rmdir", "rm"):
            with self.subTest(name=name):
                self.assertEqual(operation(f'{name} "C:\\Fixture File" -fOrCe', powershell=True),
                                 "Remove-Item -Force")
        for command in (
            "rm -r -fo node_modules", "ri x -fo", "Remove-Item x -FOR", "Remove-Item x -forc",
            "Remove-Item x -Force:$true", "Remove-Item x -fo:$true",
            "if (Test-Path x) { Remove-Item x -Recurse -Force }",
            "gci | ForEach-Object { Remove-Item $_ -Force }", "gci | % {Remove-Item $_ -Force}",
            "Write-Host hi;Remove-Item -Force C:\\tmp",
        ):
            with self.subTest(command=command):
                self.assertEqual(operation(command, powershell=True), "Remove-Item -Force")
        for command in (
            "Remove-Item fixture -Recurse", "Remove-Item x -f", "Remove-Item x -Force:$false",
            "Get-ChildItem -Force; Remove-Item test", "Write-Host 'Remove-Item x -Force'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(destructive_command(command, powershell=True))
        self.assertEqual(operation("git.exe -C C:\\work reset --hard", powershell=True), "git reset --hard")
        self.assertEqual(operation("bash.exe -c 'rm -rf build'", powershell=True), "rm with force")
        self.assertEqual(destructive_command("if (Test-Path x) { ri x -fo }", powershell=True).segment, "ri x -fo")

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_powershell_binds_the_force_spellings_the_matcher_accepts(self):
        # Remove-Item deletes a read-only file only with -Force, so whether the
        # file survives shows how PowerShell bound each spelling.
        with TemporaryDirectory() as tmp:
            for switch in ("-fo", "-FOR", "-forc", "-Force:$true", "-f", "-Force:$false", ""):
                with self.subTest(switch=switch):
                    target = Path(tmp) / "read-only.txt"
                    target.write_text("fixture", encoding="utf-8")
                    os.chmod(target, stat.S_IREAD)
                    command = f"Remove-Item -LiteralPath '{target}' {switch}"
                    subprocess.run(
                        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                        capture_output=True, timeout=60, check=False,
                    )
                    removed = not target.exists()
                    if not removed:
                        os.chmod(target, stat.S_IWRITE)
                        target.unlink()
                    self.assertEqual(removed, switch in ("-fo", "-FOR", "-forc", "-Force:$true"))
                    self.assertEqual(destructive_command(command, powershell=True) is not None, removed)

    @patch("wippen.tools.shell_tool.run_command")
    def test_registry_requires_real_once_even_with_allow_rule_and_writer_wrapper(self, launch):
        launch.return_value = "Exit code: 0\nfixture"
        with TemporaryDirectory() as tmp, EventLog(Path(tmp) / "logs") as log:
            workspace = Workspace(Path(tmp))
            policy = PermissionPolicy(rules=(Rule("run_command", "allow"),))
            registry, _ = builtin_registry(workspace, log, tree=ChildTree(max_depth=2, max_concurrent=2), policy=policy)
            call = ToolCall("force", "run_command", {"command": "git status && git clean -f"})
            for approval in (ToolApproval(True, "--yes"), ToolApproval(True, "user", scope="session"),
                             ToolApproval(True, "user", scope="remembered_session")):
                result = execute_tool_batch((call,), registry, log, 1, approve=lambda _: approval)
                self.assertTrue(result.results[0].is_error)
                self.assertNotIn("Matched", result.results[0].text)
            launch.assert_not_called()
            human = Mock(return_value=ToolApproval(True, "user", scope="once"))
            accepted = execute_tool_batch((call,), registry, log, 2, approve=human)
            self.assertFalse(accepted.results[0].is_error)
            launch.assert_called_once()
            request = human.call_args.args[0]
            self.assertIsInstance(request, MandatoryApproval)
            self.assertIn("git clean with force", request.explanation)
            self.assertTrue(request.explanation.endswith("Matched: git clean -f"))
            self.assertTrue(any("destructive_command" in row and "git clean" in row for row in audit_rows(log.path, 20)))
