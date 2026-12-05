"""Check approval classification without executing a destructive command."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import MandatoryApproval, ToolApproval
from wippen.repl.audit import audit_rows
from wippen.safety.destructive_commands import destructive_operation
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.builtins import builtin_registry
from wippen.tools.child_limits import ChildTree
from wippen.tools.workspace import Workspace


class DestructiveCommandTests(unittest.TestCase):
    def test_posix_wrappers_options_and_compound_commands(self):
        for command, match in (
            ("rm -f file", "rm with force"),
            ("/bin/rm -rf folder", "rm with force"),
            ("rm --force file", "rm with force"),
            ("true; /bin/rm -f file", "rm with force"),
            ("printf text && sudo -n env A=B rm -f file", "rm with force"),
            ("false || git -C dir reset --hard", "git reset --hard"),
            ("env -u HOME X=y git --work-tree=dir clean -fd", "git clean with force"),
            ("printf input | git -c x.y=z push --force-with-lease=branch", "git push with force"),
            ("git push --force remote", "git push with force"),
            ("git push -f origin", "git push with force"),
            ("git push origin +branch", "git push with force"),
        ):
            with self.subTest(command=command):
                self.assertEqual(destructive_operation(command), match)

    def test_nearby_forms_do_not_trigger(self):
        for command in (
            "rm -r folder", "rm -- -f", "git reset --soft", "git clean -n", "git push", "git push -o +option origin", "git push +local-remote",
            'printf "%s" "x; rm -f file"', "true # rm -f file", "rm -f file && 'unterminated",
        ):
            with self.subTest(command=command):
                self.assertIsNone(destructive_operation(command))

    def test_powershell_case_and_aliases(self):
        for name in ("Remove-Item", "ri", "del", "erase", "rd", "rmdir", "rm"):
            with self.subTest(name=name):
                self.assertEqual(destructive_operation(f'{name} "C:\\Fixture File" -fOrCe', powershell=True),
                                 "Remove-Item -Force")
        self.assertIsNone(destructive_operation("Remove-Item fixture -Recurse", powershell=True))
        self.assertEqual(destructive_operation("git.exe -C C:\\work reset --hard", powershell=True), "git reset --hard")

    @patch("wippen.tools.shell_tool.run_command")
    def test_registry_requires_real_once_even_with_allow_rule_and_writer_wrapper(self, launch):
        launch.return_value = "Exit code: 0\nfixture"
        with TemporaryDirectory() as tmp, EventLog(Path(tmp) / "logs") as log:
            workspace = Workspace(Path(tmp))
            policy = PermissionPolicy(rules=(Rule("run_command", "allow"),))
            registry, _ = builtin_registry(workspace, log, tree=ChildTree(max_depth=2, max_concurrent=2), policy=policy)
            call = ToolCall("force", "run_command", {"command": "git clean -f"})
            for approval in (ToolApproval(True, "--yes"), ToolApproval(True, "user", scope="session"),
                             ToolApproval(True, "user", scope="remembered_session")):
                result = execute_tool_batch((call,), registry, log, 1, approve=lambda _: approval)
                self.assertTrue(result.results[0].is_error)
            launch.assert_not_called()
            human = Mock(return_value=ToolApproval(True, "user", scope="once"))
            accepted = execute_tool_batch((call,), registry, log, 2, approve=human)
            self.assertFalse(accepted.results[0].is_error)
            launch.assert_called_once()
            request = human.call_args.args[0]
            self.assertIsInstance(request, MandatoryApproval)
            self.assertIn("git clean", request.explanation)
            self.assertTrue(any("destructive_command" in row and "git clean" in row for row in audit_rows(log.path, 20)))
