import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.tools.references import INLINE_LIMIT, expand_references, reference_candidates
from wippen.tools.workspace import Workspace


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.primary = self.root / "project"
        self.extra = self.root / "extra"
        self.primary.mkdir()
        self.extra.mkdir()
        self.workspace = Workspace(self.primary, [self.extra])

    def test_quoted_paths_and_line_ranges_inline_only_the_requested_text(self):
        (self.primary / "notes file.txt").write_text("first\nsecond\nthird\n")
        task = 'Compare @"notes file.txt"#2-2 with @"notes file.txt"#2-2.'
        result = expand_references(self.workspace, task)
        self.assertTrue(result.startswith(task))
        self.assertEqual(result.count('Referenced file "notes file.txt" (lines 2-2)'), 1)
        self.assertTrue(result.endswith("second\n"))
        self.assertNotIn("third", result)

    def test_large_and_media_references_keep_paths_without_reading_into_context(self):
        (self.primary / "large.txt").write_bytes(b"x" * (INLINE_LIMIT + 1))
        (self.primary / "document.pdf").write_text("fixture PDF")
        result = expand_references(self.workspace, "Use @large.txt and @document.pdf.")
        self.assertIn('Referenced path "large.txt".', result)
        self.assertIn('Referenced path "document.pdf".', result)
        self.assertNotIn("fixture PDF", result)
        self.assertLess(len(result), 180)

    def test_directory_lists_one_level_and_suppresses_private_targets(self):
        (self.primary / "dir").mkdir()
        selected = self.primary / "dir"
        (selected / "nested").mkdir()
        (selected / "nested" / "internal.txt").write_text("fixture")
        (selected / "visible.txt").write_text("fixture")
        (selected / ".ENV").write_text("do not inline")
        (selected / "link").symlink_to(self.root / "outside.txt")
        result = expand_references(self.workspace, "List @dir.")
        self.assertIn('"nested/"', result)
        self.assertIn('"visible.txt"', result)
        self.assertNotIn("internal.txt", result)
        self.assertNotIn(".ENV", result)
        self.assertNotIn("link", result)

    def test_added_roots_and_unrecognized_mentions(self):
        (self.extra / "fixture.txt").write_text("added root")
        (self.root / "outside.txt").write_text("private fixture")
        (self.primary / "linked.txt").symlink_to(self.root / "outside.txt")
        plain = "Email example@example.com or ask @colleague."
        self.assertEqual(expand_references(self.workspace, plain), plain)
        result = expand_references(
            self.workspace,
            f'Use @"{self.extra / "fixture.txt"}", @linked.txt, and @"{self.root / "outside.txt"}".',
        )
        self.assertTrue(result.endswith("added root"))
        self.assertEqual(result.count("Referenced file"), 1)
        self.assertNotIn("private fixture", result)

    def test_fuzzy_candidates_respect_gitignore_and_include_directories(self):
        (self.primary / ".gitignore").write_text("archive/\n*.log\n")
        (self.primary / "archive").mkdir()
        (self.primary / "archive" / "reference.txt").write_text("fixture")
        (self.primary / "source").mkdir()
        (self.primary / "source" / "reference.txt").write_text("fixture")
        (self.primary / "reference.log").write_text("fixture")
        self.assertIn("source", reference_candidates(self.workspace, "src"))
        self.assertEqual(reference_candidates(self.workspace, "refer"), ["source/reference.txt"])
