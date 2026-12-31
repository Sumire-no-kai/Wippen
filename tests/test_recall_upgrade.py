"""Exercise automatic recall upgrades through the real tool using only synthetic logs."""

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
            source.append("user.message", text='a索引b Ｓtraße "v2.0"/猫 space 👍 \0 ' + self.secret)
        self.source = source.path
        with closing(sqlite3.connect(":memory:")) as db:
            try:
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
            except sqlite3.OperationalError:
                self.skipTest("SQLite lacks FTS5")

    def legacy_index(self):
        with closing(index._connect(self.directory)) as db, db:
            db.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY, revision TEXT, session_id TEXT, "
                       "project TEXT, untrusted INTEGER)")
            db.execute("CREATE TABLE unindexed (name TEXT PRIMARY KEY, too_large_at TEXT)")
            try:
                db.execute("CREATE VIRTUAL TABLE searchable USING fts5("
                           "text, name UNINDEXED, position UNINDEXED, sequence UNINDEXED, "
                           "tokenize='trigram case_sensitive 1')")
            except sqlite3.OperationalError:
                self.skipTest("SQLite cannot create a legacy index")
            stamp = index.revision(self.source.stat())
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (self.source.name, stamp, self.source.stem, "", 0))
            db.execute("INSERT INTO searchable VALUES ('legacy',?,0,1)", (self.source.name,))
            db.execute("INSERT INTO unindexed VALUES (?,?)", (self.source.name, stamp))

    def ask(self, query):
        call = ToolCall("query", "recall", {"scope": "past", "query": query})
        result, = execute_tool_batch((call,), self.registry, self.log, 1).results
        self.assertFalse(result.is_error, result.text)
        return result.text

    def test_one_character_builds_a_new_index(self):
        result = self.ask("猫")
        self.assertIn("Refreshed 1 sessions", result)
        self.assertIn(self.source.stem, result)
        self.assertIn("Refreshed 0 sessions", self.ask("索引"))

    def test_two_characters_upgrade_an_existing_index_and_discard_old_stamps(self):
        self.legacy_index()
        for query in ("索引", "猫", "👍", "\0", "STRASSE", '"v2.0"/猫 s', " "):
            with self.subTest(query=query):
                result = self.ask(query)
                self.assertIn("index candidates", result)
                self.assertIn(self.source.stem, result)
                self.assertNotIn(self.secret, result)
        self.assertNotIn(self.source.stem, self.ask("引索"))
        self.assertNotIn(self.source.stem, self.ask("索b"))
        self.assertNotIn(self.source.stem, self.ask(self.secret))
        self.assertIn("Refreshed 0 sessions", self.ask("索引"))
        with closing(index._connect(self.directory)) as db:
            self.assertIsNone(db.execute("SELECT * FROM unindexed").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM searchable WHERE text='legacy'").fetchone())
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT revision FROM sessions")

    def test_busy_upgrade_scans_and_retries_after_the_lock_clears(self):
        self.legacy_index()
        with closing(index._connect(self.directory)) as db:
            db.execute("BEGIN IMMEDIATE")
            result = self.ask("索引")
            self.assertIn("prior cross-project sessions", result)
            self.assertIn(self.source.stem, result)
            self.assertEqual(db.execute("SELECT text FROM searchable").fetchone(), ("legacy",))
        self.assertIn("Refreshed 1 sessions", self.ask("索引"))

    def test_failed_upgrade_leaves_the_original_tables_intact(self):
        self.legacy_index()
        with patch.object(index, "_schema", side_effect=sqlite3.OperationalError("interrupted")):
            self.assertIn("prior cross-project sessions", self.ask("strasse"))
        with closing(index._connect(self.directory)) as db:
            self.assertEqual(db.execute("SELECT text FROM searchable").fetchone(), ("legacy",))
            self.assertIsNotNone(db.execute("SELECT revision FROM sessions").fetchone())
            self.assertIsNotNone(db.execute("SELECT * FROM unindexed").fetchone())
        self.assertIn("Refreshed 1 sessions", self.ask("strasse"))

    def test_an_old_writer_cannot_insert_plain_text_after_the_upgrade(self):
        self.legacy_index()
        with closing(index._connect(self.directory)) as old:
            old.execute("SELECT name, revision FROM sessions").fetchall()
            self.assertIn("index candidates", self.ask("strasse"))
            # A pre-upgrade writer parsed another log before its first write.
            with self.assertRaises(sqlite3.IntegrityError):
                old.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", ("other", "1:2:3:4:5", "id", "", 0))

    def test_reading_the_first_log_does_not_hold_a_database_lock(self):
        with closing(index._database(self.directory)) as db:
            observed = []

            def scrub(text):
                observed.append(db.in_transaction)
                return text

            index._refresh(db, self.log.path, scrub)
            self.assertTrue(observed)
            self.assertFalse(any(observed))

    def test_concurrent_reader_scans_while_the_first_refresh_holds_the_writer(self):
        from bench.recall_upgrade import fixture, overlap

        with TemporaryDirectory() as tmp:
            current, probes = fixture(Path(tmp), 8)
            observation = overlap(current, probes)
            self.assertEqual(observation["during"], [("scan", True)] * 4)
            self.assertEqual(observation["after"], [("index", True)] * 4)

    def test_resume_after_a_bounded_pass_then_hide_and_erase(self):
        self.legacy_index()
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
        self.assertIn(self.source.stem, self.ask("索引"))
        with self.source.open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with patch.object(index, "BUILD_SECONDS", 0):
            self.assertNotIn(self.source.stem, self.ask("索引"))
