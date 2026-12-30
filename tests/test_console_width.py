"""Layout on a console that draws symbols such as `·` two cells wide."""

import sys
import unittest

from prompt_toolkit import utils
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from test_repl import MockAnthropic, settings, workspace
from wippen.repl.console_width import count_with, follow_console
from wippen.repl.display import _fit_end, _fit_start
from wippen.repl.session_picker import _column
from wippen.repl.session import Repl, _fit


class NarrowOutput(DummyOutput):
    def get_size(self) -> Size:
        return Size(rows=20, columns=60)


class ConsoleWidthTests(unittest.TestCase):
    def setUp(self):
        known = utils.wcwidth

        def restore():
            utils.wcwidth = known
            utils._CHAR_SIZES_CACHE.clear()

        self.addCleanup(restore)

    def test_only_widths_that_unicode_leaves_open_are_measured(self):
        self.assertEqual(get_cwidth("·"), 1)
        asked = []
        count_with(lambda char: asked.append(char) or 2)
        self.assertEqual(get_cwidth("a·重“·"), 1 + 2 + 2 + 2 + 2)
        # A combining accent is listed as ambiguous, but has no cell of its own.
        self.assertEqual(get_cwidth("e\u0301"), 1)
        self.assertEqual(asked, ["·", "“"])

    def test_lines_fit_a_console_with_wide_symbols(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        for cells in (1, 2):
            with self.subTest(cells=cells):
                count_with(lambda char: cells)
                repl = Repl(settings(MockAnthropic(), root), input=DummyInput(), output=NarrowOutput())
                repl.context, repl.tokens, repl.last_timing = (500, 1000), 0, None
                rule, status = "".join(text for _, text, *_ in repl._status()).split("\n")
                self.assertEqual((get_cwidth(rule), get_cwidth(status)), (60, 60))
                self.assertTrue(status.endswith("/help "), status)
                self.assertEqual(get_cwidth(_fit("重点" * 40, 20)), 20 if cells == 2 else 19)

    def test_wide_paths_and_ellipsis_fit_the_banner_and_picker(self):
        count_with(lambda char: 2)
        self.assertEqual(_fit_end("重点重点", 4), "重…")
        self.assertEqual(_fit_start("重点重点", 4), "…点")
        self.assertEqual(_fit("long", 1), "")
        self.assertEqual(get_cwidth(_column("abc重", 4)), 4)

    @unittest.skipUnless(sys.platform == "win32", "measures a Windows console")
    def test_the_console_is_measured(self):
        follow_console()
        self.assertEqual(get_cwidth("a重"), 3)
        self.assertIn(get_cwidth("·"), (1, 2))


if __name__ == "__main__":
    unittest.main()
