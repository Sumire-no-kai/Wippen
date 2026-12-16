import json
import os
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

    @unittest.skipUnless(os.name == "posix", "uses the POSIX password database")
    def test_credentials_stay_private_under_the_account_home_when_home_moves(self):
        import pwd
        from unittest.mock import patch

        account = Path(pwd.getpwuid(os.getuid()).pw_dir)
        with patch.dict(os.environ, {"HOME": str(self.outside)}):
            setup = Workspace(self.primary)
        for home in (self.outside, account):
            with self.subTest(home=home):
                self.assertIn(home / ".ssh", setup.private_paths)
                with self.assertRaisesRegex(ReadError, "Credential paths are private"):
                    setup.check_private(home / ".ssh" / "id_fixture")
                # The shell backends take their masks from the same list.
                self.assertIn((home / ".aws").resolve(), setup.shell_scope().private)
        # With HOME at the account's own home, each location is listed once.
        with patch.dict(os.environ, {"HOME": str(account)}):
            self.assertEqual(len(Workspace(self.primary).private_paths), 8)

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
        if os.name == "nt":
            with self.assertRaisesRegex(ReadError, "reparse point"):
                read_text(setup, "link")
            with self.assertRaisesRegex(ReadError, "reparse point"):
                read_text(setup, str(self.extra / "outside"))
            return
        self.assertEqual(read_text(setup, "link"), "library")
        with self.assertRaisesRegex(ReadError, "outside"):
            read_text(setup, str(self.extra / "outside"))

    def test_environment_protection_applies_to_direct_paths_and_symlink_targets(self):
        secret = self.extra / ".ENV.private"
        secret.write_text("fixture")
        (self.primary / "link").symlink_to(secret)
        setup = Workspace(self.primary, [self.extra])
        for path in (secret, self.primary / "link"):
            with self.subTest(path=path), self.assertRaisesRegex(ReadError, "private|reparse point"):
                read_text(setup, str(path))

    def test_additional_config_is_opt_in(self):
        default = Workspace(self.primary, [self.extra, self.extra])
        opted_in = Workspace(self.primary, [self.extra], load_dir_config=True)
        self.assertEqual([root.load_config for root in default.roots], [True, False])
        self.assertEqual([root.load_config for root in opted_in.roots], [True, True])
        with self.assertRaisesRegex(ReadError, "existing directories"):
            Workspace(self.primary, [self.extra / "data.txt"])

    def test_standard_environment_templates_are_readable_but_other_names_are_private(self):
        setup = Workspace(self.primary)
        for name in (".env.example", ".env.sample", ".ENV.TEMPLATE", ".env.dist"):
            (self.primary / name).write_text("VARIABLE=placeholder")
            with self.subTest(name=name):
                self.assertEqual(read_text(setup, name), "VARIABLE=placeholder")
        for name in (".env", ".env.local", ".env.example.private"):
            (self.primary / name).write_text("fixture")
            with self.subTest(name=name), self.assertRaisesRegex(ReadError, "private"):
                read_text(setup, name)

    def test_template_alias_cannot_expose_private_files_or_directory_contents(self):
        secret = self.primary / ".env.local"
        secret.write_text("fixture")
        (self.primary / ".env.example").symlink_to(secret)
        template_directory = self.primary / ".env.sample"
        template_directory.mkdir()
        (template_directory / "settings").write_text("fixture")
        setup = Workspace(self.primary)
        for path in (".env.example", ".env.sample/settings"):
            with self.subTest(path=path), self.assertRaisesRegex(ReadError, "private|reparse point"):
                read_text(setup, path)

    def test_read_only_nested_root_cannot_be_written_through_the_primary_root(self):
        nested = self.primary / "reference"
        nested.mkdir()
        setup = Workspace(self.primary)
        setup.add_root(WorkspaceRoot.from_path(nested, read_only=True))
        with self.assertRaisesRegex(ReadError, "read-only"):
            setup.resolve("reference/new.txt", allow_missing=True, write=True)

    def test_roots_inside_the_state_directory_are_refused_before_logging(self):
        state = self.directory / "state"
        (state / "inside").mkdir(parents=True)
        setup = Workspace(self.primary)
        setup.state_directory = state.resolve()
        conversation = Conversation.start("Use the project")
        with EventLog(self.directory / "logs") as log:
            for path in (state, state / "inside"):
                with self.assertRaisesRegex(ReadError, "session state are protected"):
                    append_directory(setup, conversation, log, path)
                with self.assertRaisesRegex(ReadError, "session state are protected"):
                    setup.add_root(WorkspaceRoot.from_path(path))
            # A root that contains the state directory is still allowed.
            append_directory(setup, conversation, log, self.directory)
        self.assertEqual([root.path for root in setup.roots], [self.primary.resolve(), self.directory.resolve()])
        records = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertEqual([record["data"]["root"]["path"] for record in records], [str(self.directory.resolve())])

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
        self.assertIn(json.dumps(str(self.extra.resolve()), ensure_ascii=False), updated.messages[-1].text)
        self.assertEqual(record["event"], "workspace.directory_added")
        self.assertEqual(record["data"]["root"], setup.roots[-1].record())
        self.assertEqual(record["data"]["message"]["text"], updated.messages[-1].text)
        self.assertEqual(read_text(setup, str(self.extra / "data.txt")), "library")
