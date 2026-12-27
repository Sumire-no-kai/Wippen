import unittest
from unittest.mock import patch

from wippen.paths import quoted_path


class QuotedPathTests(unittest.TestCase):
    def test_windows_separators_are_shown_once_and_control_characters_stay_escaped(self):
        with patch("wippen.paths.sys.platform", "win32"):
            for path, shown in (
                (r"C:\Users\名字\new notes.txt", r"'C:\Users\名字\new notes.txt'"),
                (r"\\server\share\a.txt", r"'\\server\share\a.txt'"),
                ("C:\\work\\a\x1b[2J.txt", r"'C:\work\a\x1b[2J.txt'"),
                (r"C:\it's\a.txt", r'''"C:\it's\a.txt"'''),
            ):
                with self.subTest(path=path):
                    self.assertEqual(quoted_path(path), shown)

    def test_a_backslash_in_a_posix_name_differs_from_an_escaped_character(self):
        with patch("wippen.paths.sys.platform", "linux"):
            self.assertEqual(quoted_path("/work/a\\nb"), r"'/work/a\\nb'")
            self.assertEqual(quoted_path("/work/a\nb"), r"'/work/a\nb'")


if __name__ == "__main__":
    unittest.main()
