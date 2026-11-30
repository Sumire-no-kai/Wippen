import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.context import ContextLimits
from wippen.workspace import TEXT_LIMIT, ReadError, read_text


class ContextTests(unittest.TestCase):
    def test_input_budget_honors_both_limit_types(self):
        self.assertEqual(ContextLimits(100, 90).allowed_input(5), 90)
        self.assertEqual(ContextLimits(100, 90).allowed_input(20), 80)
        self.assertEqual(ContextLimits(100).allowed_input(20), 80)

    def test_pages_use_character_offsets_for_utf8_and_long_lines(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            prefix = "雪" * TEXT_LIMIT
            (root / "large.txt").write_text(prefix + "🎹end", encoding="utf-8")
            first = read_text(root, "large.txt")
            self.assertTrue(first.startswith(prefix))
            self.assertIn(f"offset={TEXT_LIMIT}", first)
            self.assertEqual(read_text(root, "large.txt", TEXT_LIMIT), "🎹end")
            self.assertEqual(read_text(root, "large.txt", TEXT_LIMIT + 100), "")
            with self.assertRaisesRegex(ReadError, "nonnegative integer"):
                read_text(root, "large.txt", -1)
