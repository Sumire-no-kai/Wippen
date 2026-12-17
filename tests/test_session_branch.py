import io
from dataclasses import replace
import hashlib
import unittest
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from test_media_submission import IMAGE
from test_repl import MockAnthropic, events_of, settings, workspace
from test_subagents import Session, reply
from wippen.core.events import EventLog
from wippen.core.file_checkpoints import FileCopyStore
from wippen.core.messages import ToolCall
from wippen.core.rule_items import Item
from wippen.core.sessions import list_sessions, restore
from wippen.core.session_open import CurrentLog
from wippen.core.saved_outputs import OutputStore, SavedOutput
from wippen.core.tool_registry import ToolApproval, ToolDefinition
from wippen.repl.checkpoint_commands import connect_checkpoints
from wippen.repl.session import Repl
from wippen.tools.builtins import builtin_registry
from wippen.tools.recall_past import search_past
from wippen.tools.workspace import Workspace


class MediaSession(Session):
    def validate_input(self, message):
        pass


class BranchTests(unittest.TestCase):
    def setUp(self):
        temporary, self.root = workspace()
        self.addCleanup(temporary.cleanup)
        self.workspace = Workspace(self.root / "work")
        self.directory = self.root / "logs"
        self.workspace.private_paths += (self.directory,)
        self.path = self.workspace.primary / "notes"
        self.path.write_bytes(b"before")

    def repl(self, model):
        keyboard = self.enterContext(create_pipe_input())
        current = CurrentLog()
        registry, _ = builtin_registry(self.workspace, current)
        config = replace(settings(MockAnthropic(), self.root), new_session=lambda: model, current_log=current,
                         registry=registry, approve_all=lambda _: ToolApproval(True, "user"))
        repl = Repl(config, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(io.StringIO()))
        connect_checkpoints(repl, self.workspace)
        return repl

    def branch(self, repl, point, files=""):
        with patch("wippen.repl.checkpoint_commands.checkpoint_prompt", side_effect=(point, files)):
            repl.run_command("/branch")

    def write(self, text):
        return reply(calls=(ToolCall(text, "write_file", {"path": "notes", "text": text}),))

    def test_branch_copies_prefix_blobs_and_draft_and_keeps_files_by_default(self):
        repl = self.repl(MediaSession(self.write("first"), reply("First."), self.write("second"), reply("Second.")))
        repl._open_session()
        try:
            source = repl.log.path
            repl.stage_attachments((IMAGE,))
            repl.send("Original visible prefix")
            prefix = repl.conversation
            repl.log.mark_untrusted("fixture", "parent")
            repl.stage_attachments((IMAGE,))
            repl.send("  second @notes  ")
            repl._allowed.add(("write_file", "fixture"))
            self.branch(repl, "2")
            branch = repl.log.path
            self.assertNotEqual(branch, source)
            self.assertEqual(repl.conversation, prefix)
            self.assertEqual(repl._draft.text, "  second @notes  ")
            self.assertEqual(repl._draft.attachments, (IMAGE,))
            self.assertFalse(repl._allowed)
            self.assertTrue(repl.log.untrusted)
            self.assertEqual(self.path.read_bytes(), b"second")
            start = events_of(branch)[0]["data"]
            records = events_of(source)
            second = [row for row in records if row["event"] == "user.message"][1]
            self.assertEqual(start["forked_from_session_id"], source.stem)
            self.assertEqual(start["forked_from_sequence"], second["sequence"])
            copied = next(row["data"] for row in events_of(branch) if row["event"] == "file.before_write")
            self.assertEqual(FileCopyStore(branch).get(copied["sha256"], copied["size_bytes"]), b"before")
            durable = restore(branch, repl.settings.started)
            self.assertEqual(durable.conversation, prefix)
            self.assertEqual(durable.receipts.instructions.original, "Original visible prefix")
            self.assertEqual(durable.cost.record()["breakdown"], repl.log.cost.record()["breakdown"])
            self.assertEqual(dict(durable.cost.parts)["primary"].unpriced_calls,
                             sum(row["event"] == "model.finished" for row in events_of(branch)))
            self.assertEqual(durable.draft, repl._draft)
        finally:
            repl._close_session()
        summaries = {item.session_id: item for item in list_sessions(self.directory, repl.settings.started)}
        self.assertEqual(summaries[branch.stem].forked_from, source.stem)
        self.assertEqual(summaries[source.stem].inputs, 2)
        self.assertEqual(summaries[branch.stem].inputs, 1)
        # The list agrees with resume on the cost, and the source's open input
        # does not mark the closed branch as interrupted.
        self.assertEqual(summaries[branch.stem].cost, durable.cost)
        self.assertFalse(summaries[branch.stem].interrupted)
        lines = branch.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertIn('"session.finished"', lines[-1])
        for kept, interrupted in ((len(lines) - 1, True), (second["sequence"] - 1, False)):
            branch.write_text("".join(lines[:kept]), encoding="utf-8")
            row, = [item for item in list_sessions(self.directory, repl.settings.started) if item.path == branch]
            self.assertEqual(row.interrupted, interrupted)
        branch.write_text("".join(lines), encoding="utf-8")
        probe = EventLog(self.directory)
        with probe:
            probe.append("session.started", task="Look back", **repl.settings.started)
            hits = search_past(probe.path, "original visible prefix", lambda _: None)
        self.assertIn(branch.stem, hits)
        self.assertIn(source.stem, hits)

    def test_optional_file_restore_runs_in_the_branch_and_checks_source_history(self):
        repl = self.repl(Session(reply("First."), self.write("second"), reply("Second.")))
        repl._open_session()
        try:
            repl.send("First input")
            source = repl.log.path
            repl.send("Second input")
            repl.log.mark_untrusted("after-prefix", "parent")
            with patch.object(repl.display, "notice") as notice:
                self.branch(repl, "2", "yes")
            self.assertTrue(any("restore ·" in c.args[0] for c in notice.call_args_list))
            self.assertNotEqual(repl.log.path, source)
            self.assertEqual(self.path.read_bytes(), b"before")
            self.assertFalse(repl.log.untrusted)
            restore_record = next(row for row in events_of(repl.log.path) if row["event"] == "files.rewind_started")
            self.assertEqual(restore_record["data"]["source_session_id"], source.stem)
            self.assertFalse(any(row["event"] == "files.rewind_started" for row in events_of(source)))
        finally:
            repl._close_session()

    def test_branch_requires_fresh_reads_of_files_seen_after_the_cut(self):
        later = self.workspace.primary / "later"
        read = ToolCall("read", "read_file", {"path": "notes"})
        create = ToolCall("create", "write_file", {"path": "later", "text": "new"})
        repl = self.repl(Session(reply(calls=(read,)), reply("Read."), self.write("second"), reply("Second."),
                                 reply(calls=(create,)), reply("Third.")))
        repl._open_session()
        try:
            repl.send("Read the notes")
            repl.send("Change the notes")
            repl.send("Create another file")
            self.branch(repl, "2")
            versions = repl.log.file_versions
            self.assertEqual(versions[str(self.path)], hashlib.sha256(b"before").hexdigest())
            self.assertNotIn(versions[str(later)], {None, hashlib.sha256(b"new").hexdigest()})
            self.assertEqual(restore(repl.log.path, repl.settings.started).file_versions, versions)
            unread = versions[str(later)]
            self.branch(repl, "1")  # A branch of the branch keeps both files unread.
            self.assertEqual(repl.log.file_versions, {str(later): unread, str(self.path): unread})
            self.assertEqual(restore(repl.log.path, repl.settings.started).file_versions, repl.log.file_versions)
        finally:
            repl._close_session()

    def test_saved_tool_output_remains_available_in_the_branch(self):
        class ArchiveTool:
            definition = ToolDefinition("archive_fixture", "Archive fixture text.", {"type": "object"})
            parallel_safe = False

            def invoke(self, call, context):
                with context.output_store.capture() as capture:
                    capture.add(b"Complete archived output.")
                    context.report_output(capture.finish())
                return "Preview."

        tool = ToolCall("archive", "archive_fixture", {})
        repl = self.repl(Session(reply(calls=(tool,)), reply("First."), reply("Second.")))
        repl.settings = replace(repl.settings, registry=repl.settings.registry.with_tools((ArchiveTool(),)))
        repl._open_session()
        try:
            repl.send("Store output")
            repl.send("Select this input")
            self.branch(repl, "2")
            saved = next(row["data"]["saved_output"] for row in events_of(repl.log.path)
                         if row["event"] == "tool.finished" and row["data"]["call_id"] == tool.id)
            self.assertEqual(OutputStore(repl.log.path).read_output(SavedOutput.from_record(saved)),
                             b"Complete archived output.")
        finally:
            repl._close_session()

    def test_first_input_can_branch_to_an_empty_conversation_with_a_draft(self):
        repl = self.repl(Session(reply("Finished.")))
        log = EventLog(self.directory)
        with log:
            log.append("session.started", task="Expanded task", typed="Read @notes", **repl.settings.started)
            log.append("session.finished", answer="", stop_reason="error", tokens=0)
        repl._open_session(restore(log.path, repl.settings.started))
        try:
            self.branch(repl, "1")
            self.assertNotEqual(repl.log.path, log.path)
            self.assertIsNone(repl.conversation)
            self.assertEqual(repl._draft.text, "Read @notes")
            branch = repl.log.path
        finally:
            repl._close_session()
        reopened = restore(branch, repl.settings.started)
        self.assertIsNone(reopened.conversation)
        self.assertEqual(reopened.draft.text, "Read @notes")

    def test_copied_chat_rules_remain_active(self):
        repl = self.repl(Session(reply("Finished.")))
        rule = Item.parse({"id": "abcdef123456", "added_at": "2026-12-06T12:00:00+00:00",
                           "kind": "instruction", "text": "Use the short form."})
        repl._open_session()
        try:
            repl.log.append("rules.changed", rules={}, chat_rules=[rule.record], message="Use the short form.")
            repl.send("Question")
            self.branch(repl, "1")
            self.assertEqual(restore(repl.log.path, repl.settings.started).chat_rules, (rule,))
        finally:
            repl._close_session()
