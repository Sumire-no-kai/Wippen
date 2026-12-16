"""Qualify session provenance without contacting a model or remote service."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.plain_text import PlainTextOutput

from catalog_fixture import cli_main
from test_mcp_tools import http_fixture
from test_repl import MockAnthropic, approval_keys, settings, workspace
from test_resume import STARTED
from wippen import cli
from wippen.core.events import EventLog
from wippen.core.loop import RunResult
from wippen.core.messages import AssistantMessage, Conversation, ToolCall, message_record
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import MandatoryApproval, Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.repl.audit import audit_rows
from wippen.repl.session import Repl
from wippen.safety.managed_network import NetworkRequest
from wippen.safety.outbound_policy import Destination


def without_marker(path):
    """Rewrite a log as a writer from before the provenance marker left it."""
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows = [row for row in rows if row["event"] != "security.context_marked"]
    for sequence, row in enumerate(rows, 1):
        row["sequence"], row["version"] = sequence, 1
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@dataclass(frozen=True)
class Connecting:
    """A command that logs one broker decision during its call, as the shell does."""

    log: EventLog
    outcome: str
    definition = ToolDefinition("run_command", "Run", {"type": "object"}, read_only=False)
    parallel_safe = False

    def invoke(self, call, context):
        self.log.append("network.connection", call_id=call.id, host="packages.test", port=443,
                        outcome=self.outcome, by="user" if self.outcome == "allowed" else "policy")
        return "Exit code: 0"


class ProvenanceTests(unittest.TestCase):
    def test_read_is_unmarked_and_mcp_result_marks_across_compaction_and_resume(self):
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", task="Fixture", **STARTED)
            read = Tool(ToolDefinition("read", "Read", {"type": "object"}), lambda _: "file data")
            remote = Tool(ToolDefinition("external", "Look up", {"type": "object"}, source="mcp", read_only=False),
                          Mock(return_value="server data"), external=True)
            registry = ToolRegistry((read, remote))
            allow = lambda _: ToolApproval(True, "--yes")
            execute_tool_batch((ToolCall("local", "read", {}),), registry, log, 1, approve=allow)
            self.assertFalse(log.untrusted)
            execute_tool_batch((ToolCall("first", "external", {}),), registry, log, 2, approve=allow)
            self.assertTrue(log.untrusted)
            # This record stands in for /compact. It covers replay: resume
            # rebuilds the compacted window, and the marker written before it
            # still applies. The live flag never depends on the window.
            log.append("context.compacted", status="ok", trigger="user", tokens=3, input_tokens_after=12,
                       window={"checkpoint": None, "messages": [message_record(AssistantMessage("Summary"))]})
            denied = execute_tool_batch((ToolCall("second", "external", {}),), registry, log, 3, approve=allow)
            self.assertIn("Untrusted context", denied.results[0].text)
            remote.handler.assert_called_once()
            received = Mock(return_value=ToolApproval(True, "user", scope="once"))
            allowed = execute_tool_batch((ToolCall("third", "external", {}),), registry, log, 4, approve=received)
            self.assertEqual(allowed.results[0].text, "server data")
            self.assertIsInstance(received.call_args.args[0], MandatoryApproval)
            self.assertTrue(any("untrusted (mcp)" in line for line in audit_rows(log.path, 10)))
            rows = [json.loads(line) for line in log.path.read_text().splitlines()]
            marker, = [row for row in rows if row["event"] == "security.context_marked"]
            self.assertEqual(marker["version"], 4)
            self.assertEqual(marker["data"], {"call_id": "first", "source": "mcp"})
            restored = restore(log.path, STARTED)
            self.assertTrue(restored.untrusted)
            self.assertEqual(restored.conversation.messages, (AssistantMessage("Summary"),))

    def test_live_marker_survives_an_interrupted_listener(self):
        def interrupt(event, _data):
            if event == "security.context_marked":
                raise KeyboardInterrupt

        with TemporaryDirectory() as tmp, EventLog(Path(tmp), (interrupt,)) as log:
            log.append("session.started", task="Fixture", **STARTED)
            with self.assertRaises(KeyboardInterrupt):
                log.mark_untrusted("first", "mcp")
            self.assertTrue(log.untrusted)
            self.assertTrue(restore(log.path, STARTED).untrusted)

    def legacy_log(self, root, call, tool, approval):
        """Write a log with today's code, then remove what an older writer lacked."""
        with EventLog(root) as log:
            log.append("session.started", task="Fixture", **STARTED)
            read = Tool(ToolDefinition("read_file", "Read", {"type": "object"}), lambda _: "file data")
            tools = (read, tool if isinstance(tool, Tool) else tool(log))
            execute_tool_batch((ToolCall("local", "read_file", {}),), ToolRegistry(tools), log, 1)
            execute_tool_batch((call,), ToolRegistry(tools), log, 2, approve=lambda _: approval)
        without_marker(log.path)
        return log.path

    def test_legacy_log_with_an_mcp_result_or_broker_connection_resumes_marked(self):
        allowed = ToolApproval(True, "--yes")
        mcp = Tool(ToolDefinition("mcp__web__echo", "Echo", {"type": "object"}, source="mcp", read_only=False),
                   lambda _: "server data")
        cases = {
            "MCP result": (ToolCall("echo", "mcp__web__echo", {}), mcp),
            "allowed connection": (ToolCall("fetch", "run_command", {}), lambda log: Connecting(log, "allowed")),
        }
        for name, (call, tool) in cases.items():
            with self.subTest(name), TemporaryDirectory() as tmp:
                path = self.legacy_log(Path(tmp), call, tool, allowed)
                self.assertNotIn("security.context_marked", path.read_text())
                self.assertTrue(restore(path, STARTED).untrusted)

    def test_legacy_log_without_external_results_resumes_unmarked(self):
        mcp = Tool(ToolDefinition("mcp__web__echo", "Echo", {"type": "object"}, source="mcp", read_only=False),
                   Mock(return_value="server data"))
        cases = {
            "refused MCP call": (ToolCall("echo", "mcp__web__echo", {}), mcp, ToolApproval(False, "user")),
            "denied connection": (ToolCall("fetch", "run_command", {}), lambda log: Connecting(log, "address_denied"),
                                  ToolApproval(True, "--yes")),
        }
        for name, (call, tool, approval) in cases.items():
            with self.subTest(name), TemporaryDirectory() as tmp:
                self.assertFalse(restore(self.legacy_log(Path(tmp), call, tool, approval), STARTED).untrusted)
        mcp.handler.assert_not_called()

    def test_child_mark_flows_to_parent_and_then_to_a_new_child(self):
        from contextlib import contextmanager

        from test_subagents import Session, reply
        from wippen.core.context import ContextLimits
        from wippen.tools.subagents import SubagentTool

        @dataclass(frozen=True)
        class ReadingFixture:
            definition = ToolDefinition("read_file", "Read", {"type": "object"})
            parallel_safe = True

            def invoke(self, call, context):
                if call.id == "first-child-result":
                    context.report_untrusted("shell_network")
                return "fixture"

        attempts = iter(("first-child-result", "second-child-result"))

        @contextmanager
        def session(_):
            yield Session(reply(calls=(ToolCall(next(attempts), "read_file", {}),)), reply("Child done."))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with EventLog(root) as log:
                child = SubagentTool(session, lambda: (ReadingFixture(),), workdir=root, log_dir=root,
                                     model="fixture", provider="fixture", system="Fixture",
                                     context_limits=ContextLimits(1000), select_access=True)
                registry = ToolRegistry((child,))
                for index in (1, 2):
                    call = ToolCall(f"child-{index}", "run_subagent", {"task": "Read the fixture.", "access": "read"})
                    self.assertFalse(execute_tool_batch((call,), registry, log, index).results[0].is_error)
                    self.assertTrue(log.untrusted)
                def marker(path):
                    return next(json.loads(line)["data"] for line in path.read_text().splitlines()
                                if json.loads(line)["event"] == "security.context_marked")
                self.assertEqual(marker(log.path), {"call_id": "child-1", "source": "child"})
                children = [marker(path) for path in root.glob("*.jsonl") if path != log.path]
                self.assertCountEqual(children, [
                    {"call_id": "first-child-result", "source": "shell_network"},
                    {"call_id": "child-2", "source": "parent"},
                ])


