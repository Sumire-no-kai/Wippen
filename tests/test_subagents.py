import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event

from wippen.context import ContextLimits, InputCount, PreparedTurn
from wippen.events import EventLog
from wippen.loop import run
from wippen.messages import AssistantMessage, ModelReply, ToolCall
from wippen.subagents import SubagentTool
from wippen.tools import Tool, ToolContext, ToolDefinition, ToolRegistry, read_file_tool


def reply(text="", calls=(), tokens=10):
    stop = "tool_use" if calls else "end_turn"
    return ModelReply(AssistantMessage(text, calls), stop, stop, {"total_tokens": tokens}, tokens)


class Session:
    tools = ()

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.conversations = []

    def prepare(self, conversation, *, allow_tools):
        self.conversations.append(conversation)
        step = next(self.steps)
        return PreparedTurn(10, lambda: InputCount(5), step if callable(step) else lambda *_: step)


def make_tool(root, child_factory, **options):
    def read_tools():
        return (
            read_file_tool(root),
            Tool(ToolDefinition("search_files", "Search fixture", {"type": "object"}), lambda _: "scores.csv"),
            Tool(ToolDefinition("write_file", "Write fixture", {"type": "object"}, read_only=False), lambda _: "unexpected"),
            Tool(ToolDefinition("mcp_search", "MCP fixture", {"type": "object"}, source="mcp"), lambda _: "unexpected"),
        )

    return SubagentTool(
        child_factory, read_tools, workdir=root, log_dir=root / "logs",
        model="mock-model", provider="openai", system="Read-only fixture",
        context_limits=ContextLimits(100), **options,
    )


def entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class SubagentTests(unittest.TestCase):
    def test_child_has_isolated_history_allowlisted_tools_links_and_parent_usage(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("scores.csv").write_text("78.75")
            child = Session(reply(calls=(
                ToolCall("read", "read_file", {"path": "scores.csv"}),
                ToolCall("search", "search_files", {}),
                ToolCall("write", "write_file", {}),
                ToolCall("recurse", "run_readonly_subagent", {"task": "try again"}),
            )), reply("Matches: 78.75"))

            @contextmanager
            def factory(definitions):
                self.assertEqual([item.name for item in definitions], ["read_file", "search_files"])
                yield child

            tool = make_tool(root, factory)
            call = ToolCall("delegate", tool.definition.name, {"task": "Inspect the score."})
            parent = Session(reply(calls=(call,), tokens=5), reply("Parent answer.", tokens=5))
            with EventLog(root / "logs") as parent_log:
                result = run(
                    parent, parent_log, root, task="Parent task.", max_turns=3, token_budget=100,
                    context_limits=ContextLimits(100), on_text=lambda _: None, registry=ToolRegistry((tool,)),
                )
            parent_events = entries(parent_log.path)
            link = next(row["data"] for row in parent_events if row["event"] == "subagent.linked")
            child_events = entries(root / "logs" / f"{link['child_session_id']}.jsonl")

        self.assertEqual(result.tokens, 30)
        self.assertEqual(link["tokens"], 20)
        self.assertEqual((link["call_id"], link["turn"]), ("delegate", 1))
        self.assertEqual(child_events[0]["data"]["parent_session_id"], parent_log.session_id)
        self.assertEqual(child_events[0]["data"]["parent_call_id"], "delegate")
        self.assertEqual(child.conversations[0].messages[0].text, "Inspect the score.")
        child_results = child.conversations[1].messages[-1].results
        self.assertEqual([item.is_error for item in child_results], [False, False, True, True])
        self.assertEqual(parent.conversations[1].messages[-1].results[0].text, "Matches: 78.75")

    def test_timeout_is_a_paired_error_and_links_the_child(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                yield Session()

            tool = make_tool(root, factory, timeout=0)
            reports = []
            result = ToolRegistry((tool,)).execute(
                ToolCall("x", tool.definition.name, {"task": "Look it up."}),
                context=ToolContext("parent", 1, lambda: False, lambda *data: reports.append(data)),
            )
            self.assertIn("timed out", result.text)
            self.assertTrue(result.is_error)
            child_id, tokens = reports[0]
            self.assertIsNone(tokens)
            self.assertEqual(entries(root / "logs" / f"{child_id}.jsonl")[-1]["data"]["stop_reason"], "cancelled")

    def test_serial_child_interrupt_stops_parent_and_retains_linkage(self):
        def interrupt(*_):
            raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                yield Session(interrupt)

            tool = make_tool(root, factory)
            call = ToolCall("delegate", tool.definition.name, {"task": "Inspect this."})
            with EventLog(root / "logs") as log:
                result = run(
                    Session(reply(calls=(call,))), log, root, task="Parent task.", max_turns=3,
                    token_budget=100, context_limits=ContextLimits(100), on_text=lambda _: None,
                    registry=ToolRegistry((tool,)),
                )
            log_entries = entries(log.path)
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertTrue(any(row["event"] == "subagent.linked" for row in log_entries))
        finished = next(row["data"] for row in log_entries if row["event"] == "tool.finished")
        self.assertEqual(finished["status"], "interrupted")

    def test_child_concurrency_limit_does_not_start_an_extra_session(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            occupied = Barrier(3)
            release = Event()

            def block(*_):
                occupied.wait(timeout=5)
                release.wait(timeout=5)
                return reply("child answer")

            @contextmanager
            def factory(_):
                yield Session(block)

            tool = make_tool(root, factory, max_concurrent=2)
            registry = ToolRegistry((tool,))

            def invoke(index):
                return registry.execute(
                    ToolCall(str(index), tool.definition.name, {"task": "Read."}),
                    context=ToolContext("parent", 1, lambda: False, lambda *_: None),
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                active = (pool.submit(invoke, 1), pool.submit(invoke, 2))
                try:
                    occupied.wait(timeout=5)
                    refused = invoke(3)
                    self.assertTrue(refused.is_error)
                    self.assertIn("limit", refused.text)
                finally:
                    release.set()
                self.assertFalse(any(future.result().is_error for future in active))
