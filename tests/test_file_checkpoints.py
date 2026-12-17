from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_subagents import Session, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.file_checkpoints import FILE_COPY_LIMIT, FileCopyStore, shell_change_candidates
from wippen.core.loop import run
from wippen.core.messages import Conversation, ToolCall
from wippen.core.rewind import RestorePoint
from wippen.core.tool_registry import ToolApproval
from wippen.tools.builtins import builtin_registry
from wippen.tools.rewind_files import restore_files
from wippen.tools.subagents import SubagentTool
from wippen.tools.workspace import Workspace


class CheckpointTests(unittest.TestCase):
    def capture(self, root, log_directory, original, *, archive=True):
        work = root / "project"
        work.mkdir()
        path = work / "notes"
        if original is not None:
            path.write_bytes(original)
        log = EventLog(log_directory)
        workspace = Workspace(work)
        if archive:
            workspace.private_paths += (log_directory,)
        registry, _ = builtin_registry(workspace, log)
        first = ToolCall("first", "write_file", {"path": str(path), "text": "written first"})
        second = ToolCall("second", "edit_file", {"path": str(path), "old_text": "first", "new_text": "again"})
        model = Session(reply(calls=(first, second)), reply("Done."))
        with log:
            log.append("session.started", task="Change the file.", workdir=str(work), model="fake", provider="fake")
            result = run(
                model, log, work, conversation=Conversation.start("Change the file."),
                input_sequence=1, context_limits=ContextLimits(100_000), max_turns=4, token_budget=None,
                on_text=lambda _: None, registry=registry, approve_tool=lambda _: ToolApproval(True, "user"),
            )
        self.assertEqual(result.answer, "Done.")
        self.assertEqual(path.read_bytes(), b"written again")
        records = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        return log, [r for r in records if r["event"] in {"file.before_write", "file.written"}]

    def test_first_copy_and_both_post_write_digests(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original = b"\xff\x00\r\n"
            log, (before, first, second) = self.capture(root, root / "logs", original)
            data = before["data"]
            self.assertEqual(data["state"], "copied")
            self.assertEqual(data["input_sequence"], 1)
            self.assertEqual(FileCopyStore(log.path).get(data["sha256"], data["size_bytes"]), original)
            for after, expected in ((first, b"written first"), (second, b"written again")):
                self.assertLess(before["sequence"], after["sequence"])
                self.assertEqual(after["data"]["before_sequence"], before["sequence"])
                self.assertEqual(after["data"]["sha256"], hashlib.sha256(expected).hexdigest())

    def test_absence_and_omitted_copy_reasons(self):
        cases = ((None, True, "absent", 1), (b"123", True, "session_limit", 1),
                 (bytes(FILE_COPY_LIMIT + 1), True, "too_large", 1),
                 (b"123", False, "archive_unavailable", 100))
        for original, archive, expected, cap in cases:
            with self.subTest(expected=expected), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                with patch("wippen.core.file_checkpoints.SESSION_COPY_LIMIT", cap):
                    log, (before, _, _) = self.capture(root, root / "logs", original, archive=archive)
                self.assertEqual(before["data"]["state"], expected)
                self.assertEqual(list(log.path.with_suffix(".file-copies").glob("sha256/*")), [])

    @unittest.skipIf(sys.platform == "win32" or os.geteuid() == 0, "needs POSIX permissions that deny reading")
    def test_write_only_file_is_replaced_and_recorded_as_unreadable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "project"
            work.mkdir()
            path = work / "notes"
            path.write_bytes(b"secret")
            path.chmod(0o200)
            log = EventLog(root / "logs")
            workspace = Workspace(work)
            workspace.private_paths += (log.path.parent,)
            registry, _ = builtin_registry(workspace, log)
            write = ToolCall("write", "write_file", {"path": "notes", "text": "replaced"})
            notices = []
            with log:
                log.append("session.started", task="Replace.", workdir=str(work), model="fake", provider="fake")
                run(
                    Session(reply(calls=(write,)), reply("Done.")), log, work,
                    conversation=Conversation.start("Replace."), input_sequence=1,
                    context_limits=ContextLimits(100_000), max_turns=4, token_budget=None,
                    on_text=lambda _: None, registry=registry, approve_tool=lambda _: ToolApproval(True, "user"),
                )
                restore_files(log, workspace, RestorePoint(1, "Replace."), archive_allowed=lambda: True,
                              approve=lambda _: True, confirm=self.fail, notice=notices.append)
            path.chmod(0o600)
            self.assertEqual(path.read_bytes(), b"replaced")
            records = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
            before = next(row for row in records if row["event"] == "file.before_write")
            written = next(row for row in records if row["event"] == "file.written")
            self.assertEqual(before["data"]["state"], "unreadable")
            self.assertEqual(written["data"]["before_sequence"], before["sequence"])
            self.assertIn(f"{str(path)!r} · skip · the previous file could not be read", notices)

    def test_writing_child_owns_its_copy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "project"
            work.mkdir()
            path = work / "notes"
            path.write_bytes(b"before")
            log = EventLog(root / "logs")
            workspace = Workspace(work)
            workspace.private_paths += (log.path.parent,)
            files, _ = builtin_registry(workspace, log)

            @contextmanager
            def child_model(_):
                write = ToolCall("write", "write_file", {"path": "notes", "text": "after"})
                yield Session(reply(calls=(write,)), reply("Child done."))

            child = SubagentTool(
                child_model, lambda: files, workdir=work, log_dir=log.path.parent,
                model="fixture", provider="fixture", system="Fixture", context_limits=ContextLimits(100_000),
                select_access=True, write_tools=lambda: files,
            )
            call = ToolCall("delegate", "run_subagent", {"access": "write", "task": "Update the notes."})
            with log:
                log.append("session.started", task="Delegate.", workdir=str(work), model="fake", provider="fake")
                run(
                    Session(reply(calls=(call,)), reply("Parent done.")), log, work,
                    conversation=Conversation.start("Delegate."), input_sequence=1,
                    context_limits=ContextLimits(100_000), max_turns=4, token_budget=None,
                    on_text=lambda _: None, registry=files.with_tools((child,)),
                    approve_tool=lambda _: ToolApproval(True, "user"),
                )
            self.assertEqual(path.read_bytes(), b"after")
            self.assertFalse(log.path.with_suffix(".file-copies").exists())
            parent = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
            child_id = next(row["data"]["child_session_id"] for row in parent if row["event"] == "subagent.linked")
            child_log = log.path.parent / f"{child_id}.jsonl"
            records = [json.loads(line) for line in child_log.read_text(encoding="utf-8").splitlines()]
            copy = next(row["data"] for row in records if row["event"] == "file.before_write")
            self.assertEqual(copy["input_sequence"], 1)
            self.assertEqual(FileCopyStore(child_log).get(copy["sha256"], copy["size_bytes"]), b"before")

    def test_shell_drift_counts_paths_once_per_input(self):
        events = [
            ("session.started", {"task": "check"}),
            ("tool.finished", {"call_id": "read", "file_version": {"path": "file", "sha256": "old"}}),
            ("tool.started", {"call_id": "shell", "name": "run_command"}),
            ("tool.finished", {"call_id": "shell", "status": "completed", "is_error": False}),
            ("tool.finished", {"call_id": "read-again", "file_version": {"path": "file", "sha256": "new"}}),
            ("tool.finished", {"call_id": "read-third", "file_version": {"path": "file", "sha256": "other"}}),
            ("user.message", {"text": "next"}),
            ("tool.finished", {"call_id": "read-next", "file_version": {"path": "file", "sha256": "later"}}),
        ]
        records = ({"sequence": i, "event": event, "data": data} for i, (event, data) in enumerate(events, 1))
        self.assertEqual(shell_change_candidates(records), {1: {"file"}})
