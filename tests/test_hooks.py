"""Hooks may veto an admitted proposal and never authorize it."""

from contextlib import contextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from wippen.config import ConfigError, load_config
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolError, ToolRegistry, Tool, ToolDefinition
from wippen.repl.audit import audit_rows
from wippen.safety.hook_settings import PreToolHook, choose_hooks
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.builtins import builtin_registry
from wippen.tools.hooks import pre_tool_check
from wippen.tools.workspace import Workspace


class HookTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve()
        self.workspace = Workspace(self.path)
        self.hook = PreToolHook("write_file", ("/bin/true",))
        self.handler = Mock(return_value="written")
        self.tool = Tool(ToolDefinition("write_file", "Write", {"type": "object"}, read_only=False), self.handler)
        self.call = ToolCall("fixture-call", "write_file", {"text": "private tool input"})

    def test_config_only_admits_primary_project_hooks_after_explicit_confirmation(self):
        primary = self.path / ".wippen"
        additional = self.path / "reference" / ".wippen"
        user = self.path / "user"
        for directory in (primary, additional, user):
            directory.mkdir(parents=True)
            declaration = {"hooks": {"pre_tool": [{"tool": "write_file", "argv": [directory.parent.name]}]}}
            (directory / "config.json").write_text(json.dumps(declaration), encoding="utf-8")
        with patch("wippen.config._user_directory", return_value=user):
            config = load_config(self.path, {}, additional_roots=(additional.parent,))
            (primary / "config.json").write_text('{"hooks":{"pre_tool":[{"tool":"write_file","argv":[]}]}}')
            with self.assertRaises(ConfigError):
                load_config(self.path, {})

        self.assertEqual(len(config.user_hooks), 1)
        self.assertEqual(config.project_hooks, (PreToolHook("write_file", (self.path.name,)),))
        self.assertEqual(choose_hooks(config.user_hooks, config.project_hooks, None), config.user_hooks)
        deny = Mock(return_value=False)
        self.assertEqual(choose_hooks(config.user_hooks, config.project_hooks, deny), config.user_hooks)
        deny.assert_called_once_with(config.project_hooks)
        self.assertEqual(choose_hooks(config.user_hooks, config.project_hooks, lambda _: True),
                         config.user_hooks + config.project_hooks)

    @patch("wippen.tools.hooks.run_pre_tool_hook", return_value=0)
    def test_allow_keeps_original_arguments_and_user_approval(self, hook_process):
        gate = pre_tool_check(self.workspace, (self.hook,), None)
        registry = ToolRegistry((self.tool,), pre_tool=gate).restrict({"write_file"}).with_tools(())
        asked = Mock(return_value=ToolApproval(False, "user"))
        self.assertTrue(registry.execute(self.call, approve=asked).is_error)
        asked.assert_called_once_with(self.call)
        self.handler.assert_not_called()
        payload = json.loads(hook_process.call_args.args[2])
        self.assertEqual(payload, {"event": "PreToolUse", "tool": "write_file", "call_id": "fixture-call",
                                   "arguments": {"text": "private tool input"}, "workdir": str(self.workspace.primary)})

    @patch("wippen.tools.hooks.run_pre_tool_hook", return_value=2)
    def test_veto_prevents_prompt_and_handler_even_if_user_would_allow(self, hook_process):
        gate = pre_tool_check(self.workspace, (self.hook,), None)
        registry = ToolRegistry((self.tool,), pre_tool=gate)
        asked = Mock(return_value=ToolApproval(True, "--yes"))
        record = Mock()
        result = registry.execute(self.call, approve=asked, on_approval=record)
        self.assertTrue(result.is_error)
        self.assertEqual(result.call_id, self.call.id)
        self.assertEqual(record.call_args.args[0].by, "hook")
        asked.assert_not_called()
        self.handler.assert_not_called()
        hook_process.assert_called_once()

    @patch("wippen.tools.hooks.run_pre_tool_hook")
    def test_policy_denies_before_hook_and_unavailable_sandbox_cannot_run_hook(self, hook_process):
        gate = pre_tool_check(self.workspace, (self.hook,), "sandbox unavailable")
        registry = ToolRegistry((self.tool,), pre_tool=gate, policy=PermissionPolicy(rules=(Rule("write_file", "deny"),)))
        record = Mock()
        self.assertTrue(registry.execute(self.call, on_approval=record).is_error)
        self.assertEqual(record.call_args.args[0].by, "policy")
        result = ToolRegistry((self.tool,), pre_tool=gate).execute(self.call, on_approval=record)
        self.assertIn("shell sandbox is unavailable", result.text)
        self.assertEqual(record.call_args.args[0].by, "hook")
        hook_process.assert_not_called()
        self.handler.assert_not_called()

    def batch(self, registry, call=None):
        """Run one call as the loop does and return its records by event name."""
        with EventLog(self.path / "logs") as log:
            execute_tool_batch((call or self.call,), registry, log, 1)
        rows = {}
        for line in log.path.read_text().splitlines():
            row = json.loads(line)
            rows[row["event"]] = row["data"]
        return rows, audit_rows(log.path, 10)

    @patch("wippen.tools.hooks.run_pre_tool_hook", return_value=2)
    def test_hook_audit_has_safe_fields_and_original_call_identity(self, hook_process):
        from wippen.core.events import EventLog
        from wippen.core.tool_batches import execute_tool_batch
        from wippen.repl.audit import audit_rows

        with EventLog(self.path / "logs") as log:
            check = pre_tool_check(self.workspace, (self.hook,), None)
            registry = ToolRegistry((self.tool,), pre_tool=check)
            execute_tool_batch((self.call,), registry, log, 1)
        rows = [json.loads(line) for line in log.path.read_text().splitlines()]
        decision = next(row["data"] for row in rows if row["event"] == "tool.approval")
        hook = next(row["data"] for row in rows if row["event"] == "hook.finished")
        self.assertEqual((decision["by"], decision["source"]), ("hook", "hook"))
        self.assertEqual(hook["call_id"], "fixture-call")
        self.assertEqual(hook["failure"], "veto")
        self.assertGreaterEqual(hook["elapsed_ns"], 0)
        self.assertIn("hook pre_tool_1 · denied (veto)", "\n".join(audit_rows(log.path, 10)))
        self.assertNotIn("private tool input", json.dumps(hook))

    @patch("wippen.tools.hooks.run_pre_tool_hook", return_value=0)
    def test_hook_receives_the_arguments_as_dispatched(self, hook_process):
        (self.path / "sub").mkdir()
        call = ToolCall("canonical", "write_file", {"path": "sub/../value.txt", "text": "fixture body"})
        with EventLog(self.path / "logs") as log:
            registry, _ = builtin_registry(self.workspace, log, hooks=(self.hook,))
            execute_tool_batch((call,), registry, log, 1, approve=lambda _: ToolApproval(True, "--yes"))
        payload = json.loads(hook_process.call_args.args[2])
        target = str(self.path / "value.txt")
        self.assertEqual(payload["arguments"], {"path": target, "text": "fixture body"})
        self.assertEqual(payload["resource"], target)
        self.assertEqual(payload["session_id"], log.session_id)
        self.assertEqual((self.path / "value.txt").read_text(), "fixture body")

    @unittest.skipIf(sys.platform == "win32", "uses POSIX process fixtures")
    def test_a_launcher_failure_is_not_recorded_as_a_veto(self):
        @contextmanager
        def exits_before_the_hook(*args, **kwargs):
            yield ["/bin/sh", "-c", "exit 2"], {}, (), None

        @contextmanager
        def refuses_to_launch(*args, **kwargs):
            raise ToolError("A protected path crosses a writable symbolic link at /fixture/link.")
            yield

        check = pre_tool_check(self.workspace, (self.hook,), None)
        for launcher in (exits_before_the_hook, refuses_to_launch):
            with self.subTest(launcher=launcher.__name__), patch("wippen.tools.shell_tool.offline_launch", launcher):
                rows, _ = self.batch(ToolRegistry((self.tool,), pre_tool=check))
                self.assertEqual(rows["hook.finished"]["failure"], "sandbox_startup_failed")
                self.assertEqual(rows["tool.finished"]["text"], "Pre-tool hook could not start in the shell sandbox.")
                self.assertEqual(rows["tool.finished"]["failure"], "hook_denied")
        self.handler.assert_not_called()

    @patch("wippen.tools.shell_tool.TemporaryFile", side_effect=OSError("synthetic stdin failure"))
    def test_an_os_error_before_the_hook_still_pairs_a_refusal(self, _):
        rows, _ = self.batch(ToolRegistry((self.tool,), pre_tool=pre_tool_check(self.workspace, (self.hook,), None)))
        self.assertEqual(rows["tool.finished"]["call_id"], "fixture-call")
        self.assertTrue(rows["tool.finished"]["is_error"])
        self.assertEqual(rows["hook.finished"]["failure"], "process_failed")
        self.assertEqual(rows["tool.finished"]["failure"], "hook_denied")
        self.assertNotIn("synthetic stdin failure", json.dumps(rows))
        self.handler.assert_not_called()
