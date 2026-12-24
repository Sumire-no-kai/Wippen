"""Ensure session file observations protect writes and survive replay."""

from contextlib import nullcontext
from hashlib import sha256
import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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
from wippen.tools.file_observations import observation_path
from wippen.tools.workspace import Workspace


def execute(registry, log, call, turn=1):
    return execute_tool_batch(
        (call,), registry, log, turn, approve=lambda _: ToolApproval(True, "user"),
    ).results[0]


class StaleWriteTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_new_file_takes_the_process_umask(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            previous = os.umask(0o022)
            try:
                with EventLog(root / "logs") as log:
                    registry, _ = builtin_registry(Workspace(root), log)
                    call = ToolCall("write", "write_file", {"path": "page.html", "text": "<p>hello</p>"})
                    result = execute(registry, log, call)
            finally:
                os.umask(previous)
            self.assertFalse(result.is_error, result.text)
            self.assertEqual(stat.S_IMODE((root / "page.html").stat().st_mode), 0o644)

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended attributes")
    def test_atomic_write_reports_metadata_it_cannot_read_on_a_write_only_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "fixture.txt"
            target.write_text("old contents", encoding="utf-8")
            subprocess.run(["/usr/bin/xattr", "-w", "org.wippen.fixture", "metadata", str(target)], check=True)
            target.chmod(0o200)
            try:
                with self.assertRaises(PermissionError):
                    target.read_bytes()
                with EventLog(root / "logs") as log:
                    registry, _ = builtin_registry(Workspace(root), log)
                    call = ToolCall("write", "write_file", {"path": target.name, "text": "new contents"})
                    result = execute(registry, log, call)
                self.assertFalse(result.is_error, result.text)
                self.assertIn("extended attributes could not be read", result.text)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o200)
            finally:
                target.chmod(0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), "new contents")

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended attributes")
    def test_atomic_edit_preserves_extended_attributes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "fixture.txt"
            target.write_text("old contents", encoding="utf-8")
            attribute = "org.wippen.fixture"
            subprocess.run(["/usr/bin/xattr", "-w", attribute, "metadata", str(target)], check=True)
            with EventLog(root / "logs") as log:
                registry, _ = builtin_registry(Workspace(root), log)
                call = ToolCall("edit", "edit_file", {"path": target.name, "old_text": "old", "new_text": "new"})
                result = execute(registry, log, call)
            self.assertFalse(result.is_error, result.text)
            self.assertEqual(target.read_text(encoding="utf-8"), "new contents")
            metadata = subprocess.check_output(["/usr/bin/xattr", "-p", attribute, str(target)], text=True)
            self.assertEqual(metadata.strip(), "metadata")

    def test_case_alias_protects_the_same_file_before_and_after_resume(self):
        for resume, legacy in ((False, False), (True, False), (True, True)):
            with self.subTest(resume=resume, legacy=legacy), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                folder = root / "Reports"
                folder.mkdir()
                target = folder / "Notes.txt"
                target.write_text("original", encoding="utf-8")
                alias = root / "REPORTS" / "NOTES.TXT"
                if not alias.exists():
                    self.skipTest("requires a case-insensitive filesystem")
                log = EventLog(root / "logs")
                registry, _ = builtin_registry(Workspace(root), log)
                fields = {"workdir": str(root), "provider": "fixture", "model": "fixture"}
                read = ToolCall("read", "read_file", {"path": str(target)})
                write = ToolCall("write", "write_file", {"path": str(alias), "text": "replacement"})
                with log:
                    log.append("session.started", task="Read the notes.", **fields)
                    # A pre-fix log stored the requested absolute spelling.
                    reader = patch("wippen.tools.file_tools.observation_path", side_effect=lambda path: path)
                    with reader if legacy else nullcontext():
                        result = run(Session(reply(calls=(read,)), reply("Read.")), log, root,
                                     conversation=Conversation.start("Read the notes."), first_turn=1,
                                     context_limits=ContextLimits(100), max_turns=None, token_budget=None,
                                     on_text=lambda _: None, registry=registry)
                    target.write_text("outside change", encoding="utf-8")
                    if not resume:
                        self.assertIn("Read it again", execute(registry, log, write, 3).text)
                    log.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)

                if resume:
                    restored = restore(log.path, fields)
                    with open_session(root / "logs", registry, lambda _: nullcontext(Session()), restored=restored) as opened:
                        opened.start(fields)
                        self.assertIn("Read it again", execute(opened.registry, opened.log, write, restored.last_turn + 1).text)
                self.assertEqual(target.read_text(encoding="utf-8"), "outside change")
                self.assertEqual(len(log.file_versions), 1)

    def test_missing_case_aliases_share_an_observation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            evidence = root / "CaseCheck"
            evidence.touch()
            if not (root / "CASECHECK").exists():
                self.skipTest("requires a case-insensitive filesystem")
            root = root / "empty"
            root.mkdir()
            target = root / "Notes.txt"
            alias = root / "NOTES.TXT"
            log = EventLog(root.parent / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            read = ToolCall("read", "read_file", {"path": str(target)})
            read_alias = ToolCall("read-alias", "read_file", {"path": str(alias)})
            write = ToolCall("write", "write_file", {"path": str(alias), "text": "replacement"})
            with log:
                self.assertTrue(execute(registry, log, read).is_error)
                self.assertTrue(execute(registry, log, read_alias).is_error)
                self.assertEqual(list(log.file_versions.values()), [None])
                target.write_text("outside creation", encoding="utf-8")
                self.assertIn("Read it again", execute(registry, log, write).text)
                self.assertEqual(target.read_text(encoding="utf-8"), "outside creation")

    @unittest.skipIf(os.name == "nt", "Windows resolves names with a filesystem handle")
    def test_portable_lookup_uses_directory_entries_for_case_and_other_aliases(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            directory = root / "Reports"
            directory.mkdir()
            target = directory / "Quarterly.txt"
            target.touch()

            original_lstat = Path.lstat

            def lstat(path):
                # Simulate a case-insensitive directory with a short name and a
                # trailing-dot alias: every spelling of these names reaches the file.
                aliases = {"quarterly.txt", "quarte~1.txt", "quarterly.txt."}
                if path.parent == directory and path.name.casefold() in aliases:
                    path = target
                return original_lstat(path)

            with patch("wippen.tools.file_observations._GET_PATH", None), patch.object(Path, "lstat", lstat):
                with patch("wippen.tools.file_observations.os.scandir", wraps=os.scandir) as scans:
                    expected = directory / "quarterly.txt"
                    self.assertEqual(observation_path(target), expected)
                    self.assertEqual(observation_path(directory / "QUARTERLY.TXT"), expected)
                    self.assertEqual(observation_path(directory / "QUARTE~1.TXT"), expected)
                    self.assertEqual(observation_path(directory / "Quarterly.txt."), expected)
                    self.assertEqual(observation_path(directory / "Other.TXT"), directory / "other.txt")
                    self.assertEqual(sum(call.args == (directory,) for call in scans.call_args_list), 1)

    @unittest.skipIf(os.name == "nt", "Windows resolves names with a filesystem handle")
    def test_portable_lookup_lists_no_directory_when_case_is_exact(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            directory = root / "src"
            directory.mkdir()
            for name in ("data.txt", "README.md"):
                (directory / name).touch()
            if (directory / "readme.MD").exists():
                self.skipTest("requires a case-sensitive filesystem")
            with patch("wippen.tools.file_observations._GET_PATH", None), \
                    patch("wippen.tools.file_observations.os.scandir", wraps=os.scandir) as scans:
                self.assertEqual(observation_path(directory / "data.txt"), directory / "data.txt")
                self.assertEqual(observation_path(directory / "README.md"), directory / "README.md")
            # Ancestors outside this temporary tree may sit on another volume.
            self.assertNotIn((directory,), [call.args for call in scans.call_args_list])

    def test_case_sensitive_names_keep_separate_observations(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            first, second = root / "notes.txt", root / "NOTES.txt"
            first.write_text("one", encoding="utf-8")
            if second.exists():
                self.skipTest("requires a case-sensitive filesystem")
            second.write_text("two", encoding="utf-8")
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            with log:
                for number, target in enumerate((first, second)):
                    self.assertFalse(execute(registry, log, ToolCall(str(number), "read_file", {"path": str(target)})).is_error)
                self.assertEqual(log.file_versions, {
                    str(first): sha256(b"one").hexdigest(), str(second): sha256(b"two").hexdigest(),
                })
                first.write_text("outside change", encoding="utf-8")
                write = ToolCall("write", "write_file", {"path": str(second), "text": "updated"})
                self.assertFalse(execute(registry, log, write).is_error)
            self.assertEqual(first.read_text(encoding="utf-8"), "outside change")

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
            target.write_text("first\nsecond\n", encoding="utf-8", newline="\n")
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            read = ToolCall("page", "read_file", {"path": "notes.txt", "start_line": 1, "end_line": 1})
            edit = ToolCall("edit", "edit_file", {"path": "notes.txt", "old_text": "first", "new_text": "changed"})
            overwrite = ToolCall("write", "write_file", {"path": "notes.txt", "text": "overwrite"})
            with log:
                self.assertEqual(execute(registry, log, read).text, "first\n")
                target.write_text("first\nexternal\n", encoding="utf-8", newline="\n")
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

    def test_reread_of_deleted_file_allows_recreation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "new.txt"
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            target.write_text("original", encoding="utf-8")
            read = ToolCall("read", "read_file", {"path": target.name})
            write = ToolCall("write", "write_file", {"path": target.name, "text": "created"})
            with log:
                self.assertFalse(execute(registry, log, read).is_error)
                target.unlink()
                blocked = execute(registry, log, write)
                self.assertIn("deleted since you last read or wrote it", blocked.text)
                self.assertFalse(target.exists())
                missing = execute(registry, log, read)
                self.assertTrue(missing.is_error)
                self.assertIn("does not exist", missing.text)
                self.assertIn(str(target), log.file_versions)
                self.assertIsNone(log.file_versions[str(target)])
                self.assertFalse(execute(registry, log, write).is_error)
                self.assertEqual(log.file_versions[str(target)], sha256(b"created").hexdigest())
            self.assertEqual(target.read_text(encoding="utf-8"), "created")

    def test_missing_observation_is_restored_before_recreation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "notes.txt"
            target.write_text("original", encoding="utf-8")
            fields = {"workdir": str(root), "provider": "fixture", "model": "fixture"}

            def external_change(event, data):
                if event == "turn.started" and data["turn"] == 2:
                    target.unlink()

            log = EventLog(root / "logs", listeners=(external_change,))
            registry, _ = builtin_registry(Workspace(root), log)
            read = ToolCall("read", "read_file", {"path": target.name})
            write = ToolCall("write", "write_file", {"path": target.name, "text": "created"})
            missing = ToolCall("missing", "read_file", {"path": target.name})
            model = Session(reply(calls=(read,)), reply(calls=(write,)), reply(calls=(missing,)), reply("Done."))

            with log:
                log.append("session.started", task="Update the notes.", **fields)
                result = run(model, log, root, conversation=Conversation.start("Update the notes."), first_turn=1,
                             context_limits=ContextLimits(100), max_turns=None, token_budget=None,
                             on_text=lambda _: None, registry=registry, approve_tool=lambda _: ToolApproval(True, "user"))
                log.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
            outcomes = [row["data"] for row in entries(log.path) if row["event"] == "tool.finished"]
            self.assertIn("deleted since you last read or wrote it", outcomes[1]["text"])
            self.assertTrue(outcomes[2]["is_error"])
            self.assertEqual(outcomes[2]["file_version"], {"path": str(target), "sha256": None})

            restored = restore(log.path, fields)
            self.assertIn(str(target), restored.file_versions)
            self.assertIsNone(restored.file_versions[str(target)])
            with open_session(root / "logs", registry, lambda _: nullcontext(Session()), restored=restored) as opening:
                opening.start(fields)
                self.assertFalse(execute(opening.registry, opening.log, write, restored.last_turn + 1).is_error)
            self.assertEqual(target.read_text(encoding="utf-8"), "created")

    def test_agent_can_recreate_a_file_it_removed_with_a_command(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "notes.txt"
            target.write_text("original", encoding="utf-8")
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log)
            read = ToolCall("read", "read_file", {"path": target.name})
            command = "Remove-Item -LiteralPath notes.txt" if os.name == "nt" else "rm notes.txt"
            remove = ToolCall("remove", "run_command", {"command": command})
            write = ToolCall("write", "write_file", {"path": target.name, "text": "created"})
            with log:
                self.assertFalse(execute(registry, log, read).is_error)
                removed = execute(registry, log, remove)
                self.assertFalse(removed.is_error, removed.text)
                self.assertFalse(target.exists())
                self.assertTrue(execute(registry, log, write).is_error)
                self.assertTrue(execute(registry, log, read).is_error)
                self.assertFalse(execute(registry, log, write).is_error)
            self.assertEqual(target.read_text(encoding="utf-8"), "created")
