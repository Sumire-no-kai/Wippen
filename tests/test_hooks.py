"""Hooks may veto an admitted proposal and never authorize it."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx2
from openai import OpenAI

import test_chat_completions as chat_fixtures
from catalog_fixture import cli_main
from wippen import cli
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
from wippen.tools.shell_tool import CommandTimedOut
from wippen.tools.workspace import Workspace, WorkspaceRoot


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
        check = pre_tool_check(self.workspace, (self.hook,), None)
        rows, audit = self.batch(ToolRegistry((self.tool,), pre_tool=check))
        decision, hook, finished = rows["tool.approval"], rows["hook.finished"], rows["tool.finished"]
        self.assertEqual((decision["by"], decision["source"]), ("hook", "hook"))
        self.assertEqual(hook["call_id"], "fixture-call")
        self.assertEqual(hook["failure"], "veto")
        self.assertGreaterEqual(hook["elapsed_ns"], 0)
        self.assertEqual((finished["call_id"], finished["failure"]), ("fixture-call", "hook_denied"))
        self.assertIn("hook pre_tool_1 · denied (veto)", "\n".join(audit))
        self.assertIn("fixture-call · write_file · hook_denied", "\n".join(audit))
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

    @patch("wippen.tools.hooks.run_pre_tool_hook", side_effect=CommandTimedOut("Command timed out after 5 seconds."))
    def test_a_hook_timeout_refuses_the_call_through_the_registry(self, hook_process):
        asked = Mock(return_value=ToolApproval(True, "--yes"))
        registry = ToolRegistry((self.tool,), pre_tool=pre_tool_check(self.workspace, (self.hook,), None))
        with EventLog(self.path / "logs") as log:
            result = execute_tool_batch((self.call,), registry, log, 1, approve=asked).results[0]
        rows = {row["event"]: row["data"] for row in map(json.loads, log.path.read_text().splitlines())}
        self.assertEqual((result.text, result.is_error), ("Pre-tool hook timed out.", True))
        self.assertEqual(rows["hook.finished"]["failure"], "timeout")
        self.assertEqual(rows["tool.finished"]["failure"], "hook_denied")
        asked.assert_not_called()
        self.handler.assert_not_called()

    def assert_launch_failed(self, launcher):
        check = pre_tool_check(self.workspace, (self.hook,), None)
        with patch("wippen.tools.shell_tool.offline_launch", launcher):
            rows, _ = self.batch(ToolRegistry((self.tool,), pre_tool=check))
        self.assertEqual(rows["hook.finished"]["failure"], "sandbox_startup_failed")
        self.assertEqual(rows["tool.finished"]["text"], "Pre-tool hook could not start in the shell sandbox.")
        self.assertEqual(rows["tool.finished"]["failure"], "hook_denied")
        self.handler.assert_not_called()

    @unittest.skipIf(sys.platform == "win32", "requires the POSIX hook startup marker and pipe selector")
    def test_an_exit_before_the_hook_is_not_recorded_as_a_veto(self):
        @contextmanager
        def exits_before_the_hook(*args, **kwargs):
            yield ["/bin/sh", "-c", "exit 2"], {}, (), None

        self.assert_launch_failed(exits_before_the_hook)

    def test_a_launcher_failure_is_not_recorded_as_a_veto(self):
        @contextmanager
        def refuses_to_launch(*args, **kwargs):
            raise ToolError("A protected path crosses a writable symbolic link at /fixture/link.")
            yield

        self.assert_launch_failed(refuses_to_launch)

    @patch("wippen.tools.shell_tool.TemporaryFile", side_effect=OSError("synthetic stdin failure"))
    def test_an_os_error_before_the_hook_still_pairs_a_refusal(self, _):
        rows, _ = self.batch(ToolRegistry((self.tool,), pre_tool=pre_tool_check(self.workspace, (self.hook,), None)))
        self.assertEqual(rows["tool.finished"]["call_id"], "fixture-call")
        self.assertTrue(rows["tool.finished"]["is_error"])
        self.assertEqual(rows["hook.finished"]["failure"], "process_failed")
        self.assertEqual(rows["tool.finished"]["failure"], "hook_denied")
        self.assertNotIn("synthetic stdin failure", json.dumps(rows))
        self.handler.assert_not_called()

    def test_a_scope_change_during_the_hook_is_recorded_with_its_source(self):
        other = self.path / "other"
        other.mkdir()

        def add_directory(*args, **kwargs):
            self.workspace.add_root(WorkspaceRoot.from_path(other))
            return 0

        call = ToolCall("scoped", "write_file", {"path": "value.txt", "text": "fixture body"})
        with EventLog(self.path / "logs") as log, patch("wippen.tools.hooks.run_pre_tool_hook", side_effect=add_directory):
            registry, _ = builtin_registry(self.workspace, log, hooks=(self.hook,))
            execute_tool_batch((call,), registry, log, 1, approve=lambda _: ToolApproval(True, "--yes"))
        rows = {row["event"]: row["data"] for row in map(json.loads, log.path.read_text().splitlines())}
        decision = rows["tool.approval"]
        self.assertEqual((decision["approved"], decision["by"], decision["source"]), (False, "policy", "mode_default"))
        self.assertEqual(decision["resource"], str(self.path / "value.txt"))
        self.assertEqual(rows["tool.finished"]["failure"], "policy_denied")
        self.assertNotIn("(legacy)", "\n".join(audit_rows(log.path, 10)))
        self.assertFalse((self.path / "value.txt").exists())

    def test_a_changed_project_hook_asks_for_consent_again(self):
        project = self.path / ".wippen"
        project.mkdir()
        user = self.path / "user"
        user.mkdir()

        def declare(argv):
            (project / "config.json").write_text(json.dumps({"hooks": {"pre_tool": [{"tool": "*", "argv": argv}]}}))
            with patch("wippen.config._user_directory", return_value=user):
                return load_config(self.path, {})

        first = declare(["/bin/true"])
        self.assertEqual(choose_hooks(first.user_hooks, first.project_hooks, lambda _: True), first.project_hooks)
        changed = declare(["/bin/sh", ".wippen/check.sh"])
        confirm = Mock(return_value=False)
        # Trust belongs to one launch, so the edited list is shown again.
        self.assertEqual(choose_hooks(changed.user_hooks, changed.project_hooks, confirm), ())
        confirm.assert_called_once_with((PreToolHook("*", ("/bin/sh", ".wippen/check.sh")),))

    def test_cli_applies_trusted_hooks_to_child_calls(self):
        step, response = chat_fixtures.chunk, chat_fixtures.stream
        usage = step(usage=chat_fixtures.USAGE)

        def call(call_id, name, arguments):
            return {"index": 0, "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)}}

        replies = iter((
            response(step({"tool_calls": [call("delegate", "run_subagent", {"task": "Read.", "access": "read"})]}),
                     step(finish="tool_calls"), usage),
            response(step({"tool_calls": [call("child-read", "read_file", {"path": "notes.txt"})]}),
                     step(finish="tool_calls"), usage),
            response(step({"content": "Child result"}), step(finish="stop"), usage),
            response(step({"content": "Parent result"}), step(finish="stop"), usage),
        ))

        def client(**options):
            return OpenAI(**options, http_client=httpx2.Client(transport=httpx2.MockTransport(lambda _: next(replies))))

        settings = self.path / "config" / "wippen"
        settings.mkdir(parents=True)
        (settings / "config.json").write_text(json.dumps({"hooks": {"pre_tool": [
            {"name": "check-read", "tool": "read_file", "argv": ["/bin/false"]},
        ]}}))
        work = self.path / "work"
        work.mkdir()
        (work / "notes.txt").write_text("fixture notes")
        environment = {"WIPPEN_CHAT_API_KEY": "fixture", "XDG_CONFIG_HOME": str(settings.parent)}
        with (
            patch.dict(os.environ, environment, clear=True), patch.object(cli, "load_dotenv"),
            patch("openai.OpenAI", side_effect=client),
            patch("wippen.safety.offline_shell.sandbox_problem", return_value=None),
            patch("wippen.tools.hooks.run_pre_tool_hook", return_value=1) as hook_process,
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(cli_main([
                "--provider", "chat-completions", "--base-url", "http://test.invalid/v1",
                "--model", "fixture", "--context-window", "16000", "--workdir", str(work),
                "--log-dir", str(self.path / "logs"), "--child-depth", "1", "Parent task.",
            ]), 0, stderr.getvalue())
        logs = [[json.loads(line) for line in path.read_text().splitlines()] for path in (self.path / "logs").glob("*.jsonl")]
        child, = [rows for rows in logs if "parent_session_id" in rows[0]["data"]]
        events = {row["event"]: row["data"] for row in child}
        self.assertEqual((events["hook.finished"]["name"], events["hook.finished"]["failure"]), ("check-read", "veto"))
        self.assertEqual(events["tool.finished"]["text"], "Pre-tool hook denied the tool call.")
        payload = json.loads(hook_process.call_args.args[2])
        self.assertEqual((payload["call_id"], payload["session_id"]), ("child-read", child[0]["session_id"]))
        hook_process.assert_called_once()
