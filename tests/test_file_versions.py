"""Ensure session file observations protect writes and survive replay."""

from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_subagents import Session, entries, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.loop import run
from wippen.core.messages import Conversation, ToolCall
from wippen.core.session_open import open_session
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval
from wippen.tools.builtins import builtin_registry
from wippen.tools.extensions import SkillCatalog
from wippen.tools.workspace import Workspace


def execute(registry, log, call, turn=1):
    return execute_tool_batch(
        (call,), registry, log, turn, approve=lambda _: ToolApproval(True, "user"),
    ).results[0]


class StaleWriteTests(unittest.TestCase):
    def test_skill_resource_read_protects_the_same_workspace_path(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bundle = root / "library" / "demo"
            bundle.mkdir(parents=True)
            (bundle / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Test skill\n---\nRead the notes.", encoding="utf-8",
            )
            target = bundle / "notes.txt"
            target.write_text("original", encoding="utf-8")
            workspace = Workspace(root)
            catalog = SkillCatalog((bundle.parent,), check_private=workspace.check_private)
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(
                workspace, log, wrap_read_tool=catalog.wrap_tools, resolve_skill=catalog.bind_resource,
            )
            read = ToolCall("read", "read_file", {"path": "skill:demo/notes.txt"})
            write = ToolCall("write", "write_file", {"path": "library/demo/notes.txt", "text": "replacement"})

            with log:
                self.assertEqual(execute(registry, log, read).text, "original")
                target.write_text("outside change", encoding="utf-8")
                stale = execute(registry, log, write)
                self.assertTrue(stale.is_error)
                self.assertIn("Read it again", stale.text)
                self.assertEqual(target.read_text(), "outside change")
                self.assertEqual(execute(registry, log, read).text, "outside change")
                self.assertFalse(execute(registry, log, write).is_error)
            self.assertEqual(target.read_text(), "replacement")

    def test_partial_read_detects_changes_elsewhere_and_reread_allows_consecutive_edits(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "notes.txt"
            target.write_text("first\nsecond\n", encoding="utf-8")
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            read = ToolCall("page", "read_file", {"path": "notes.txt", "start_line": 1, "end_line": 1})
            edit = ToolCall("edit", "edit_file", {"path": "notes.txt", "old_text": "first", "new_text": "changed"})
            overwrite = ToolCall("write", "write_file", {"path": "notes.txt", "text": "overwrite"})
            with log:
                self.assertEqual(execute(registry, log, read).text, "first\n")
                target.write_text("first\nexternal\n", encoding="utf-8")
                for call in (edit, overwrite):
                    self.assertIn("Read it again", execute(registry, log, call).text)
                self.assertEqual(target.read_text(), "first\nexternal\n")
                self.assertFalse(execute(registry, log, read).is_error)
                self.assertFalse(execute(registry, log, edit).is_error)
                self.assertFalse(execute(registry, log, ToolCall("edit-2", "edit_file", {
                    "path": "notes.txt", "old_text": "changed", "new_text": "final",
                })).is_error)
            self.assertEqual(target.read_text(), "final\nexternal\n")
            observations = [row["data"]["file_version"] for row in entries(log.path)
                            if row["event"] == "tool.finished" and "file_version" in row["data"]]
            self.assertEqual(observations[0], {"path": str(target), "sha256": sha256(b"first\nsecond\n").hexdigest()})
            self.assertEqual(observations[-1]["sha256"], sha256(b"final\nexternal\n").hexdigest())
            self.assertEqual(len(observations), 4)

    def test_restored_session_rejects_a_newer_file_and_another_session_can_write_it(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "notes.txt"
            target.write_text("original", encoding="utf-8")
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            fields = {"workdir": str(root), "provider": "fixture", "model": "fixture"}
            read = ToolCall("read", "read_file", {"path": "notes.txt"})
            with log:
                log.append("session.started", task="Read the notes.", **fields)
                result = run(Session(reply(calls=(read,)), reply("Read.")), log, root,
                             conversation=Conversation.start("Read the notes."), first_turn=1,
                             context_limits=ContextLimits(100), max_turns=None, token_budget=None,
                             on_text=lambda _: None, registry=registry)
                log.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
            target.write_text("outside change", encoding="utf-8")
            restored = restore(log.path, fields)
            write = ToolCall("write", "write_file", {"path": "notes.txt", "text": "approved replacement"})
            with open_session(root / "logs", registry, lambda _: nullcontext(Session()), restored=restored) as opening:
                opening.start(fields)
                stale = execute(opening.registry, opening.log, write, restored.last_turn + 1)
            self.assertTrue(stale.is_error)
            self.assertIn("Read it again", stale.text)
            self.assertEqual(target.read_text(), "outside change")
            # Reusing the registry does not borrow another agent's observations.
            with EventLog(root / "logs") as other:
                self.assertFalse(execute(registry, other, write).is_error)
            self.assertEqual(target.read_text(), "approved replacement")

    def test_unread_creation_is_recorded_and_missing_previous_version_cannot_be_recreated(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "new.txt"
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            write = ToolCall("write", "write_file", {"path": "new.txt", "text": "created"})
            with log:
                self.assertFalse(execute(registry, log, write).is_error)
                self.assertEqual(log.file_versions[str(target)], sha256(b"created").hexdigest())
                target.unlink()
                self.assertIn("Read it again", execute(registry, log, write).text)
                self.assertFalse(target.exists())
