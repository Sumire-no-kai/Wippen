"""Exercise runtime admission, hard boundaries and tool audit without a container."""

import io
import json
import os
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from catalog_fixture import cli_main
from wippen.config import ConfigError, load_config
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolContext, ToolDefinition, ToolRegistry
from wippen.repl.audit import audit_rows
from wippen.safety.container_trusted import MARKERS, container_requested, container_runtime
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.ask_user import AskUser
from wippen.tools.builtins import builtin_registry
from wippen.tools.workspace import Workspace, WorkspaceRoot


class ContainerTrustedTests(unittest.TestCase):
    def test_detection_uses_only_regular_root_owned_markers(self):
        self.assertFalse(container_requested(False, "true"))
        self.assertTrue(container_requested(False, "1"))
        self.assertTrue(container_requested(True, None))
        valid = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0)
        for name, marker in MARKERS:
            def read(path):
                if path != marker:
                    raise FileNotFoundError(path)
                return valid
            self.assertEqual(container_runtime("linux", read), name)
            self.assertIsNone(container_runtime("darwin", read))
        for mode, uid in ((stat.S_IFLNK | 0o777, 0), (stat.S_IFREG | 0o666, 0), (stat.S_IFREG | 0o644, 1000)):
            self.assertIsNone(container_runtime("linux", lambda _: SimpleNamespace(st_mode=mode, st_uid=uid)))

    def test_gate_refuses_interactive_or_undetected_calls(self):
        for args, env, runtime, expected in (
            (("--container-trusted",), {}, "docker", "one-shot task"),
            ((), {"WIPPEN_CONTAINER_TRUSTED": "1"}, "docker", "one-shot task"),
            (("--container-trusted", "--fake", "task"), {}, None, "detected Linux container"),
        ):
            with (self.subTest(args=args, env=env), patch.dict(os.environ, env, clear=True),
                  patch("wippen.cli.detect_container", return_value=runtime), redirect_stderr(io.StringIO()) as stderr):
                with self.assertRaises(SystemExit):
                    cli_main(args)
                self.assertIn(expected, stderr.getvalue())

    def test_both_operator_opt_ins_are_audited(self):
        for args, env in ((("--container-trusted",), {}), ((), {"WIPPEN_CONTAINER_TRUSTED": "1"})):
            with (self.subTest(args=args), TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True),
                  patch("wippen.cli.detect_container", return_value="docker"),
                  redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
                self.assertEqual(cli_main([*args, "--fake", "--log-dir", tmp, "fixture"]), 0)
                log = Path(json.loads(stdout.getvalue())["event_log"])
                self.assertIn("without Wippen's shell sandbox", stderr.getvalue())
                self.assertIn("container-trusted mode (docker)", audit_rows(log, 5)[0])

    def test_configuration_cannot_enable_mode(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "user"
            config.mkdir()
            (root / ".wippen").mkdir()
            with patch("wippen.config._user_directory", return_value=config):
                for layer in (config, root / ".wippen"):
                    path = layer / "config.json"
                    for key in ("container_trusted", "container-trusted", "WIPPEN_CONTAINER_TRUSTED"):
                        path.write_text(json.dumps({key: True}), encoding="utf-8")
                        with self.assertRaisesRegex(ConfigError, "Unsupported settings"):
                            load_config(root, {})
                    path.unlink()

    def test_only_mode_grants_human_approval_automatically(self):
        class External:
            external = True
            parallel_safe = False
            definition = ToolDefinition("external_call", "Fixture.", {"type": "object"})

            def invoke(self, call, context):
                return "performed"

        call = ToolCall("x", "external_call", {})
        context = ToolContext("p", 1, lambda: False, lambda *_: True, untrusted=True)
        for enabled, ask in ((False, "--yes"), (False, "container_trusted"), (True, "--yes")):
            with self.subTest(enabled=enabled, approval=ask):
                decisions = []
                registry = ToolRegistry((External(),), container_trusted=enabled)
                result = registry.execute(call, context=context, approve=lambda _: ToolApproval(True, ask),
                                          on_approval=decisions.append)
                self.assertEqual(result.is_error, not enabled)
                self.assertEqual(decisions[0].by, "container_trusted" if enabled else "policy")
                self.assertEqual(decisions[0].source, "untrusted_context")

    def test_preserves_admission_boundaries_and_grants_ask(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work, private, readonly = (root / child for child in ("work", "private", "readonly"))
            for directory in (work, private, readonly, work / ".wippen", work / ".git" / "hooks",
                              work / "user-config", work / "state"):
                directory.mkdir(parents=True, exist_ok=True)
            (work / ".env").write_text("fixture")
            workspace = Workspace(work)
            workspace.add_root(WorkspaceRoot.from_path(readonly))
            workspace.protected_write = (work / "user-config", work / "state")
            workspace.private_paths += (private,)
            policy = PermissionPolicy(rules=(Rule("write_file", "deny", work / "deny.txt"),
                                             Rule("write_file", "ask", work / "ask.txt")))
            with EventLog(root / "logs") as log:
                log.append("session.started", task="Test.", container_trusted="docker")
                registry, _ = builtin_registry(workspace, log, policy=policy, container_trusted=True,
                                               extra_tools=(AskUser(None),))
                failures = (root / "outside.txt", private / "hidden.txt", readonly / "blocked.txt",
                            work / ".env", work / ".wippen" / "config.json", work / ".git" / "hooks" / "post-commit",
                            work / "user-config" / "rules.json", work / "state" / "log", work / "deny.txt")
                calls = tuple(ToolCall(str(index), "write_file", {"path": str(path), "text": "changed"})
                              for index, path in enumerate(failures))
                denied = execute_tool_batch(calls, registry, log, 1, available_tokens=None).results
                self.assertTrue(all(result.is_error for result in denied), denied)
                self.assertTrue(all(not path.exists() for path in failures if path.name != ".env"))
                call = ToolCall("ask", "write_file", {"path": "ask.txt", "text": "ok"})
                allowed, = execute_tool_batch((call,), registry, log, 1, available_tokens=None).results
                self.assertFalse(allowed.is_error, allowed)
                self.assertTrue(any("allowed by container_trusted (ask_rule)" in row for row in audit_rows(log.path, 25)))
                destructive = ToolCall("destructive", "run_command", {"command": "Remove-Item -Force fixture" if os.name == "nt" else "rm -f fixture"})
                with patch("wippen.tools.shell_tool.run_command", return_value="fixture") as shell:
                    result, = execute_tool_batch((destructive,), registry, log, 1, available_tokens=None).results
                self.assertFalse(result.is_error, result)
                self.assertFalse(shell.call_args.kwargs["offline"])
                questions = {"questions": [{"header": "Choice", "question": "Choose one",
                                           "options": [{"label": "One", "description": "First"},
                                                       {"label": "Two", "description": "Second"}]}]}
                answer, = execute_tool_batch((ToolCall("ask-user", "ask_user", questions),), registry, log, 1,
                                             available_tokens=None).results
                self.assertIn("No user can answer", answer.text)


    def test_cli_children_inherit_checked_mode_and_file_denial(self):
        import httpx2
        from openai import OpenAI
        from test_chat_completions import USAGE, chunk, stream

        def tool(name, identifier, arguments):
            return stream(chunk({"tool_calls": [{"index": 0, "id": identifier, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}),
                          chunk(finish="tool_calls"), chunk(usage=USAGE))

        def finish(answer):
            return stream(chunk({"content": answer}), chunk(finish="stop"), chunk(usage=USAGE))

        replies = iter((
            tool("run_subagent", "child", {"task": "Check the fixture.", "access": "write"}),
            tool("run_command", "shell", {"command": "Remove-Item -Force fixture" if os.name == "nt" else "rm -f fixture"}),
            finish("Child done."),
            tool("write_file", "deny", {"path": "held.txt", "text": "attempted"}),
            finish("Parent done."),
        ))

        def open_client(**options):
            return OpenAI(**options, http_client=httpx2.Client(transport=httpx2.MockTransport(lambda _: next(replies))))

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work, config = root / "work", root / "config"
            work.mkdir()
            (config / "wippen").mkdir(parents=True)
            (config / "wippen" / "rules.json").write_text(json.dumps({"items": [{
                "id": "deny", "kind": "restriction", "added_at": "2026-12-07T00:00:00Z",
                "rule": {"action": "write_file", "effect": "deny", "resource": "held.txt"},
            }]}), encoding="utf-8")
            with (
                patch.dict(os.environ, {"WIPPEN_CHAT_API_KEY": "fixture", "XDG_CONFIG_HOME": str(config)}, clear=True),
                patch("wippen.cli.detect_container", return_value="docker"),
                patch("wippen.safety.offline_shell.sandbox_problem", side_effect=AssertionError("must skip probe")),
                patch("wippen.tools.shell_tool.run_command", return_value="fixture") as shell,
                patch("openai.OpenAI", side_effect=open_client),
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()),
            ):
                code = cli_main(["--provider", "chat-completions", "--base-url", "http://fixture.invalid/v1",
                                 "--model", "fixture", "--context-window", "16000", "--workdir", str(work),
                                 "--log-dir", str(root / "logs"), "--container-trusted", "Parent task."])
            result = json.loads(stdout.getvalue())
            self.assertEqual((code, result["answer"]), (0, "Parent done."))
            self.assertEqual(shell.call_count, 1)
            self.assertFalse(shell.call_args.kwargs["offline"])
            self.assertFalse((work / "held.txt").exists())
            rendered = "\n".join(audit_rows(Path(result["event_log"]), 100))
            self.assertIn("allowed by container_trusted (destructive_command)", rendered)
            self.assertIn("write_file", rendered)
            self.assertIn("denied by policy (deny_rule)", rendered)
            self.assertEqual(rendered.count("container-trusted mode (docker)"), 2)
