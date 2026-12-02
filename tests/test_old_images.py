"""Test the safe application and replay boundaries with a fixture selection rule."""

import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wippen.core.attachments import ImageBlock, PdfBlock, TextBlock
from wippen.core.compaction import compact_context
from wippen.core.context import PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession
from wippen.core.messages import (
    AssistantMessage, Conversation, ModelReply, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage,
    content_fields, message_record,
)
from wippen.core.old_images import ImagePosition, PLACEHOLDER, old_images, replace_in_managed_window, select_old_images
from wippen.core.sessions import restore

IMAGE = ImageBlock(b"fixture pixels", "image/png")


class SummarySession(ModelSession):
    def __init__(self):
        self.requests = 0

    def prepare(self, conversation, *, allow_tools):
        def send(*callbacks):
            self.requests += 1
            return ModelReply(AssistantMessage("Earlier notes."), "end_turn", "end_turn", {}, 5)

        return PreparedTurn(100, None, send)


class OldImageTests(unittest.TestCase):
    def test_candidate_and_placeholder_keep_tool_pairing_and_other_media(self):
        result = ToolResult.from_blocks("look", (TextBlock("See image"), IMAGE, PdfBlock(b"%PDF-1.4")))
        call = AssistantMessage("", (ToolCall("look", "read", {}),))
        tool = ToolMessage((result,))
        original = Conversation("start", (UserMessage("start"), call, tool))
        candidate, = old_images(original)
        self.assertEqual((candidate.position, candidate.size_bytes), (ImagePosition(2, 1, "look"), len(IMAGE.data)))

        new_window = Conversation("start", (UserMessage("summary"), call, tool))
        changed, audit = replace_in_managed_window(original, new_window, (candidate.position,))
        self.assertEqual(changed.messages[-1].results[0].content_blocks,
                         (TextBlock("See image"), TextBlock(PLACEHOLDER), result.content_blocks[-1]))
        self.assertEqual(changed.messages[-1].results[0].call_id, call.calls[0].id)
        self.assertIs(original.messages[-1], tool)
        self.assertEqual(audit[0]["target"], "window")
        self.assertEqual(audit[0]["call_id"], "look")
        self.assertEqual(audit[0]["sha256"], sha256(IMAGE.data).hexdigest())
        self.assertEqual(audit[0]["message_index"], 2)

        native = Conversation("start", (call, tool), NativeContent("native", ({"opaque": True},)))
        self.assertEqual(replace_in_managed_window(original, native, (candidate.position,)), (native, ()))

    def test_default_overflow_with_old_images_keeps_original_window(self):
        conversation = Conversation.start(UserMessage.from_blocks((IMAGE,))).append(AssistantMessage("Past answer."))
        session = SummarySession()
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            result = compact_context(session, conversation, log, turn=2, trigger="overflow",
                                     before=None, allowed_input=1000, allow_tools=True, budget=None)
            self.assertEqual(log.sequence, 0)
        self.assertEqual((result.status, session.requests), ("context_limit", 0))
        self.assertIs(result.conversation, conversation)

    def test_above_limit_manual_or_automatic_compaction_refuses_when_policy_is_missing(self):
        conversation = Conversation.start(UserMessage.from_blocks((IMAGE,))).append(AssistantMessage("Past answer."))
        for trigger in ("automatic", "user"):
            with self.subTest(trigger=trigger), TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
                session = SummarySession()
                result = compact_context(session, conversation, log, turn=2, trigger=trigger,
                                         before=1001, allowed_input=1000, allow_tools=True, budget=None)
                self.assertEqual((result.status, session.requests), ("context_limit", 0))
                self.assertIn("images that cannot yet be cleared", result.error)

    def test_over_limit_can_compact_when_images_are_all_kept(self):
        recent = UserMessage.from_blocks((TextBlock("Recent"), IMAGE))
        conversation = Conversation("First", (UserMessage("First"), AssistantMessage("First answer"),
                                             recent, AssistantMessage("Second answer")))
        for trigger in ("automatic", "user", "overflow"):
            with self.subTest(trigger=trigger), TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
                session = SummarySession()
                result = compact_context(session, conversation, log, turn=2, trigger=trigger,
                                         before=1001, allowed_input=1000, allow_tools=True, budget=None)
                self.assertEqual((result.status, session.requests), ("ok", 1))
                self.assertIs(result.conversation.messages[1], recent)

    def test_rejects_selector_position_before_cut(self):
        conversation = Conversation("First", (UserMessage.from_blocks((IMAGE,)), AssistantMessage("First answer"),
                                             UserMessage("Second"), AssistantMessage("Second answer")))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log, patch(
            "wippen.core.old_images.select_old_images", return_value=(ImagePosition(0, 0),),
        ):
            result = compact_context(SummarySession(), conversation, log, turn=2, trigger="user",
                                     before=300, allowed_input=1000, allow_tools=True, budget=None)
        self.assertEqual(result.status, "compaction_error")
        self.assertIn("retained suffix", result.error)

    @unittest.skip("Enable when the author supplies the old-image selection policy.")
    def test_author_selector_returns_only_effective_positions(self):
        conversation = Conversation("First", (UserMessage.from_blocks((IMAGE,)), UserMessage.from_blocks((IMAGE,))))
        candidates = old_images(conversation)
        # The remaining image accounts for the entire 2,048-token excess.
        picked = select_old_images(candidates, cut=1, input_tokens=2148, allowed_input=100)
        self.assertEqual(picked, (candidates[1].position,))

    @unittest.skip("Enable when the author supplies the old-image selection policy.")
    def test_author_selector_cannot_choose_a_summarized_image(self):
        conversation = Conversation.start(UserMessage.from_blocks((IMAGE,)))
        self.assertEqual(select_old_images(old_images(conversation), cut=1, input_tokens=1001, allowed_input=1000), ())

    def test_managed_substitution_is_durable_and_keeps_the_original_blob(self):
        first = UserMessage("First")
        recent = UserMessage.from_blocks((TextBlock("Recent"), IMAGE))
        old_reply = AssistantMessage("First answer")
        recent_reply = AssistantMessage("Recent answer")
        conversation = Conversation("First", (first, old_reply, recent, recent_reply))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", task=None)
            for turn, (message, reply) in enumerate(((first, old_reply), (recent, recent_reply)), 1):
                log.append("user.message", text=message.text, **content_fields(message, log.attachments))
                log.append("turn.started", turn=turn, allow_tools=True)
                log.append("model.finished", message=message_record(reply, log.attachments))
                log.append("reply.finished", answer=reply.text, tokens=0)
            with patch("wippen.core.old_images.select_old_images", return_value=(ImagePosition(2, 1),)) as select:
                result = compact_context(SummarySession(), conversation, log, turn=2, trigger="user",
                                         before=250, allowed_input=1000, allow_tools=True, budget=None)
            select.assert_called_once_with(old_images(conversation), cut=2, input_tokens=250, allowed_input=1000)
            last = json.loads(log.path.read_text().splitlines()[-1])["data"]
            self.assertEqual(last["media_replacements"][0]["message_index"], 2)
            self.assertEqual(last["media_replacements"][0]["block_index"], 1)
            self.assertEqual(restore(log.path, {}).conversation, result.conversation)
            self.assertIn(PLACEHOLDER, result.conversation.messages[1].text)
            self.assertEqual(list(log.path.with_suffix(".attachments").joinpath("sha256").iterdir())[0].read_bytes(), IMAGE.data)
