"""Drive audit fields through actual policy, tool and launcher boundaries."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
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

    def test_a_failed_approval_prompt_is_not_recorded_as_a_policy_denial(self):
        def broken(_):
            raise RuntimeError("synthetic prompt failure")

        rows = self.batch(ToolCall("write", "write_file", {"path": "value", "text": "fixture"}), approve=broken)
        decision, finished = rows["tool.approval"], rows["tool.finished"]
        self.assertEqual((decision["approved"], decision["by"]), (False, "policy"))
        self.assertEqual(decision["error"], "The approval prompt failed (RuntimeError).")
        self.assertEqual(finished["failure"], "approval_unavailable")
        self.assertFalse((self.root / "value").exists())

    def test_timeout_and_command_status_are_distinct(self):
        approve = lambda _: ToolApproval(True, "--yes")
        call = ToolCall("shell", "run_command", {"command": "exit 23"})
        ordinary = self.batch(call, approve=approve)["tool.finished"]
        self.assertEqual(ordinary["failure"], "command_failed")
        self.assertEqual(ordinary["text"], "Exit code: 23\n")

        sleep = "Start-Sleep -Seconds 5" if sys.platform == "win32" else "sleep 5"
        deadline = ToolCall("shell", "run_command", {"command": sleep, "timeout_seconds": 1})
        timed = self.batch(deadline, approve=approve)["tool.finished"]
        self.assertEqual(timed["failure"], "command_timeout")
        self.assertIn("timed out", timed["text"])

    @unittest.skipIf(sys.platform == "win32", "requires the POSIX sandbox startup marker")
    def test_an_exit_before_the_command_is_a_launch_failure(self):
        call = ToolCall("shell", "run_command", {"command": "exit 23"})

        @contextmanager
        def broken_launcher(*args, **kwargs):
            yield ["/bin/sh", "-c", "exit 23"], {}, (), None, None

        with patch("wippen.tools.shell_tool.managed_launch", broken_launcher):
            startup = self.batch(call, offline=True, approve=lambda _: ToolApproval(True, "--yes"))["tool.finished"]
        self.assertTrue(startup["is_error"])
        self.assertEqual(startup["failure"], "sandbox_startup_failed")

    @unittest.skipIf(sys.platform == "win32", "requires the confined POSIX shell and its permission diagnostics")
    def test_confined_os_permission_errors_have_their_own_failure_category(self):
        @contextmanager
        def host_launcher(workspace, directory, command, managed):
            # The real launch command, marker included, without the sandbox.
            yield ["/bin/sh", "-c", command], dict(os.environ), (), None, None

        approve = lambda _: ToolApproval(True, "--yes")
        for output, status, expected in (
            ("touch: reference/x: Operation not permitted", 1, "permission_denied"),
            ("EACCES: permission denied, open 'reference/x'", 1, "permission_denied"),
            ("touch: cannot touch 'reference/x': Read-only file system", 1, "permission_denied"),
            # Whole phrases only, and only for a failed command.
            ("permission deniedx", 1, "command_failed"),
            ("touch: reference/x: Operation not permitted", 0, None),
        ):
            call = ToolCall("shell", "run_command", {"command": f"echo {shlex.quote(output)} >&2; exit {status}"})
            with self.subTest(output=output, status=status), \
                    patch("wippen.tools.shell_tool.managed_launch", host_launcher):
                self.assertEqual(self.batch(call, offline=True, approve=approve)["tool.finished"].get("failure"), expected)

    def test_host_permission_errors_stay_ordinary_failures(self):
        command = ("[Console]::Error.Write('Operation not permitted'); exit 1" if sys.platform == "win32"
                   else "echo 'Operation not permitted' >&2; exit 1")
        call = ToolCall("shell", "run_command", {"command": command})
        finished = self.batch(call, approve=lambda _: ToolApproval(True, "--yes"))["tool.finished"]
        self.assertIn("Operation not permitted", finished["text"])
        self.assertEqual(finished["failure"], "command_failed")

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

            with self.subTest(error=type(error).__name__), patch("wippen.tools.shell_tool.managed_launch", failing_launcher):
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

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1" and sys.platform in {"darwin", "linux"},
                         "requires native shell sandbox")
    def test_native_sandbox_refusal_is_recorded_as_a_permission_error(self):
        from wippen.repl.audit import audit_rows

        # Seatbelt reports EPERM and the read-only bubblewrap mount EROFS.
        call = ToolCall("refused", "run_command", {"command": "touch reference/blocked"})
        with EventLog(self.root / "logs") as log:
            registry, _ = builtin_registry(self.workspace, log, offline_shell=True)
            execute_tool_batch((call,), registry, log, 1, approve=lambda _: ToolApproval(True, "--yes"))
        finished = next(row["data"] for line in log.path.read_text().splitlines()
                        if (row := json.loads(line))["event"] == "tool.finished")
        self.assertEqual(finished["failure"], "permission_denied", finished["text"])
        self.assertFalse((self.reference / "blocked").exists())
        self.assertEqual(audit_rows(log.path, 5), (
            f"#2 refused · run_command · {self.root} · allowed by --yes (mode_default)",
            "#3 refused · run_command · the command failed with an OS permission error inside the sandbox",
        ))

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

    def test_audit_leaves_ordinary_command_failures_out(self):
        from wippen.repl.audit import audit_rows

        with EventLog(self.root / "logs") as log:
            log.append("tool.approval", call_id="write", name="write_file", approved=False, by="user", source="ask_rule")
            log.append("tool.finished", call_id="launch", name="run_command", failure="sandbox_startup_failed")
            log.append("tool.finished", call_id="slow", name="run_command", failure="command_timeout")
            log.append("tool.finished", call_id="refused", name="run_command", failure="permission_denied")
            for index in range(30):
                log.append("tool.finished", call_id=f"grep-{index}", name="run_command", failure="command_failed")
        entries = audit_rows(log.path, 25)
        self.assertEqual(entries, (
            "#1 write · write_file · denied by user (ask_rule)",
            "#2 launch · run_command · sandbox_startup_failed",
            # The view says what the output showed, not which rule refused it.
            "#4 refused · run_command · the command failed with an OS permission error inside the sandbox",
        ))

    def test_audit_includes_linked_child_decisions_once(self):
        from wippen.repl.audit import audit_rows

        logs = self.root / "logs"
        refused = dict(turn=1, name="write_file", approved=False, by="policy", source="hard_boundary",
                       reason="Path is in a read-only workspace directory.")
        with EventLog(logs) as parent:
            parent.append("session.started", task="Delegate.")
            with EventLog(logs) as child:
                child.append("session.started", task="Write.", parent_session_id=parent.session_id)
                with EventLog(logs) as grandchild:
                    grandchild.append("session.started", task="Write.", parent_session_id=child.session_id)
                    grandchild.append("tool.approval", call_id="nested", **refused)
                    grandchild.append("session.finished", answer="Refused.", stop_reason="end_turn", tokens=1)
                child.append("subagent.linked", turn=1, call_id="spawn", child_session_id=grandchild.session_id)
                child.append("tool.approval", call_id="first", **refused)
                child.append("session.finished", answer="Refused.", stop_reason="end_turn", tokens=1)
            parent.append("subagent.linked", turn=1, call_id="delegate", child_session_id=child.session_id)
            parent.append("tool.approval", turn=2, call_id="own", name="write_file", approved=True, by="user",
                          source="mode_default")
            # A follow-up appends a run to the same child log, which the
            # parent links again. Each link shows only its own run.
            with EventLog.reopen(child.path, child.session_id, 4, child.path.stat().st_size) as followed:
                followed.append("session.resumed", after_sequence=4)
                followed.append("tool.approval", call_id="second", **refused)
                followed.append("session.finished", answer="Refused.", stop_reason="end_turn", tokens=1)
            parent.append("subagent.linked", turn=3, call_id="follow-up", child_session_id=child.session_id)
            # A link never pulls in a log that another parent started.
            with EventLog(logs) as stranger:
                stranger.append("session.started", task="Other.")
                stranger.append("tool.approval", call_id="foreign", **refused)
            parent.append("subagent.linked", turn=4, call_id="forged", child_session_id=stranger.session_id)
        short, nested = child.session_id[:8], f"{child.session_id[:8]}/{grandchild.session_id[:8]}"
        denial = "write_file · denied by policy (hard_boundary) · read-only workspace"
        self.assertEqual(audit_rows(parent.path, 25), (
            f"child {nested} #2 nested · {denial}",
            f"child {short} #3 first · {denial}",
            "#3 own · write_file · allowed by user (mode_default)",
            f"child {short} #6 second · {denial}",
            f"#5 forged · child {stranger.session_id[:8]} · history could not be read",
        ))
        self.assertEqual(audit_rows(parent.path, 2)[0], f"child {short} #6 second · {denial}")
