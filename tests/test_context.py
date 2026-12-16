import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.context import ContextLimits
from wippen.tools.workspace import TEXT_LIMIT, ReadError, read_text


class ContextTests(unittest.TestCase):
    def test_input_budget_honors_both_limit_types(self):
        self.assertEqual(ContextLimits(100, 90).allowed_input(5), 90)
        self.assertEqual(ContextLimits(100, 90).allowed_input(20), 80)
        self.assertEqual(ContextLimits(100).allowed_input(20), 80)

    def test_smaller_local_window_keeps_native_compaction_ceiling(self):
        limits = ContextLimits(100, 990, native_window_tokens=1000)
        self.assertEqual(limits.allowed_input(20), 80)
        self.assertEqual(limits.hard_input_limit(), 990)

    def test_workspace_resolves_directory_and_blocks_environment_names_case_insensitively(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            (root / "alias").symlink_to(workspace, target_is_directory=True)
            (workspace / "file.txt").write_text("fixture")
            (workspace / ".ENV").write_text("fixture")
            if os.name == "nt":
                with self.assertRaises(ReadError):
                    read_text(root / "alias", "file.txt")
                access_path = workspace
            else:
                access_path = root / "alias"
            self.assertEqual(read_text(access_path, "file.txt"), "fixture")
            with self.assertRaisesRegex(ReadError, "Environment files are private"):
                read_text(access_path, ".ENV")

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
