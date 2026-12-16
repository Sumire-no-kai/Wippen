"""Exercise cost limits with known fixed prices and no model service."""

import io
import os
import unittest
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from catalog_fixture import cli_main
from wippen.core.context import ContextLimits, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, ToolCall
from wippen.core.tool_registry import Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.tools.subagents import SubagentTool


class CostLimitTests(unittest.TestCase):
    def test_child_spend_reaches_the_same_message_limit(self):
        class Session(ModelSession):
            def __init__(self, reply):
                self.reply = reply

            def prepare(self, conversation, *, allow_tools):
                return PreparedTurn(50, None, lambda *_: self.reply)

        def price(_start, usage, *_args, **_kw):
            return Decimal(usage["usd"])

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            limits = ContextLimits(10_000)
            search = Tool(ToolDefinition("search_files", "Search fixture.", {"type": "object"}), lambda _: "found")
            child = Session(ModelReply(AssistantMessage("child answer"), "end_turn", "end_turn", {"usd": "0.04"}, 1))
            capability = SubagentTool(
                lambda _: nullcontext(child), lambda: (search,), workdir=root, log_dir=root,
                model="fixture", provider="fixture", system="", context_limits=limits, price=price,
            )
            called = []
            writer = Tool(ToolDefinition("write_fixture", "Record a write.", {"type": "object"}, read_only=False),
                          lambda _: called.append("write") or "written")
            calls = (
                ToolCall("delegate", capability.definition.name, {"task": "Review the fixture."}),
                ToolCall("write", writer.definition.name, {}),
            )
            parent = Session(ModelReply(AssistantMessage("", calls), "tool_use", "tool_use", {"usd": "0.01"}, 1))
            with EventLog(root, price=price) as log:
                result = run(
                    parent, log, root, conversation=Conversation.start("parent"), context_limits=limits, max_turns=None,
                    token_budget=None, max_cost=Decimal("0.05"), on_text=lambda _: None,
                    registry=ToolRegistry((capability, writer)), approve_tool=lambda _: ToolApproval(True, "user"),
                )
                self.assertEqual((result.stop_reason, result.last_turn, result.tokens), ("cost_limit", 1, 2))
                self.assertEqual(log.cost.known_usd, Decimal("0.05"))
                self.assertEqual(called, [])
                paired = result.conversation.messages[-1].results
                self.assertEqual([(item.call_id, item.is_error) for item in paired], [("delegate", False), ("write", True)])
                self.assertEqual(paired[1].text, "Tool skipped: cost_limit.")

    def test_limit_stops_tool_dispatch_and_starts_fresh_with_each_input(self):
        class Session(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                reply = ModelReply(AssistantMessage("", (ToolCall("read", "touch", {}),)),
                                   "tool_use", "tool_use", {"tokens": 1}, 1)
                return PreparedTurn(50, None, lambda *_: reply)

        requests = []
        registry = ToolRegistry((Tool(ToolDefinition("touch", "A fixture.", {"type": "object"}),
                                      lambda _: requests.append("touch")),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp), price=lambda *_args, **_kw: Decimal("0.04")) as log:
            log.append("session.started", task=None)
            for turn in (1, 2):
                result = run(
                    Session(), log, Path(tmp), conversation=Conversation.start(f"message {turn}"),
                    first_turn=turn, context_limits=ContextLimits(10_000), max_turns=None,
                    token_budget=None, max_cost=Decimal("0.04"), on_text=lambda _: None, registry=registry,
                )
                self.assertEqual((result.stop_reason, result.tokens), ("cost_limit", 1))
                self.assertTrue(result.conversation.messages[-1].results[0].is_error)
            self.assertEqual(requests, [])
            self.assertEqual(log.cost.known_usd, Decimal("0.08"))

    def test_unpriced_usage_stops_a_bounded_run_before_another_request(self):
        class Session(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                reply = ModelReply(AssistantMessage("", (ToolCall("read", "touch", {}),)),
                                   "tool_use", "tool_use", None, 1)
                return PreparedTurn(50, None, lambda *_: reply)

        with TemporaryDirectory() as tmp, EventLog(Path(tmp), price=lambda *_args, **_kw: None) as log:
            result = run(
                Session(), log, Path(tmp), conversation=Conversation.start("A task"),
                context_limits=ContextLimits(10_000), max_turns=None, token_budget=None,
                max_cost=Decimal("1"), on_text=lambda _: None, registry=ToolRegistry(()),
            )
        self.assertEqual(result.stop_reason, "error")
        self.assertIn("cannot be enforced", result.model_error)
        self.assertEqual(result.last_turn, 1)

    def test_unknown_origin_is_rejected_before_opening_a_client(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture"}, clear=True),
            patch("wippen.cli.load_dotenv"), patch("anthropic.Anthropic") as client,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
            self.assertRaises(SystemExit) as stopped,
        ):
            cli_main(["--provider", "anthropic", "--workdir", directory,
                      "--base-url", "https://proxy.invalid", "--max-cost", "0.1", "Try the fixture"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("--max-cost requires catalog pricing", stderr.getvalue())
        client.assert_not_called()


class CostLimitRetryAndAnswerTests(unittest.TestCase):
    def test_a_retry_before_output_and_a_finished_answer_under_a_limit(self):
        from wippen.core.messages import RetryableModelError

        class Session(ModelSession):
            calls = 0

            def prepare(self, conversation, *, allow_tools):
                def send(*_):
                    Session.calls += 1
                    if Session.calls == 1:
                        raise RetryableModelError("rate_limit", "429 before output", retry_after=0)
                    return ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {"usd": "0.09"}, 1)

                return PreparedTurn(50, None, send)

        def price(_start, usage, *_args, **_kw):
            return Decimal(usage["usd"]) if usage else None

        with TemporaryDirectory() as tmp, EventLog(Path(tmp), price=price) as log, \
                patch("wippen.core.retries.sleep"):
            result = run(
                Session(), log, Path(tmp), conversation=Conversation.start("A task"),
                context_limits=ContextLimits(10_000), max_turns=None, token_budget=None,
                max_cost=Decimal("0.05"), on_text=lambda _: None, registry=ToolRegistry(()),
            )
        # The failed attempt is retried, and the finished answer keeps its own stop reason
        # although it crossed the limit; the unknown charge stays visible in the total.
        self.assertEqual((Session.calls, result.stop_reason, result.answer), (2, "end_turn", "done"))
        self.assertEqual((log.cost.known_usd, log.cost.unpriced_calls), (Decimal("0.09"), 1))
