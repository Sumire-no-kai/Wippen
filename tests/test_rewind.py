import io
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from test_repl import MockAnthropic, events_of, settings, workspace
from test_subagents import Session, reply
from wippen.core.compaction_user_context import recorded_user_inputs
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.file_checkpoints import FileCheckpoints, FileCopyStore
from wippen.core.messages import Conversation, NativeContent, ToolCall, UserMessage, message_record
from wippen.core.rewind import RestorePoint, file_restore_plan, restore_points
from wippen.core.session_open import CurrentLog
from wippen.core.sessions import ResumeError, restore
from wippen.core.tool_registry import ToolApproval
from wippen.repl.checkpoint_commands import connect_checkpoints
from wippen.repl.session import Repl
from wippen.tools.builtins import builtin_registry
from wippen.tools.subagents import SubagentTool
from wippen.tools.workspace import Workspace


class Writer:
    """One session of a family, writing through the real checkpoints of its own journal."""

    def __init__(self, test, log):
        self.test, self.log, self.checkpoints = test, log, None

    def begin(self, sequence):
        self.checkpoints = FileCheckpoints(self.log, sequence, lambda: True)

    def save(self, data, path=None):
        path = path or self.test.path
        self.checkpoints.capture(str(path), path.stat().st_size, path.read_bytes)
        path.write_bytes(data)
        self.checkpoints.written(str(path), sha256(data).hexdigest())

    def send(self, number):
        self.log.append("user.message", turn=number, text=f"Input {number}")
        self.begin(self.log.sequence)

    def finish(self):
        self.log.append("reply.finished", answer="ok", tokens=1, stop_reason="end_turn")

    def plan(self, number):
        point = [item for item in restore_points(self.log.path) if item.preview == f"Input {number}"][0]
        return file_restore_plan(self.log.path, point)


