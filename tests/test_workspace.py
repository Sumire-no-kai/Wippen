import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.events import EventLog
from wippen.core.messages import Conversation, UserMessage
from wippen.tools.workspace import ReadError, Workspace, WorkspaceRoot, read_text
from wippen.repl.workspace_commands import append_directory


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.primary = self.directory / "project"
        self.extra = self.directory / "library"
        self.outside = self.directory / "private"
        for path in (self.primary, self.extra, self.outside):
            path.mkdir()
            (path / "data.txt").write_text(path.name)

    def test_resolves_primary_and_explicitly_added_roots(self):
        setup = Workspace(self.primary, [self.extra])
        self.assertEqual(read_text(setup, "data.txt"), "project")
        self.assertEqual(read_text(setup, str(self.extra / "data.txt")), "library")
        with self.assertRaisesRegex(ReadError, "outside"):
            read_text(setup, str(self.outside / "data.txt"))

    def test_symlinks_can_reach_other_selected_roots_but_cannot_leave_them(self):
        (self.primary / "link").symlink_to(self.extra / "data.txt")
        (self.extra / "outside").symlink_to(self.outside / "data.txt")
        setup = Workspace(self.primary, [self.extra])
        self.assertEqual(read_text(setup, "link"), "library")
        with self.assertRaisesRegex(ReadError, "outside"):
            read_text(setup, str(self.extra / "outside"))

    def test_environment_protection_applies_to_direct_paths_and_symlink_targets(self):
        secret = self.extra / ".ENV.private"
        secret.write_text("fixture")
        (self.primary / "link").symlink_to(secret)
        setup = Workspace(self.primary, [self.extra])
        for path in (secret, self.primary / "link"):
            with self.subTest(path=path), self.assertRaisesRegex(ReadError, "private"):
                read_text(setup, str(path))

    def test_additional_config_is_opt_in(self):
        default = Workspace(self.primary, [self.extra, self.extra])
        opted_in = Workspace(self.primary, [self.extra], load_dir_config=True)
        self.assertEqual([root.load_config for root in default.roots], [True, False])
        self.assertEqual([root.load_config for root in opted_in.roots], [True, True])
        with self.assertRaisesRegex(ReadError, "existing directories"):
            Workspace(self.primary, [self.extra / "data.txt"])

    def test_read_only_nested_root_cannot_be_written_through_the_primary_root(self):
        nested = self.primary / "reference"
        nested.mkdir()
        setup = Workspace(self.primary)
        setup.add_root(WorkspaceRoot.from_path(nested, read_only=True))
        with self.assertRaisesRegex(ReadError, "read-only"):
            setup.resolve("reference/new.txt", allow_missing=True, write=True)

    def test_command_appends_history_and_logs_the_added_root(self):
        setup = Workspace(self.primary)
        conversation = Conversation.start("Use the project")
        with EventLog(self.directory / "logs") as log:
            updated = append_directory(setup, conversation, log, self.extra)
            with self.assertRaisesRegex(ReadError, "already"):
                append_directory(setup, updated, log, self.extra)
        record, = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertEqual(updated.messages[:-1], conversation.messages)
        self.assertIsInstance(updated.messages[-1], UserMessage)
        self.assertIn(str(self.extra.resolve()), updated.messages[-1].text)
        self.assertEqual(record["event"], "workspace.directory_added")
        self.assertEqual(record["data"]["root"], setup.roots[-1].record())
        self.assertEqual(record["data"]["message"]["text"], updated.messages[-1].text)
        self.assertEqual(read_text(setup, str(self.extra / "data.txt")), "library")
