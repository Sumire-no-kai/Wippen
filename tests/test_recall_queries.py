import sqlite3
import unittest

from bench.recall_queries import KINDS, MODES, index, measure


class RecallQueryTests(unittest.TestCase):
    def setUp(self):
        database = sqlite3.connect(":memory:")
        try:
            database.execute("CREATE VIRTUAL TABLE tr USING fts5(text, tokenize='trigram case_sensitive 1')")
        except sqlite3.OperationalError:
            self.skipTest("SQLite lacks FTS5 trigram support")
        finally:
            database.close()

    def test_upgrade_driver_hands_the_old_index_to_the_real_reader(self):
        from bench.recall_upgrade import measure as compare

        results = list(compare(8, 1))
        upgraded, = [r for r in results if r["mode"] == "upgrade"]
        self.assertEqual(upgraded["runs"][0]["passes"], [8])
        self.assertEqual(upgraded["matched"], [list(range(16))])

    def test_selected_tokenizers_keep_source_checks(self):
        before = index._schema, index._characters, sqlite3.connect
        for mode in MODES:
            with self.subTest(mode=mode):
                result = measure(mode, 8, 1)
                expected = dict.fromkeys(KINDS, 4)
                if mode == "word":
                    expected.update(short=0, filename=2, version=2, mixed=2)
                self.assertEqual(result["hits"], expected)
                self.assertEqual(result["bytes"] == 0, mode == "scan")
                self.assertEqual(before, (index._schema, index._characters, sqlite3.connect))