class RewindTests(unittest.TestCase):
    def setUp(self):
        temporary, self.root = workspace()
        self.addCleanup(temporary.cleanup)
        self.workspace = Workspace(self.root / "work")
        self.path = self.workspace.primary / "notes"
        self.log_directory = self.root / "logs"
        self.workspace.private_paths += (self.log_directory,)
        self.current_log = CurrentLog()
        self.registry, _ = builtin_registry(self.workspace, self.current_log)

    @contextmanager
    def family(self, path=None):
        """A root session, or the same one opened again by a new process."""
        started = {"workdir": str(self.workspace.primary), "provider": "fixture", "model": "fixture", "system": "Fixture"}
        saved = restore(path, started) if path is not None else None
        with (EventLog(self.log_directory) if saved is None else
              EventLog.reopen(path, saved.session_id, saved.sequence, saved.read_size, version=saved.version)) as log:
            if saved is None:
                log.append("session.started", task=None, interactive=True, **started)
            else:
                log.inbox.receipts = saved.receipts
                log.append("session.resumed", after_sequence=saved.sequence)
            yield Writer(self, log)

    @contextmanager
    def child(self, root, call_id, background=True, linked=True, again=None):
        """A child, linked by its parent only after it ended, or not at all if a crash came first.

        `again` continues an earlier child.
        """
        run = {"call_id": call_id, "turn": 1} | ({"background_run_id": uuid4().hex} if background else {})
        root.log.append("tool.started", call_id=call_id, turn=1, name="run_subagent",
                        arguments={"background": background} | ({"session_id": again.log.session_id} if again else {}))
        with (EventLog.reopen(again.log.path, again.log.session_id, again.log.sequence, again.log.path.stat().st_size,
                              version=again.log.version) if again else EventLog(self.log_directory)) as log:
            log.append("session.resumed" if again else "session.started", task="Edit",
                       parent_session_id=root.log.session_id, parent_call_id=call_id, parent_turn=1)
            if again:
                log.append("user.message", turn=2, text="Go on")
            if background:
                root.log.append("subagent.background_started", child_session_id=log.session_id, revision=0, **run)
            with root.log.agents.child(log.agents):
                writer = Writer(self, log)
                writer.begin(log.sequence)
                yield writer
        if linked:
            root.log.append("subagent.linked", child_session_id=log.session_id, tokens=1, status="completed", notice="Done",
                            untrusted=False, **run)

    def forget_positions(self):
        """Turn the children's closed journals into those of a version that recorded no write positions."""
        for log in self.log_directory.glob("*.jsonl"):
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            if not any("root_sequence" in row["data"] for row in rows):
                continue  # The root's journal has none, and it is still open for writing.
            for row in rows:
                for key in ("root_sequence", "write_order"):
                    row["data"].pop(key, None)
            log.write_bytes("".join(json.dumps(row) + "\n" for row in rows).encode())

    def copy(self, item):
        """The bytes that a restore would put back."""
        before = item.first_write.before
        return FileCopyStore(item.first_write.log_path).get(before["sha256"], before["size_bytes"])

    def repl(self, model):
        keyboard = self.enterContext(create_pipe_input())
        config = replace(settings(MockAnthropic(), self.root), new_session=lambda: model,
                         registry=self.registry, approve_all=lambda _: ToolApproval(True, "user"))
        result = Repl(config, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(io.StringIO()))
        connect_checkpoints(result, self.workspace)
        return result

    def write(self, name="notes", text="agent"):
        return reply(calls=(ToolCall("write", "write_file", {"path": name, "text": text}),))

    def command(self, repl, *choices):
        with patch("wippen.repl.checkpoint_commands.checkpoint_prompt", side_effect=choices):
            repl.run_command("/rewind")

    def test_preview_cancel_and_recheck_before_applying(self):
        self.path.write_bytes(b"before")
        repl = self.repl(Session(self.write(), reply("Done.")))
        repl._open_session()
        try:
            repl.send("Replace notes")
            conversation = repl.conversation
            before = repl.log.path.read_bytes()
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "1", "1", "")
            shown = "\n".join(call.args[0] for call in notice.call_args_list)
            self.assertIn("Conversation", shown)
            self.assertIn("Replace notes", shown)
            self.assertIn("shell", shown)
            self.assertIn(f"'{self.path}' · restore ·", shown)
            self.assertEqual(repl.log.path.read_bytes(), before)
            self.assertEqual(repl.conversation, conversation)
            self.assertEqual(self.path.read_bytes(), b"agent")

            def answer(_session, question):
                if "Input number" in question:
                    return "1"
                if "Files and conversation" in question:
                    return "3"
                if "Overwrite" in question:
                    return "no"
                self.path.write_bytes(b"concurrent change")
                return "yes"

            with patch("wippen.repl.checkpoint_commands.checkpoint_prompt", side_effect=answer):
                repl.run_command("/rewind")
            self.assertEqual(self.path.read_bytes(), b"concurrent change")
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "1", "3", "")
            self.assertTrue(any("conflict ·" in c.args[0] for c in notice.call_args_list))
            self.path.write_bytes(b"before")
            # Nothing is left to apply, so only the conversation still needs an answer.
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "1", "3")
            self.assertTrue(any("skip ·" in c.args[0] for c in notice.call_args_list))
            self.command(repl, "1", "1", "")
            self.assertEqual(repl.conversation, conversation)
        finally:
            repl._close_session()

    def test_all_modes_and_live_resume_agree(self):
        for mode in ("1", "2", "3"):
            with self.subTest(mode=mode):
                model = Session(reply("First."), self.write(), reply("Second."))
                repl = self.repl(model)
                self.path.write_bytes(b"\xffbefore")
                repl._open_session()
                try:
                    repl.send("First question")
                    prefix = repl.conversation
                    repl.send("  Second question  ")
                    tail = repl.conversation
                    repl.log.mark_untrusted("fixture", "parent")
                    self.command(repl, "2", mode, "yes")
                    restored = restore(repl.log.path, repl.settings.started)
                    expected = "First question" if mode in {"1", "2"} else "  Second question  "
                    self.assertEqual(repl.log.inbox.receipts.instructions.original, expected)
                    self.assertEqual(restored.receipts.instructions.original, expected)
                    target = prefix if mode in {"1", "2"} else tail
                    self.assertEqual(repl.conversation, target)
                    self.assertEqual(restored.conversation, target)
                    self.assertEqual(restored.draft.text if restored.draft else None,
                                     "  Second question  " if mode in {"1", "2"} else None)
                    self.assertEqual(self.path.read_bytes(), b"\xffbefore" if mode in {"1", "3"} else b"agent")
                    self.assertTrue(repl.log.untrusted)
                    self.assertTrue(restored.untrusted)
                    self.assertEqual(restored.tokens, repl.tokens)
                    self.assertEqual(restored.last_turn, repl.turn)
                    self.assertEqual(restored.file_versions, repl.log.file_versions)
                    expected = ("First question",) if mode in {"1", "2"} else ("First question", "  Second question  ")
                    self.assertEqual(recorded_user_inputs(repl.log.path), expected)
                finally:
                    repl._close_session()

    def test_combined_rewind_does_neither_when_the_file_restore_cannot_run(self):
        failures = {
            "archive": lambda repl: patch.object(repl, "private_archive_allowed", return_value=False),
            "plan": lambda _: patch("wippen.tools.rewind_files.file_restore_plan",
                                    side_effect=ResumeError("A file write does not match its pre-write record.")),
        }
        for cause, failure in failures.items():
            with self.subTest(cause=cause):
                self.path.write_bytes(b"before")
                repl = self.repl(Session(reply("First."), self.write(), reply("Second.")))
                repl._open_session()
                try:
                    repl.send("First question")
                    repl.send("Second question")
                    conversation = repl.conversation
                    with failure(repl), patch.object(repl.display, "error") as error:
                        self.command(repl, "2", "1")
                    self.assertEqual(repl.conversation, conversation)
                    self.assertIsNone(repl._draft)
                    self.assertEqual(self.path.read_bytes(), b"agent")
                    events = [row["event"] for row in events_of(repl.log.path)]
                    self.assertNotIn("conversation.rewound", events)
                    self.assertNotIn("files.rewind_started", events)
                    self.assertIn("Choose 2 to rewind only the conversation.", error.call_args.args[0])
                finally:
                    repl._close_session()

    def test_combined_rewind_never_claims_untouched_files_after_the_restore_started(self):
        self.path.write_bytes(b"before")
        repl = self.repl(Session(reply("First."), self.write(), reply("Second.")))
        repl._open_session()
        try:
            repl.send("First question")
            repl.send("Second question")
            conversation = repl.conversation

            def started_then_failed(*_args, **_kwargs):
                # A log that stops accepting writes partway through a restore.
                repl.log.append("files.rewind_started", input_sequence=1)
                raise OSError("The session log could not be written.")

            with patch("wippen.repl.checkpoint_commands.restore_files", side_effect=started_then_failed), \
                    patch.object(repl.display, "error") as error:
                self.command(repl, "2", "1")
            self.assertEqual(repl.conversation, conversation)
            self.assertEqual(error.call_args.args[0], "The session log could not be written.")
            self.assertNotIn("conversation.rewound", [row["event"] for row in events_of(repl.log.path)])
        finally:
            repl._close_session()

    def test_combined_rewind_keeps_the_conversation_part_when_a_file_is_declined(self):
        self.path.write_bytes(b"before")
        repl = self.repl(Session(reply("First."), self.write(), reply("Second.")))
        repl._open_session()
        try:
            repl.send("First question")
            prefix = repl.conversation
            repl.send("Second question")
            self.path.write_bytes(b"human change")
            self.command(repl, "2", "1", "yes", "no")
            self.assertEqual(self.path.read_bytes(), b"human change")
            self.assertEqual(repl.conversation, prefix)
            self.assertEqual(repl._draft.text, "Second question")
        finally:
            repl._close_session()

    def test_conversation_rewind_requires_fresh_reads_of_later_files(self):
        self.path.write_bytes(b"base")
        later = self.workspace.primary / "later"
        read = ToolCall("read", "read_file", {"path": "notes"})
        writes = (ToolCall("w1", "write_file", {"path": "notes", "text": "agent"}),
                  ToolCall("w2", "write_file", {"path": "later", "text": "new"}))
        retry = (ToolCall("r1", "write_file", {"path": "notes", "text": "again"}),
                 ToolCall("r2", "edit_file", {"path": "later", "old_text": "new", "new_text": "again"}))
        repl = self.repl(Session(reply(calls=(read,)), reply("Read."), reply(calls=writes), reply("Wrote."),
                                 reply(calls=retry), reply("Refused.")))
        repl._open_session()
        try:
            repl.send("Read the notes")
            repl.send("Change both files")
            self.command(repl, "2", "2", "yes")
            reopened = restore(repl.log.path, repl.settings.started)
            self.assertEqual(reopened.file_versions, repl.log.file_versions)
            self.assertEqual(repl.log.file_versions[str(self.path)], sha256(b"base").hexdigest())
            repl.send(repl._draft.text)
            results = {row["data"]["call_id"]: row["data"] for row in events_of(repl.log.path)
                       if row["event"] == "tool.finished"}
            for call_id in ("r1", "r2"):
                self.assertTrue(results[call_id]["is_error"])
                self.assertIn("Read it again", results[call_id]["text"])
            self.assertEqual((self.path.read_bytes(), later.read_bytes()), (b"agent", b"new"))
        finally:
            repl._close_session()

    def test_inputs_left_by_a_rewind_stay_listed_as_abandoned(self):
        repl = self.repl(Session(reply("A."), reply("B."), reply("C."), reply("D.")))
        repl._open_session()
        try:
            for text in ("First", "Second", "Third"):
                repl.send(text)
            before_third = restore(repl.log.path, repl.settings.started,
                                   through_sequence=restore_points(repl.log.path)[2].sequence - 1).conversation
            self.command(repl, "2", "2", "yes")
            repl.send("Fourth")
            points = restore_points(repl.log.path)
            self.assertEqual([(point.preview, point.abandoned) for point in points],
                             [("First", False), ("Second", True), ("Third", True), ("Fourth", False)])
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "3", "2", "yes")
            shown = [call.args[0] for call in notice.call_args_list]
            self.assertIn("  3  Third (abandoned)", shown)
            self.assertIn("  4  Fourth", shown)
            # Choosing an abandoned input still returns to the history it was sent on.
            self.assertEqual(repl.conversation, before_third)
            self.assertEqual([point.abandoned for point in restore_points(repl.log.path)], [False, False, True, True])
        finally:
            repl._close_session()

    def test_undo_restores_bytes_of_created_file(self):
        repl = self.repl(Session(self.write(), reply("Done.")))
        repl._open_session()
        try:
            repl.send("Create the file")
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "1", "3", "yes")
            self.assertTrue(any("remove ·" in c.args[0] for c in notice.call_args_list))
            self.assertFalse(self.path.exists())
            points = restore_points(repl.log.path)
            self.assertTrue(points[1].undo)
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "2", "yes")
            self.assertTrue(any("create ·" in c.args[0] for c in notice.call_args_list))
            self.assertEqual(self.path.read_bytes(), b"agent")
            self.assertEqual(repl.log.file_versions[str(self.path)], restore(repl.log.path, repl.settings.started).file_versions[str(self.path)])
        finally:
            repl._close_session()

    def test_restore_follows_log_order_when_the_clock_steps_back(self):
        log = EventLog(self.log_directory)
        path = str(self.path)
        versions = (b"original", b"first", b"second", b"third")
        with log:
            log.append("session.started", task=None, interactive=True)
            for text, before, after in zip(("one", "two", "three"), versions, versions[1:]):
                log.append("user.message", text=text, typed=text)
                log.append("file.before_write", input_sequence=log.sequence, path=path, state="copied",
                           sha256=sha256(before).hexdigest(), size_bytes=len(before))
                log.append("file.written", input_sequence=log.sequence - 1, path=path,
                           sha256=sha256(after).hexdigest(), before_sequence=log.sequence)
        rows = events_of(log.path)
        second_input = rows[4]["sequence"]
        for row in rows[4:7]:
            # A wall-clock correction between two inputs must not reorder the journal.
            row["time"] = (datetime.fromisoformat(row["time"]) - timedelta(hours=1)).isoformat()
        log.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        (restore,) = file_restore_plan(log.path, RestorePoint(2, "one")).files
        self.assertEqual(restore.first_write.before["sha256"], sha256(b"original").hexdigest())
        self.assertEqual(restore.last_write.sha256, sha256(b"third").hexdigest())
        (later,) = file_restore_plan(log.path, RestorePoint(second_input, "two")).files
        self.assertEqual(later.first_write.before["sha256"], sha256(b"first").hexdigest())

    def test_external_edit_requires_confirmation_after_showing_diff(self):
        self.path.write_bytes(b"original\n")
        repl = self.repl(Session(self.write(), reply("Done.")))
        repl._open_session()
        try:
            repl.send("Write over the original")
            self.path.write_bytes(b"human change\n")
            with patch.object(repl.display, "notice") as notice:
                self.command(repl, "1", "3", "yes", "no")
                self.assertTrue(any("-human change" in call.args[0] and "+original" in call.args[0]
                                    for call in notice.call_args_list))
            self.assertEqual(self.path.read_bytes(), b"human change\n")
            self.command(repl, "1", "3", "yes", "yes")
            self.assertEqual(self.path.read_bytes(), b"original\n")
        finally:
            repl._close_session()

    def test_restore_reads_each_invocation_of_a_linked_writing_child(self):
        self.path.write_bytes(b"original")
        second_path = self.workspace.primary / "second"
        child_steps = iter((self.write(), self.write("second")))

        @contextmanager
        def child_model(_):
            yield Session(next(child_steps), reply("Child done."))

        child = SubagentTool(
            child_model, lambda: self.registry, workdir=self.workspace.primary, log_dir=self.log_directory,
            model="fixture", provider="fixture", system="Fixture", context_limits=ContextLimits(100_000),
            select_access=True, write_tools=lambda: self.registry,
        )
        self.registry = self.registry.with_tools((child,))
        delegate = ToolCall("delegate", "run_subagent", {"access": "write", "task": "Update the file."})

        def follow_up(*_callbacks):
            link = next(row["data"] for row in events_of(repl.log.path) if row["event"] == "subagent.linked")
            call = ToolCall("follow", "run_subagent", {
                "access": "write", "task": "Update the other file.", "session_id": link["child_session_id"],
            })
            return reply(calls=(call,))

        repl = self.repl(Session(reply(calls=(delegate,)), reply("Done."), follow_up, reply("Done again.")))
        repl._open_session()
        try:
            repl.send("Delegate the edit")
            self.assertEqual(self.path.read_bytes(), b"agent")
            repl.send("Use the same child for another edit")
            self.assertEqual(second_path.read_bytes(), b"agent")

            rows = events_of(repl.log.path)
            links = [row for row in rows if row["event"] == "subagent.linked"]
            first, second = [row["sequence"] for row in rows if row["event"] == "user.message"]
            child_name = links[0]["data"]["child_session_id"] + ".jsonl"
            child_rows = events_of(self.log_directory / child_name)
            fixture = self.root / "interrupted"
            fixture.mkdir()
            parent_copy = fixture / repl.log.path.name
            child_copy = fixture / child_name

            def prefix(path, records, *, torn=False):
                text = "".join(json.dumps(row) + "\n" for row in records)
                path.write_text(text + ('{"unfinished":' if torn else ""), encoding="utf-8", newline="\n")

            prefix(parent_copy, rows[:links[1]["sequence"] - 1], torn=True)
            prefix(child_copy, child_rows, torn=True)
            plan = file_restore_plan(parent_copy, RestorePoint(second, "Second input"))
            self.assertEqual([entry.first_write.version.path for entry in plan.files], [str(second_path)])
            self.assertEqual(plan.notices, ())
            all_writes = file_restore_plan(parent_copy, RestorePoint(first, "First input"))
            self.assertEqual({entry.first_write.version.path for entry in all_writes.files},
                             {str(self.path), str(second_path)})

            resume = next(row["sequence"] for row in child_rows if row["event"] == "session.resumed")
            prefix(child_copy, child_rows[:resume - 1])
            not_started = file_restore_plan(parent_copy, RestorePoint(second, "Second input"))
            self.assertEqual((not_started.files, not_started.notices), ((), ()))

            # A crash before the first link leaves the new child's writes unreachable. Say so.
            delegated = next(row["sequence"] for row in rows
                             if row["event"] == "tool.started" and row["data"]["call_id"] == "delegate")
            prefix(parent_copy, rows[:links[0]["sequence"] - 1])
            unlinked = file_restore_plan(parent_copy, RestorePoint(first, "First input"))
            self.assertEqual(unlinked.files, ())
            self.assertEqual(unlinked.notices, (
                f"A child started at record {delegated} in {parent_copy.stem[:8]} has no recorded link. "
                "Its file changes cannot be checked.",
            ))

            self.command(repl, "2", "3", "yes")
            self.assertFalse(second_path.exists())
            self.assertEqual(self.path.read_bytes(), b"agent")
            self.command(repl, "1", "3", "yes")
            self.assertEqual(self.path.read_bytes(), b"original")
        finally:
            repl._close_session()

    def test_restore_ignores_when_a_background_child_settled(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child") as child:
                child.save(b"child")
                root.save(b"parent")
                child.save(b"child again")
                root.save(b"parent again")
            root.finish()
            root.send(2)
            root.save(b"later")
            root.finish()
            for target, expected in ((2, b"parent again"), (1, b"original")):
                item, = root.plan(target).files
                self.assertEqual(self.copy(item), expected)
                # The last write is the root's, so nothing looks changed from outside.
                self.assertEqual(item.last_write.sha256, sha256(b"later").hexdigest())

    def test_restore_orders_siblings_and_survives_a_restart(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "first") as first, self.child(root, "second") as second:
                second.save(b"one")
                first.save(b"two")
                second.save(b"three")
            root.finish()
            item, = root.plan(1).files
            self.assertEqual(item.last_write.sha256, sha256(b"three").hexdigest())
        with self.family(root.log.path) as again:
            again.send(2)
            with self.child(again, "third") as third:
                third.save(b"four")
            again.finish()
            item, = again.plan(1).files
            self.assertEqual((self.copy(item), item.last_write.sha256), (b"original", sha256(b"four").hexdigest()))
            item, = again.plan(2).files
            self.assertEqual(self.copy(item), b"three")

    def test_older_overlapping_journals_are_not_guessed(self):
        other = self.workspace.primary / "alone"
        other.write_bytes(b"alone")
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child") as child:
                child.save(b"child")
                child.save(b"changed", other)
                root.save(b"parent")
            root.finish()
            self.forget_positions()
            plan = root.plan(1)
            item, = plan.files
            self.assertEqual((item.first_write.version.path, self.copy(item)), (str(other), b"alone"))
            self.assertTrue(any("does not say in which order" in notice for notice in plan.notices), plan.notices)
            # Neither a later input nor an undo depends on that order.
            root.send(2)
            root.save(b"later")
            item, = root.plan(2).files
            self.assertEqual(self.copy(item), b"parent")
            root.log.append("files.rewind_started", input_sequence=root.log.sequence)
            root.begin(root.log.sequence)
            root.save(b"restored")
            undo = [point for point in restore_points(root.log.path) if point.undo][0]
            item, = file_restore_plan(root.log.path, undo).files
            self.assertEqual(self.copy(item), b"later")

    def test_older_nested_journals_are_not_guessed(self):
        # The root's own writes (r) can settle the first change, the last one or both.
        for order, known in (("gcg", False), ("cg", False), ("gc", False), ("rgc", False), ("gcr", False),
                             ("rgcr", True), ("cc", True)):
            with self.subTest(order), self.family() as root:
                self.path.write_bytes(b"original")
                root.send(1)
                if order[0] == "r":
                    root.save(b"first")
                with self.child(root, "child", background=False) as child, self.child(child, "grandchild") as grandchild:
                    for index, writer in enumerate(order.strip("r")):
                        (child if writer == "c" else grandchild).save(f"{writer}{index}".encode())
                if order[-1] == "r":
                    root.save(b"last")
                root.finish()
                item, = root.plan(1).files
                self.assertEqual(self.copy(item), b"original")
                self.forget_positions()
                plan = root.plan(1)
                self.assertEqual([self.copy(item) for item in plan.files], [b"original"] if known else [])
                self.assertEqual(len(plan.notices), 0 if known else 1, plan.notices)

    def test_a_nested_run_that_a_crash_left_without_a_link_still_counts(self):
        for background in (False, True):
            with self.subTest(background=background), self.family() as root:
                self.path.write_bytes(b"original")
                root.send(1)
                with (self.child(root, "child", background=background) as child,
                      self.child(child, "grandchild", linked=False) as grandchild):
                    grandchild.save(b"grandchild")
                    child.save(b"child")
                    # While it runs, its journal can still grow.
                    self.assertTrue(root.plan(1).notices)
                root.finish()
                plan = root.plan(1)
                self.assertEqual(plan.notices, ())
                item, = plan.files
                self.assertEqual(self.copy(item), b"original")
                self.assertEqual(item.last_write.sha256, sha256(b"child").hexdigest())
                self.forget_positions()
                plan = root.plan(1)
                self.assertEqual(plan.files, ())
                self.assertRegex(" ".join(plan.notices), "does not say in which order")

    def test_a_continued_nested_run_without_a_link_is_not_guessed_in_an_older_log(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child", background=False) as child:
                with self.child(child, "grandchild") as grandchild:
                    pass
                with self.child(child, "again", linked=False, again=grandchild) as grandchild:
                    child.save(b"child")
                    grandchild.save(b"grandchild")
                    child.save(b"after")
            root.finish()
            plan = root.plan(1)
            self.assertEqual(plan.notices, ())
            self.assertEqual([self.copy(item) for item in plan.files], [b"original"])
            self.forget_positions()
            self.assertEqual(root.plan(1).files, ())

    def test_an_unreadable_child_is_reported_once(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child") as child:
                child.save(b"child")
            root.finish()
            child.log.path.unlink()
            self.assertEqual(len(root.plan(1).notices), 1)

    def test_older_sessions_that_waited_for_each_other_keep_the_order_of_the_journals(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child", background=False) as child:
                child.save(b"child")
                with self.child(child, "grandchild", background=False) as grandchild:
                    grandchild.save(b"grandchild")
                child.save(b"after")
            root.finish()
            self.forget_positions()
            plan = root.plan(1)
            self.assertEqual(plan.notices, ())
            item, = plan.files
            self.assertEqual(self.copy(item), b"original")
            self.assertEqual(item.last_write.sha256, sha256(b"after").hexdigest())

    def test_an_older_run_across_the_restore_point_is_not_guessed(self):
        for restored in (False, True):
            with self.subTest(restored=restored), self.family() as root:
                self.path.write_bytes(b"original")
                root.send(1)
                with self.child(root, "child") as child:
                    child.save(b"child")
                    root.finish()
                    root.send(2)
                    if restored:
                        root.log.append("files.rewind_started", input_sequence=root.log.sequence)
                        root.begin(root.log.sequence)
                        root.save(b"restored")
                root.finish()
                self.forget_positions()
                # The child wrote before input 2 but was linked after it.
                plan = root.plan(2)
                self.assertEqual(plan.files, ())
                self.assertTrue(any("does not say in which order" in notice for notice in plan.notices), plan.notices)
                if restored:
                    # An undo only needs the copy that its own restore made.
                    undo, = [point for point in restore_points(root.log.path) if point.undo]
                    item, = file_restore_plan(root.log.path, undo).files
                    self.assertEqual(self.copy(item), b"child")

    def test_a_copy_from_an_earlier_input_is_not_used_for_a_later_one(self):
        self.path.write_bytes(b"original")
        with self.family() as root:
            root.send(1)
            with self.child(root, "child") as child:
                child.save(b"first input")
                root.finish()
                root.send(2)
                child.save(b"second input")
            root.finish()
            item, = root.plan(1).files
            self.assertEqual(self.copy(item), b"original")
            item, = root.plan(2).files
            self.assertIsNone(item.first_write.before)

    def test_rewind_crosses_compaction_and_preserves_next_request_on_resume(self):
        model = Session(reply("Before."), reply("Second."), reply("Third."))
        repl = self.repl(model)
        repl._open_session()
        try:
            repl.send("Before the compacted window")
            compacted = Conversation(repl.conversation.task, (UserMessage("summary window"),), NativeContent("anthropic", ()))
            repl.log.append("context.compacted", turn=1, trigger="user", status="ok", tokens=0, input_tokens_after=33, window={
                "checkpoint": {"protocol": "anthropic", "items": []},
                "messages": [message_record(item) for item in compacted.messages],
            })
            repl.conversation = compacted
            repl.send("Second question")
            repl.log.append("context.compacted", turn=2, trigger="user", status="ok", tokens=0, input_tokens_after=40, window={
                "checkpoint": None, "messages": [message_record(UserMessage("later compacted window"))],
            })
            repl.conversation = Conversation(compacted.task, (UserMessage("later compacted window"),))
            repl.send("Third question")
            self.command(repl, "2", "2", "yes")
            self.assertEqual(repl.conversation, compacted)
            path = repl.log.path
            reopened = restore(path, repl.settings.started)
            self.assertEqual(reopened.conversation, compacted)
            self.assertEqual(reopened.context_meter.last_compaction_tokens, 33)
            self.assertEqual(reopened.draft.text, "Second question")
            expected_request = repl.conversation.append(UserMessage(repl._draft.text))
        finally:
            repl._close_session()
        resumed_model = Session(reply("Resumed."))
        resumed = self.repl(resumed_model)
        reopened = restore(path, resumed.settings.started)
        resumed._open_session(reopened)
        try:
            resumed.send(resumed._draft.text)
            self.assertEqual(resumed_model.conversations[-1], expected_request)
        finally:
            resumed._close_session()
