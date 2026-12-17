"""Exercise archive visibility, deletion approval and concurrent writer checks."""

import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import Mock, patch

from wippen.core.dreaming import IDLE_SECONDS, select_sources
from wippen.core.events import EventLog, LogUnavailable
from wippen.core.memory_items import MemoryItemError, MemoryStore, project_key
from wippen.core.memory_privacy import redact_memory
from wippen.core.session_lifecycle import LifecycleError, archive, artifact_paths, delete, deletion_plan
from wippen.core.session_visibility import is_hidden
from wippen.core.sessions import list_sessions
from wippen.repl.lifecycle_commands import connect_lifecycle
from wippen.tools.recall_index import forget_index, search_index
from wippen.tools.recall_past import search_past


class SessionLifecycleTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.logs = self.root / "logs"
        self.store = MemoryStore(self.root / "config")
        self.project = project_key(str(self.root))
        self.fields = {"provider": "fixture", "model": "fake", "workdir": str(self.root)}

    def add(self, task="Run the unique smoke fixture.", **fields):
        with EventLog(self.logs) as log:
            log.append("session.started", task=task, **(self.fields | fields))
        return log

    def test_archive_picker_excludes_partly_deleted_logs_and_aliases(self):
        from wippen.core.sessions import archived_summary
        from wippen.core.session_visibility import deletion_marker

        log = self.add()
        archive(log.path)
        self.assertIsNotNone(archived_summary(log.path, self.fields, None))
        marker = deletion_marker(log.path)
        marker.parent.mkdir(exist_ok=True)
        marker.touch()
        self.assertIsNone(archived_summary(log.path, self.fields, None))
        alias = log.path.with_name("a" * 32 + ".jsonl")
        alias.write_bytes(log.path.read_bytes())
        archive(alias)
        self.assertIsNone(archived_summary(alias, self.fields, None))

    def test_archive_hides_picker_recall_and_dreaming_without_a_log_edit(self):
        source = self.add()
        current = self.add(task="Search past sessions.")
        os.utime(source.path, (1_800_000_000,) * 2)
        before = source.path.read_bytes()
        self.assertIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))
        self.assertIn(source.path, [row.path for row in list_sessions(self.logs, None)])
        archive(source.path)
        self.assertTrue(is_hidden(source.path))
        self.assertEqual(source.path.read_bytes(), before)
        self.assertNotIn(source.path, [row.path for row in list_sessions(self.logs, None)])
        self.assertNotIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))
        self.assertNotIn(source.session_id, search_past(current.path, "smoke", None))
        eligible = select_sources(self.logs, self.store, "all", self.project, now=1_800_000_001 + IDLE_SECONDS)
        self.assertNotIn(source.path, {item.path for item in eligible})
        with self.assertRaises(LogUnavailable):
            with EventLog.reopen(source.path, source.session_id, 1, len(before)):
                self.fail("An archived log accepted a stale resume.")
        archive(source.path, restore=True)
        self.assertEqual(source.path.read_bytes(), before)
        self.assertIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))

    def test_delete_refuses_a_writer_and_removes_derivatives_but_keeps_branches(self):
        with EventLog(self.logs) as active:
            active.append("session.started", task="Active", **self.fields)
            with self.assertRaisesRegex(LifecycleError, "open"):
                delete(active.path, self.store, (), frozenset())
            self.assertTrue(active.path.exists())
            self.assertFalse(is_hidden(active.path))
        source = self.add()
        child = self.add(parent_session_id=source.session_id)
        grandchild = self.add(parent_session_id=child.session_id)
        other = self.add(task="Independent source.")
        branch = self.add(forked_from_session_id=source.session_id, forked_from_sequence=2)
        dream = self.add(memory_dream=True, dream_sources=[source.session_id, other.session_id])
        unrelated_dream = self.add(memory_dream=True, dream_sources=[other.session_id])
        removed_logs = (source, child, grandchild, dream)
        for log in removed_logs:
            for path in artifact_paths(log.path):
                path.mkdir()
                (path / "fixture").write_text("data")
        self.store.propose("Still pending.", "project", self.project, source.session_id, sequence=1)
        keep = self.store.propose("Retain this.", "project", self.project, source.session_id, sequence=1)
        remove = self.store.propose("Remove this.", "project", self.project, source.session_id, sequence=1)
        self.store.change("approve", keep.id)
        self.store.change("approve", remove.id)
        reviewed = self.store.items("approved", source=source.session_id)
        with patch("wippen.tools.recall_index.forget_index", wraps=forget_index) as forget:
            delete(source.path, self.store, reviewed, frozenset({remove.id}))
        self.assertTrue(all(not log.path.exists() and is_hidden(log.path) for log in removed_logs))
        self.assertTrue(all(not path.exists() for log in removed_logs for path in artifact_paths(log.path)))
        self.assertEqual({call.args[0] for call in forget.call_args_list if call.kwargs == {"erase": True}},
                         {log.path for log in removed_logs})
        self.assertTrue(all(log.path.exists() for log in (branch, other, unrelated_dream)))
        self.assertEqual(self.store.items("pending"), ())
        self.assertEqual([item.id for item in self.store.items("approved")], [keep.id])

    def test_delete_refuses_a_child_or_dream_log_with_a_writer(self):
        source = self.add()
        for fields in ({"parent_session_id": source.session_id},
                       {"memory_dream": True, "dream_sources": [source.session_id]}):
            with self.subTest(fields=fields), EventLog(self.logs) as related:
                related.append("session.started", task="Still writing.", **(self.fields | fields))
                with self.assertRaisesRegex(LifecycleError, "open"):
                    delete(source.path, self.store, (), frozenset())
                self.assertTrue(source.path.exists())
                self.assertFalse(is_hidden(source.path) or is_hidden(related.path))

    @skipIf(os.name == "nt", "The descriptor limit is set through the POSIX resource module.")
    def test_delete_holds_no_descriptor_per_child(self):
        import resource

        source = self.add()
        children = [self.add(parent_session_id=source.session_id) for _ in range(100)]
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        # Leave room for the store, the index and the locks this process
        # needs, but not for one open descriptor per child.
        resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/dev/fd")) + 40, hard))
        try:
            delete(source.path, self.store, (), frozenset())
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertFalse(any(log.path.exists() for log in (source, *children)))

    def test_changed_approval_list_does_not_remove_a_session(self):
        source = self.add()
        item = self.store.propose("Review me.", "project", self.project, source.session_id, sequence=1)
        self.store.change("approve", item.id)
        with self.assertRaisesRegex(MemoryItemError, "changed"):
            delete(source.path, self.store, (), frozenset())
        self.assertTrue(source.path.exists())
        self.assertFalse(is_hidden(source.path))
        self.assertEqual(self.store.items("approved")[0].id, item.id)

    def test_delete_refuses_derivatives_added_after_confirmation(self):
        source = self.add()
        reviewed = deletion_plan(source.path)
        child = self.add(parent_session_id=source.session_id)
        with self.assertRaisesRegex(LifecycleError, "changed"):
            delete(source.path, self.store, (), frozenset(), plan=reviewed)
        self.assertTrue(source.path.exists())
        self.assertTrue(child.path.exists())
        self.assertFalse(is_hidden(source.path))
        self.assertFalse(is_hidden(child.path))

    def test_another_filename_cannot_resurface_an_archived_or_deleted_session(self):
        source = self.add()
        current = self.add(task="Look up smoke.")
        alias = self.logs / "backup.jsonl"
        alias.write_bytes(source.path.read_bytes())
        self.assertIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))
        archive(source.path)
        self.assertNotIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))
        self.assertNotIn(source.session_id, search_past(current.path, "smoke", None))
        self.assertNotIn(source.session_id, {row.session_id for row in list_sessions(self.logs, None)})
        archive(source.path, restore=True)
        delete(source.path, self.store, (), frozenset())
        self.assertTrue(alias.exists())
        self.assertNotIn(source.session_id, search_index(current.path, "smoke", None, scrub=redact_memory))
        self.assertNotIn(source.session_id, search_past(current.path, "smoke", None))

    def test_repl_delete_lists_targets_and_honors_declined_confirmation(self):
        source = self.add()
        child = self.add(parent_session_id=source.session_id)
        other = self.add(task="Independent source.")
        dream = self.add(memory_dream=True, dream_sources=[source.session_id, other.session_id])
        commands = {}
        session = SimpleNamespace(
            memory_temporary=False, settings=SimpleNamespace(log_dir=self.logs), display=Mock(),
            add_command=lambda command: commands.setdefault(command.name, command),
        )
        connect_lifecycle(session, self.store)
        with patch("wippen.repl.lifecycle_commands.confirm", return_value=False) as confirm:
            commands["delete"].run(session, source.session_id)
        prompt = confirm.call_args.args[1]
        for log in (source, child, dream):
            self.assertIn(log.path.name, prompt)
            for artifact in artifact_paths(log.path):
                self.assertIn(artifact.name, prompt)
            self.assertTrue(log.path.exists())
        self.assertIn("derived data", prompt)
        self.assertNotIn(other.path.name, prompt)

    def test_an_interrupt_before_anything_is_removed_leaves_the_session_visible(self):
        source = self.add()
        with patch.object(self.store, "remove_source", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            delete(source.path, self.store, (), frozenset())
        self.assertTrue(source.path.exists())
        self.assertFalse(is_hidden(source.path))

    def test_repl_reports_an_interrupted_deletion_that_must_be_finished(self):
        source = self.add()
        for path in artifact_paths(source.path):
            path.mkdir()
        commands = {}
        session = SimpleNamespace(
            memory_temporary=False, settings=SimpleNamespace(log_dir=self.logs), display=Mock(),
            add_command=lambda command: commands.setdefault(command.name, command),
        )
        connect_lifecycle(session, self.store)
        with (patch("wippen.repl.lifecycle_commands.confirm", return_value=True),
              patch("wippen.core.session_lifecycle.shutil.rmtree", side_effect=KeyboardInterrupt)):
            commands["delete"].run(session, source.session_id)
        self.assertTrue(is_hidden(source.path))
        self.assertIn(f"/delete {source.session_id}", session.display.error.call_args.args[0])

    def repl(self):
        commands = {}
        session = SimpleNamespace(
            memory_temporary=False, settings=SimpleNamespace(log_dir=self.logs), display=Mock(),
            add_command=lambda command: commands.setdefault(command.name, command),
        )
        connect_lifecycle(session, self.store)
        return session, commands

    def test_restore_without_an_id_lists_archived_sessions(self):
        archived = self.add(task="Investigate the flaky upload test.")
        self.add(task="Still visible.")
        archive(archived.path)
        session, commands = self.repl()
        commands["restore"].run(session, "")
        shown = "\n".join(call.args[0] for call in session.display.notice.call_args_list)
        self.assertIn(archived.session_id[:8], shown)
        self.assertIn("Investigate the flaky upload test.", shown)
        self.assertIn(self.root.name, shown)
        self.assertIn(datetime.fromtimestamp(archived.path.stat().st_mtime).strftime("%Y-%m-%d"), shown)
        self.assertNotIn("Still visible.", shown)
        session.display.error.assert_not_called()

    def test_delete_confirmation_names_the_session_and_its_date(self):
        source = self.add(task="Investigate the flaky upload test.")
        session, commands = self.repl()
        with patch("wippen.repl.lifecycle_commands.confirm", return_value=False) as confirm:
            commands["delete"].run(session, source.session_id)
        prompt = confirm.call_args.args[1]
        self.assertIn("Investigate the flaky upload test.", prompt)
        self.assertIn(datetime.fromtimestamp(source.path.stat().st_mtime).strftime("%Y-%m-%d"), prompt)

    def link_markers(self, name, target):
        self.logs.mkdir(exist_ok=True)
        try:
            (self.logs / name).symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Cannot create a directory link here ({exc}).")

    def test_restore_and_delete_refuse_linked_marker_directories(self):
        source = self.add()
        # A linked marker directory that points at the logs themselves
        # would make restore unlink the session log.
        self.link_markers(".archived", self.logs)
        with self.assertRaisesRegex(LifecycleError, "link"):
            archive(source.path, restore=True)
        self.assertTrue(source.path.exists())
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.logs / ".archived").unlink()
        self.link_markers(".archived", elsewhere)
        decoy = elsewhere / source.path.name
        decoy.write_text("keep")
        with self.assertRaisesRegex(LifecycleError, "link"):
            delete(source.path, self.store, (), frozenset())
        self.assertTrue(source.path.exists())
        self.assertEqual(decoy.read_text(), "keep")
        self.assertFalse(os.path.lexists(self.logs / ".deleting" / source.path.name))

    def test_markers_are_flushed_to_disk(self):
        source = self.add()
        with patch("wippen.core.session_lifecycle.os.fsync", wraps=os.fsync) as fsync:
            archive(source.path)
        self.assertGreaterEqual(fsync.call_count, 1 if os.name == "nt" else 2)
        with patch("wippen.core.session_lifecycle.os.fsync", wraps=os.fsync) as fsync:
            archive(source.path, restore=True)
        self.assertGreaterEqual(fsync.call_count, 0 if os.name == "nt" else 1)
        with patch("wippen.core.session_lifecycle.os.fsync", wraps=os.fsync) as fsync:
            delete(source.path, self.store, (), frozenset())
        self.assertGreaterEqual(fsync.call_count, 1 if os.name == "nt" else 2)