class MarkedSessionInterfaceTests(unittest.TestCase):
    def test_marked_prompts_accept_only_once_or_deny_despite_a_session_grant(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        call = MandatoryApproval("c1", "mcp__web__echo", {"text": "hi"},
                                 "Untrusted context requires approval for each outbound invocation.")
        request = NetworkRequest("c2", root / "work", Destination("packages.test", 443), human_only=True)
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, "sy", "sy"):
            repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=PlainTextOutput(shown),
                        display_output=PlainTextOutput(shown))
            repl._allowed.add((call.name, json.dumps(call.arguments, sort_keys=True, separators=(",", ":"))))
            # "s" has no binding in these prompts. Only the following "y" answers.
            self.assertEqual(repl._approve_tool(call), ToolApproval(True, "user", scope="once"))
            self.assertEqual(repl.approve_network(request), "once")
        text = shown.getvalue()
        self.assertIn("Untrusted context requires approval for each outbound invocation.", text)
        self.assertIn("Untrusted context requires approval for this destination in each invocation.", text)
        self.assertIn("allow for this invocation", text)
        self.assertNotIn("allow for this session", text)
        self.assertNotIn("remember for this session", text)

    def test_mcp_destination_prompt_says_an_answer_covers_this_call(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        request = NetworkRequest("c1", root / "work", Destination("packages.test", 443), "MCP web", once="this call")
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, "y"):
            repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=PlainTextOutput(shown),
                        display_output=PlainTextOutput(shown))
            self.assertEqual(repl.approve_network(request), "once")
        text = shown.getvalue()
        self.assertIn("y allow for this call · s remember for this session and scope · n deny", text)
        self.assertNotIn("invocation", text)

    def test_status_line_shows_the_marker(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        with create_pipe_input() as keyboard:
            repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=PlainTextOutput(io.StringIO()),
                        display_output=PlainTextOutput(io.StringIO()))
            repl._open_session()
            self.addCleanup(repl._close_session)
            status = lambda: "".join(text for _, text in repl._status())
            self.assertNotIn("untrusted context", status())
            repl.log.mark_untrusted("call", "mcp")
            self.assertIn("untrusted context", status())

    def test_marking_keeps_mcp_servers_running_in_both_cli_modes(self):
        once = lambda _call: ToolApproval(True, "user", scope="once")

        def call_twice(registry, log):
            for turn, text in enumerate(("first", "second"), 1):
                batch = execute_tool_batch((ToolCall(text, "mcp__web__echo", {"text": text}),), registry, log, turn,
                                           approve=once)
                self.assertEqual(batch.results[0].text, text)
                self.assertTrue(log.untrusted)

        for interactive in (True, False):
            packets, prompts, statuses = [], [], []
            with self.subTest(interactive=interactive), TemporaryDirectory() as folder, http_fixture(packets) as url:
                base = Path(folder)
                configuration = base / "config" / "wippen"
                configuration.mkdir(parents=True)
                (configuration / "config.json").write_text(json.dumps({
                    "shell_sandbox": False, "mcp_servers": {"web": {"transport": "streamable-http", "url": url}},
                }))
                work = base / "work"
                work.mkdir()

                def repl_run(repl, resume=None):
                    repl._open_session()
                    call_twice(repl._registry, repl.log)
                    statuses.extend(row["data"]["status"] for row in map(json.loads, repl.log.path.read_text().splitlines())
                                    if row["event"] == "mcp.server")
                    repl._close_session()
                    return 0

                def one_shot(session, log, workdir, *, registry, **_options):
                    call_twice(registry, log)
                    statuses.extend(row["data"]["status"] for row in map(json.loads, log.path.read_text().splitlines())
                                    if row["event"] == "mcp.server")
                    return RunResult("ok", "end_turn", 0, Conversation.start("task"), 1)

                flags = ["--provider", "chat-completions", "--base-url", "http://fixture.test/v1",
                         "--model", "fixture", "--context-window", "16000",
                         "--workdir", str(work), "--log-dir", str(base / "logs")]
                if not interactive:
                    flags += ["--allow-remote-mcp", url.removesuffix("/mcp"), "task"]
                environment = {"XDG_CONFIG_HOME": str(configuration.parent), "WIPPEN_CHAT_API_KEY": "fixture"}
                with patch.dict(os.environ, environment, clear=True), patch.object(cli, "load_dotenv"), \
                        patch.object(Repl, "run", repl_run), patch.object(cli, "run", side_effect=one_shot), \
                        patch("wippen.repl.provider_dialog.confirm", side_effect=lambda *args: prompts.append(args) or True), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(cli_main(flags), 0)
                self.assertEqual(statuses, ["starting", "ready"])
                self.assertEqual([packet["method"] for packet in packets],
                                 ["server/discover", "tools/list", "tools/call", "tools/call"])
                self.assertEqual(len(prompts), 1 if interactive else 0)
