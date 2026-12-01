import json
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.attachments import ImageBlock, TextBlock
from wippen.events import EventLog, LogUnavailable, delete_session
from wippen.messages import Conversation, NativeContent, ToolResult, UserMessage, content_fields, message_record, result_record
from wippen.sessions import ResumeError, restore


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
