"""Replay the issue #277 suffix through the Messages encoder offline."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from wippen.core.events import EventLog
from wippen.core.messages import (
    AssistantMessage, Conversation, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, message_record,
    result_record,
)
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolDefinition
from wippen.providers.anthropic_messages import AnthropicSession, _encode_messages
from wippen.providers.media import WireMedia


class ToolAdditionOrderTests(unittest.TestCase):
    def setUp(self):
        self.tool = ToolDefinition("mcp__x__y", "d", {"type": "object"}, source="mcp")
        self.call = ToolCall("c1", "load_tool", {"name": self.tool.name})
        self.native = NativeContent("anthropic", (
            {"type": "tool_use", "id": "c1", "name": "load_tool", "input": self.call.arguments},
        ))
        self.assistant = AssistantMessage("", (self.call,), self.native)
        self.result = ToolResult("c1", "Loaded.")
        self.batch = ToolMessage((self.result,), (self.tool,))
        self.session = AnthropicSession(SimpleNamespace(base_url="https://api.anthropic.com"), "claude-haiku-5-5",
                                        "S", tools=(self.tool,))

    def encode(self, conversation):
        return _encode_messages(conversation, WireMedia(self.session), inline_tools=True)

    def test_issue_277_reproduction(self):
        base = Conversation.start("t").append(self.assistant).append(self.batch)
        conversation = base.append(UserMessage("new input after an interrupted run"))
        wire = self.encode(conversation)
        self.assertEqual([message["role"] for message in wire], ["user", "assistant", "user", "user", "system"])
        self.assertEqual(wire[:3], self.encode(base)[:3])
        self.assertEqual(wire[-1], self.encode(base)[-1])

    def test_keeps_signed_prefix_when_adding_the_next_later_user(self):
        conversation = (Conversation.start("t").append(self.assistant).append(self.batch)
                        .append(UserMessage("First input after the interruption")))
        reply = AssistantMessage("Reply.", native=NativeContent("anthropic", (
            {"type": "thinking", "thinking": "Kept thought.", "signature": "fixture-signature"},
            {"type": "text", "text": "Reply."},
        )))
        sent = self.encode(conversation)
        following = self.encode(conversation.append(reply).append(UserMessage("Another input")))
        self.assertEqual(following[:len(sent)], sent)
        self.assertEqual(following[-2]["content"], list(reply.native.items))

    def test_legacy_log_with_kept_batch_and_unsent_input_reencodes(self):
        start = {"task": "t", "provider": "anthropic", "model": "claude-haiku-5-5"}
        summary = {"type": "compaction", "content": "Older conversation", "signature": "signed"}
        continuation = UserMessage("Keep previous results.", kind="compaction_resume")
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", **start)
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(self.assistant), tokens=10)
            log.append("tool.finished", **result_record(self.result))
            log.append("tool.loaded", turn=1, definitions=[asdict(self.tool)])
            log.append("turn.finished", turn=1)
            log.append("session.finished", answer="", tokens=10)
            legacy = restore(log.path, start).conversation
            with_input = legacy.append(UserMessage("new input after an interrupted run"))
            self.assertEqual([row["role"] for row in self.encode(with_input)][-3:], ["user", "user", "system"])
            user = UserMessage("new input retained after compaction")
            log.append("user.message", turn=2, text=user.text)
            log.append("context.compacted", trigger="automatic", turn=2, status="ok", tokens=0, window={
                "checkpoint": {"protocol": "anthropic", "items": [summary]},
                "messages": [message_record(item) for item in (self.assistant, self.batch, continuation, user)],
            })
            log.append("model.finished", message=message_record(AssistantMessage("Done.", native=NativeContent(
                "anthropic", ({"type": "text", "text": "Done."},),
            ))), tokens=1)
            log.append("reply.finished", answer="Done.", tokens=1)
            replay = restore(log.path, start).conversation
        wire = self.encode(replay)
        self.assertEqual([row["role"] for row in wire], ["assistant", "assistant", "user", "user", "system", "assistant"])
        self.assertEqual(wire[0]["content"], [summary])
        self.assertEqual(wire[2]["content"][0]["type"], "tool_result")
        self.assertEqual(wire[2]["content"][1]["text"], continuation.text)
        self.assertEqual(wire[3]["content"], user.text)
