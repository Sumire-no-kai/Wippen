"""Drive audit fields through actual policy, tool and launcher boundaries."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolError
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.builtins import builtin_registry
from wippen.tools.workspace import Workspace


class SecurityDecisionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.reference = self.root / "reference"
        self.reference.mkdir()
        self.workspace = Workspace(self.root, (self.reference,))

    def batch(self, call, *, offline=False, approve=None, policy=PermissionPolicy()):
        with EventLog(self.root / "logs") as log:
            registry, _ = builtin_registry(self.workspace, log, offline_shell=offline, policy=policy)
            execute_tool_batch((call,), registry, log, 1, approve=approve)
        return {row["event"]: row["data"] for line in log.path.read_text().splitlines()
                if (row := json.loads(line))}

    def test_policy_reason_and_actor_survive_the_paired_result(self):
        call = ToolCall("write", "write_file", {"path": "value", "text": "fixture"})
        deny = Rule("write_file", "deny", self.root)
        ask = Rule("write_file", "ask", self.root)
        allow = Rule("write_file", "allow", self.root)
        for mode, rules, approval, expected in (
            ("default", (deny,), None, ("deny_rule", "policy", "policy_denied")),
            ("plan", (), None, ("plan_mode", "policy", "policy_denied")),
            ("default", (ask,), ToolApproval(False, "user"), ("ask_rule", "user", "user_denied")),
            ("default", (), ToolApproval(True, "--yes"), ("mode_default", "--yes", None)),
            ("default", (allow,), None, ("allow_rule", "policy", None)),
        ):
            with self.subTest(expected=expected):
                decide = (lambda _: approval) if approval is not None else None
                rows = self.batch(call, policy=PermissionPolicy(mode, rules), approve=decide)
                decision, finished = rows["tool.approval"], rows["tool.finished"]
                self.assertEqual((decision["source"], decision["by"], finished.get("failure")), expected)
                self.assertEqual(decision["resource"], str(self.root / "value"))
                self.assertEqual(finished["call_id"], call.id)
                if rules:
                    self.assertEqual(decision["rule"], {
                        "action": "write_file", "effect": rules[0].effect, "resource": str(self.root),
                    })
        rows = self.batch(ToolCall("blocked", "write_file", {"path": "reference/value", "text": "fixture"}))
        self.assertEqual(rows["tool.approval"]["source"], "hard_boundary")
        self.assertEqual(rows["tool.finished"]["failure"], "policy_denied")

    @unittest.skipIf(sys.platform == "win32", "uses POSIX process fixtures")
    def test_launch_status_timeout_and_command_status_are_distinct(self):
        approve = lambda _: ToolApproval(True, "--yes")
        call = ToolCall("shell", "run_command", {"command": "exit 23"})
        ordinary = self.batch(call, approve=approve)["tool.finished"]
        self.assertEqual(ordinary["failure"], "command_failed")
        self.assertEqual(ordinary["text"], "Exit code: 23\n")

        @contextmanager
        def broken_launcher(*args, **kwargs):
            yield ["/bin/sh", "-c", "exit 23"], {}, (), None

        with patch("wippen.tools.shell_tool.offline_launch", broken_launcher):
            startup = self.batch(call, offline=True, approve=approve)["tool.finished"]
        self.assertTrue(startup["is_error"])
        self.assertEqual(startup["failure"], "sandbox_startup_failed")

        deadline = ToolCall("shell", "run_command", {"command": "sleep 5", "timeout_seconds": 1})
        timed = self.batch(deadline, approve=approve)["tool.finished"]
        self.assertEqual(timed["failure"], "command_timeout")
        self.assertIn("timed out", timed["text"])

    @unittest.skipIf(sys.platform == "win32", "uses the POSIX launcher")
    def test_backend_launch_messages_reach_the_model(self):
        call = ToolCall("shell", "run_command", {"command": "true"})
        for error, expected in (
            (ToolError("A protected path crosses a writable symbolic link at /fixture/link."),
             "A protected path crosses a writable symbolic link at /fixture/link."),
            # An OSError can name private paths, so only its type is kept.
            (PermissionError("/private/fixture"),
             "Could not prepare the sandbox (PermissionError). Check the backend and work directory."),
        ):
            @contextmanager
            def failing_launcher(*args, **kwargs):
                raise error
                yield

            with self.subTest(error=type(error).__name__), patch("wippen.tools.shell_tool.offline_launch", failing_launcher):
                finished = self.batch(call, offline=True, approve=lambda _: ToolApproval(True, "--yes"))["tool.finished"]
                self.assertEqual((finished["text"], finished["is_error"]), (expected, True))
                self.assertEqual(finished["failure"], "sandbox_startup_failed")

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1" and sys.platform in {"darwin", "linux"},
                         "requires native shell sandbox")
    def test_native_exit_handshake_preserves_output_and_omits_ambient_secret(self):
        call = ToolCall("shell", "run_command", {"command": 'printf "%s" "$AUDIT_FIXTURE"; exit 2'})
        with patch.dict(os.environ, {"AUDIT_FIXTURE": "synthetic secret"}):
            rows = self.batch(call, offline=True, approve=lambda _: ToolApproval(True, "--yes"))
        self.assertEqual(rows["tool.finished"]["text"], "Exit code: 2\n")
        self.assertEqual(rows["tool.finished"]["failure"], "command_failed")
        self.assertNotIn("synthetic secret", json.dumps(rows))

    def test_audit_projects_legacy_entries_and_never_renders_payloads(self):
        from wippen.repl.audit import audit_rows

        with EventLog(self.root / "logs") as log:
            log.append("tool.started", call_id="legacy", name="run_command", arguments={"secret": "must stay hidden"})
            log.append("tool.approval", call_id="legacy", approved=False, by="user", reason="must stay hidden")
            log.append("tool.finished", call_id="legacy", name="run_command", failure="user_denied", text="must stay hidden")
            log.append("network.connection", call_id="legacy", host="example.test", port=443, outcome="address_denied")
        entries = audit_rows(log.path, 3)
        self.assertEqual(len(entries), 3)
        self.assertIn("run_command · denied by user (legacy)", entries[0])
        self.assertIn("user_denied", entries[1])
        self.assertIn("example.test:443 · address_denied by unknown actor", entries[2])
        self.assertNotIn("must stay hidden", "\n".join(entries))
