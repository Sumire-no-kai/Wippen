"""Exercise both recall formats through the real tool using only synthetic logs."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wippen.core.events import EventLog
from wippen.core.session_lifecycle import archive
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.messages import ToolCall
from wippen.tools import recall_index as index
from wippen.tools.builtins import builtin_registry
from wippen.tools.workspace import Workspace


class RecallUpgradeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = root / "logs"
        self.log = self.enterContext(EventLog(self.directory))
        self.log.append("session.started", workdir=str(root), task=None)
        self.secret = "fixture-private-credential"
        self.registry, _ = builtin_registry(Workspace(root), self.log, recall_scope="all",
                                            memory_secrets=(self.secret,))
        with EventLog(self.directory) as source:
            source.append("session.started", workdir=str(root), task=None)
            source.append("user.message", text='a索引b Ｓtraße "v2.0"/猫 space 👍 ' + self.secret)
        self.source = source.path
        if "index candidates" not in self.ask("strasse"):
            self.skipTest("SQLite lacks FTS5 trigram support")

    def ask(self, query):
        call = ToolCall("query", "recall", {"scope": "past", "query": query})
        result, = execute_tool_batch((call,), self.registry, self.log, 1).results
        self.assertFalse(result.is_error, result.text)
        return result.text

    def test_existing_index_switches_only_on_request_and_can_switch_back(self):
        self.assertIn("cross-project", self.ask("索引"))
        index.set_character_index(self.directory, enabled=True)
        for query in ("索引", "猫", "👍", "STRASSE", '"v2.0"/猫 s', " "):
            with self.subTest(query=query):
                result = self.ask(query)
                self.assertIn("index candidates", result)
                self.assertIn(self.source.stem, result)
                self.assertNotIn(self.secret, result)
        self.assertNotIn(self.source.stem, self.ask("引索"))
        self.assertNotIn(self.source.stem, self.ask("索b"))
        self.assertNotIn(self.source.stem, self.ask(self.secret))
        index.set_character_index(self.directory, enabled=True)
        self.assertIn("Refreshed 0 sessions", self.ask("索引"))
        index.set_character_index(self.directory, enabled=False)
        self.assertIn("cross-project", self.ask("索引"))
        self.assertIn(self.source.stem, self.ask("strasse"))

    def test_failed_switch_leaves_the_original_index_usable(self):
        with patch.object(index, "_schema", side_effect=sqlite3.OperationalError("interrupted")):
            with self.assertRaises(sqlite3.OperationalError):
                index.set_character_index(self.directory, enabled=True)
        result = self.ask("strasse")
        self.assertIn(self.source.stem, result)
        self.assertIn("Refreshed 0 sessions", result)

    def test_concurrent_reader_scans_while_the_first_refresh_holds_the_writer(self):
        from bench.recall_upgrade import fixture, overlap

        with TemporaryDirectory() as tmp:
            current, probes = fixture(Path(tmp), 8)
            observation = overlap(current, probes)
            self.assertEqual(observation["during"], [("scan", True)] * 4)
            self.assertEqual(observation["after"], [("index", True)] * 4)

    def test_resume_after_a_bounded_pass_then_hide_and_erase(self):
        index.set_character_index(self.directory, enabled=True)
        with patch.object(index, "BUILD_SECONDS", 0):
            partial = self.ask("索引")
        self.assertIn("Some logs are not yet indexed", partial)
        self.assertNotIn(self.source.stem, partial)
        self.assertIn(self.source.stem, self.ask("索引"))
        with closing(index._connect(self.directory)) as db:
            text, = db.execute("SELECT text FROM searchable").fetchone()
            self.assertNotIn(index._characters(self.secret), text)
            self.assertIn(index._characters("索引"), text)
        archive(self.source)
        self.assertNotIn(self.source.stem, self.ask("索引"))
        index.forget_index(self.source, erase=True)
        with closing(index._connect(self.directory)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM searchable").fetchone(), (0,))

    def test_stale_character_hits_are_verified_even_when_refresh_stops(self):
        index.set_character_index(self.directory, enabled=True)
        self.assertIn(self.source.stem, self.ask("索引"))
        with self.source.open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with patch.object(index, "BUILD_SECONDS", 0):
            self.assertNotIn(self.source.stem, self.ask("索引"))
