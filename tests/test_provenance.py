"""Qualify session provenance without contacting a model or remote service."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from test_resume import STARTED
from wippen.core.events import EventLog
from wippen.core.messages import AssistantMessage, ToolCall, message_record
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import MandatoryApproval, Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.repl.audit import audit_rows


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
            self.assertTrue(restore(log.path, STARTED).untrusted)

    def test_legacy_session_stays_unmarked(self):
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", task="Fixture", **STARTED)
            self.assertFalse(restore(log.path, STARTED).untrusted)

    def test_child_mark_flows_to_parent_and_then_to_a_new_child(self):
        from contextlib import contextmanager
        from dataclasses import dataclass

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
