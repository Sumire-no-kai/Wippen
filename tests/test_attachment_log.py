import json
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.attachments import ImageBlock, TextBlock
from wippen.events import EventLog, LogUnavailable, delete_session
from wippen.messages import (
    AssistantMessage, Conversation, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage,
    content_fields, message_record, result_record,
)
from wippen.sessions import ResumeError, restore
from wippen.tool_batches import execute_tool_batch
from wippen.tools import ToolRegistry


class AttachmentLogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.image = ImageBlock(b"original", "image/png")
        self.user = UserMessage.from_blocks((TextBlock("see "), self.image))

    def records(self, log):
        return [json.loads(line) for line in log.path.read_text().splitlines()]

    def test_initial_and_later_transitions_stay_on_v2_after_resume(self):
        for interactive in (True, False):
            with self.subTest(interactive=interactive), EventLog(self.root) as log:
                if interactive:
                    log.append("session.started", task=None)
                    log.append("user.message", text=self.user.text, **content_fields(self.user, log.attachments))
                    log.append("reply.finished", answer="done", tokens=0)
                else:
                    log.append("session.started", task=self.user.text, **content_fields(self.user, log.attachments, key="task_blocks"))
                log.append("session.finished", answer="done", tokens=0)
            restored = restore(log.path, {})
            self.assertEqual(restored.conversation, Conversation.start(self.user))
            self.assertEqual(self.records(log)[0]["version"], 1 if interactive else 2)
            with EventLog.reopen(log.path, restored.session_id, restored.sequence, restored.read_size) as later:
                later.append("session.resumed")
            self.assertEqual(self.records(log)[-1]["version"], 2)
            self.assertEqual(restore(log.path, {}).conversation, Conversation.start(self.user))

    def test_resume_validates_source_even_after_rollback_or_compaction(self):
        for kind in ("interrupted", "compacted"):
            with self.subTest(kind=kind), EventLog(self.root) as log:
                log.append("session.started", task="initial")
                log.append("user.message", text=self.user.text, **content_fields(self.user, log.attachments))
                if kind == "compacted":
                    checkpoint = NativeContent("openai", ({"content_blocks": "native", "image_url": "data:image/png;base64,QQ=="},))
                    log.append("context.compacted", status="ok", window={
                        "messages": [message_record(UserMessage("summary"))], "checkpoint": asdict(checkpoint)})
                    log.append("reply.finished", answer="ok", tokens=0)
            restored = restore(log.path, {})
            if kind == "compacted":
                self.assertEqual(restored.conversation.checkpoint, checkpoint)
            else:
                self.assertEqual(restored.conversation, Conversation.start("initial"))
            blob, = (log.path.with_suffix(".attachments") / "sha256").iterdir()
            original = blob.read_bytes()
            for bad in (b"short", b"x" * len(original), None):
                if bad is None:
                    blob.unlink()
                else:
                    blob.write_bytes(bad)
                with self.assertRaisesRegex(ResumeError, "sequence 2"):
                    restore(log.path, {})

    def test_media_first_appears_in_tool_and_checkpoint(self):
        with EventLog(self.root) as log:
            log.append("session.started", task="preview")
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message={"role": "assistant", "text": "", "calls": [
                {"id": "a", "name": "preview", "arguments": {}}], "native": None})
            result = ToolResult.from_blocks("a", (self.image,))
            log.append("tool.finished", **result_record(result, log.attachments))
            log.append("turn.finished")
        self.assertEqual([r["version"] for r in self.records(log)], [1, 1, 1, 2, 2])
        restored = restore(log.path, {})
        self.assertEqual(restored.conversation.messages[-1].results, (result,))
        with EventLog.reopen(log.path, restored.session_id, restored.sequence, restored.read_size, version=restored.version) as later:
            later.append("context.compacted", status="ok", window={
                "messages": [message_record(m, later.attachments) for m in restored.conversation.messages], "checkpoint": None})
        self.assertEqual(restore(log.path, {}).conversation, restored.conversation)

    def test_bad_versions_and_projections_report_sequence(self):
        with EventLog(self.root) as log:
            log.append("session.started", task=None)
            log.append("user.message", text=self.user.text, **content_fields(self.user, log.attachments))
            log.append("reply.finished", answer="ok", tokens=0)
        records = self.records(log)
        for seq, field, value in ((1, "version", 2), (2, "version", 1), (2, "version", 3), (3, "version", 1),
                                  (2, "text", "wrong"), (2, "content_blocks", [{"type": "url"}])):
            changed = json.loads(json.dumps(records))
            owner = changed[seq - 1] if field == "version" else changed[seq - 1]["data"]
            owner[field] = value
            log.path.write_text("".join(json.dumps(r) + "\n" for r in changed))
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ResumeError, f"sequence {seq}"):
                restore(log.path, {})

    def test_reopening_a_media_log_carries_forward_its_recorded_cost(self):
        charge = {"currency": "USD", "known_usd": "0.031", "priced_calls": 1, "unpriced_calls": 0}
        with EventLog(self.root) as log:
            log.append("session.started", task=self.user.text, **content_fields(self.user, log.attachments, key="task_blocks"))
            log.append("subagent.linked", call_id="child", child_session_id="other", tokens=4, cost=charge)
        saved = restore(log.path, {})
        with EventLog.reopen(log.path, saved.session_id, saved.sequence, saved.read_size,
                             version=saved.version, cost=saved.cost) as continued:
            continued.append("session.resumed")
            continued.append("session.finished", answer="done", tokens=4)
        final = self.records(log)[-1]
        self.assertEqual(final["version"], 2)
        self.assertEqual(final["data"]["cost"]["total_usd"], "0.031")

    def test_damaged_blob_yields_a_replayable_error_result_for_its_call(self):
        calls = (ToolCall("a", "preview", {}), ToolCall("b", "caption", {}))
        media = ToolResult.from_blocks("a", (self.image,))
        caption = ToolResult("b", "Still available")
        with EventLog(self.root) as log:
            ref = log.attachments.write(self.image)
            blob = log.path.with_suffix(".attachments") / "sha256" / ref["sha256"]
            blob.write_bytes(b"tampered")
            with self.assertRaisesRegex(OSError, "failed verification"):
                log.attachments.write(self.image)
            log.append("session.started", task="preview")
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(AssistantMessage("", calls)))
            batch = execute_tool_batch(calls, ToolRegistry([]), log, 1,
                                       resolve=lambda call: media if call.id == "a" else caption)
            log.append("turn.finished")
        failed, succeeded = batch.results
        self.assertEqual((failed.call_id, failed.is_error, failed.content_blocks), ("a", True, ()))
        self.assertIn("archive", failed.text)
        self.assertEqual(succeeded, caption)
        records = self.records(log)
        started = [row["data"]["call_id"] for row in records if row["event"] == "tool.started"]
        finished = [row["data"] for row in records if row["event"] == "tool.finished"]
        self.assertEqual(started, ["a", "b"])
        self.assertEqual([row["call_id"] for row in finished], started)
        self.assertEqual(finished[0]["text"], failed.text)
        self.assertNotIn("content_blocks", finished[0])
        self.assertEqual(restore(log.path, {}).conversation.messages[-1], ToolMessage(batch.results))

    def test_delete_requires_lock_and_removes_only_this_session(self):
        with EventLog(self.root) as parent, EventLog(self.root) as child:
            for log in (parent, child):
                log.append("session.started", task=self.user.text, **content_fields(self.user, log.attachments, key="task_blocks"))
            with self.assertRaises(LogUnavailable):
                delete_session(child.path)
        delete_session(child.path)
        self.assertFalse(child.path.exists())
        self.assertFalse(child.path.with_suffix(".attachments").exists())
        self.assertEqual(restore(parent.path, {}).conversation, Conversation.start(self.user))
