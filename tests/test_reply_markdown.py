import io
import random
import unittest

from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from wippen.repl.display import ReplyTiming, TerminalDisplay
from wippen.repl.markdown import SPAN_LIMIT, ReplyMarkdown

BOLD, DIM, OFF = "\x1b[0;1m", "\x1b[0;90m", "\x1b[0m"


def shown(chunks) -> str:
    """The formatted text with <b> for bold and <dim> for secondary text."""
    markdown = ReplyMarkdown()
    fragments = [fragment for chunk in chunks for fragment in markdown.feed(chunk)] + markdown.finish()
    names = {"": None, "class:bold": "b", "class:dim": "dim"}
    text = "".join(f"<{names[style]}>{part}</{names[style]}>" if names[style] and part else part for style, part in fragments)
    # The same line can arrive in several pieces of one style.
    return text.replace("</b><b>", "").replace("</dim><dim>", "")


class ReplyMarkdownTests(unittest.TestCase):
    def test_what_changes_and_what_stays(self):
        for source, expected in (
            ("# Title\nText", "<b>Title</b>\nText"),
            ("### A `name` and **bold** end\n", "<b>A `name` and bold end</b>\n"),
            ("#hashtag, #1 and C#\n####### seven", "#hashtag, #1 and C#\n####### seven"),
            ("This is **very important**.", "This is <b>very important</b>."),
            ("- **Name**: text\n* item\n1. **x**", "- <b>Name</b>: text\n* item\n1. <b>x</b>"),
            # Chinese has no spaces around bold text and may end it with a full stop.
            ("这是**重点。**后面", "这是<b>重点。</b>后面"),
            ("**a `**kw` b** c", "<b>a `**kw` b</b> c"),
            ("Use `**kwargs` or `a ** b`.", "Use `**kwargs` or `a ** b`."),
            ("``a ` **b** `` c", "``a ` **b** `` c"),
            ("2**3 and 2 ** 3 and x**y**z", "2**3 and 2 ** 3 and x**y**z"),
            ("f(**a, x=g(**b))", "f(**a, x=g(**b))"),
            (r"\**not bold**", r"\**not bold**"),
            ("__init__ and *one* and ***three***", "__init__ and *one* and ***three***"),
            ("**never closed\nnext **line**", "**never closed\nnext <b>line</b>"),
            ("an open ` and **bold**", "an open ` and <b>bold</b>"),
            ("| a | **b** |\n|---|---|\n> quote\n---\n[text](url)", "| a | <b>b</b> |\n|---|---|\n> quote\n---\n[text](url)"),
            ("****\n** **\n**", "****\n** **\n**"),
            ("\n\n  indented\n", "\n\n  indented\n"),
        ):
            with self.subTest(source=source):
                self.assertEqual(shown([source]), expected)

    def test_fenced_code_is_indented_and_never_formatted(self):
        for source, expected in (
            ("Run:\n\n```python title=x\n# no heading\n\nd = {**a}  # **b**\n```\n\nDone **now**",
             "Run:\n\n<dim>python title=x</dim>\n  # no heading\n\n  d = {**a}  # **b**\n\nDone <b>now</b>"),
            ("```\nplain\n```", "  plain\n"),
            ("~~~sh\n```\necho\n~~~\nafter", "<dim>sh</dim>\n  ```\n  echo\nafter"),
            ("````md\n```\ninner\n```\n````\nafter", "<dim>md</dim>\n  ```\n  inner\n  ```\nafter"),
            ("1. Step:\n   ```bash\n   ls\n   ```\n2. Next", "1. Step:\n<dim>bash</dim>\n     ls\n2. Next"),
            ("```js\r\nx\r\n```\r\n**b**", "<dim>js</dim>\n  x\r\n<b>b</b>"),
            ("```js\nnever closed", "<dim>js</dim>\n  never closed"),
            ("```inline``` text\n**b**", "```inline``` text\n<b>b</b>"),
        ):
            with self.subTest(source=source):
                self.assertEqual(shown([source]), expected)

    def test_the_cut_into_chunks_does_not_matter(self):
        random.seed(489)
        pieces = ["**", "*", "`", "```", "```py\n", "\r\n", "~~~\n", "# ", "#", "\n", "\n\n", " ", "  ", "word", "é", "重点", "。",
                  "(", ")", ".", "\\", "_", "1", "x" * 90, "**bold**", "`code`"]
        for _ in range(4000):
            source = "".join(random.choices(pieces, k=random.randint(1, 24)))
            whole = shown([source])
            self.assertEqual(shown(source), whole, repr(source))
            cuts = sorted(random.choices(range(len(source) + 1), k=3))
            parts = [source[a:b] for a, b in zip([0, *cuts], [*cuts, len(source)])]
            self.assertEqual(shown(parts), whole, repr(parts))
            # Only markers may go missing.
            kept = whole.replace("<b>", "").replace("</b>", "").replace("<dim>", "").replace("</dim>", "")
            strip = str.maketrans("", "", "*`~# \r\n")
            self.assertEqual(kept.translate(strip), source.translate(strip), repr(source))

    def test_only_an_open_marker_holds_text_back(self):
        markdown = ReplyMarkdown()
        for chunk, expected in (("Some te", "Some te"), ("xt *", "xt "), ("*bo", ""), ("ld** a", "bold a"), ("nd `x", "nd "),
                                ("` more", "`x` more"), ("\n#", "\n"), ("# Ti", "Ti"), ("tle", "tle")):
            self.assertEqual("".join(text for _, text in markdown.feed(chunk)), expected, chunk)
        for marker in ("**", "`"):
            markdown = ReplyMarkdown()
            self.assertEqual(markdown.feed(marker + "x" * (SPAN_LIMIT - 10)), [])
            released = "".join(text for _, text in markdown.feed("y" * 10))
            self.assertEqual(released, marker + "x" * (SPAN_LIMIT - 10) + "y" * 10)
            self.assertEqual("".join(text for _, text in markdown.feed(" on")), " on")


class ReplyLayoutTests(unittest.TestCase):
    def display(self, plain: bool = False) -> tuple[TerminalDisplay, io.StringIO]:
        written = io.StringIO()
        return TerminalDisplay(PlainTextOutput(written) if plain else Vt100_Output(
            written, lambda: Size(rows=24, columns=80), default_color_depth=ColorDepth.DEPTH_4_BIT)), written

    @staticmethod
    def step(display: TerminalDisplay, name: str) -> None:
        display.event("tool.started", {"call_id": name, "name": name, "arguments": {"path": "a.py"}})
        display.event("tool.finished", {"call_id": name, "name": name, "text": "one\n", "elapsed_ns": 1_000_000})

    @staticmethod
    def codes(written: io.StringIO) -> str:
        """The output without carriage returns and the code that turns line wrapping on."""
        return written.getvalue().replace("\r", "").replace("\x1b[?7h", "")

    def lines(self, written: io.StringIO) -> list[str]:
        return self.codes(written).split("\n")

    def words(self, written: io.StringIO) -> str:
        return self.codes(written).replace(OFF, "").replace(DIM, "").replace(BOLD, "")

    def test_one_empty_line_separates_text_and_tool_steps(self):
        display, written = self.display(plain=True)
        display.begin_reply()
        for chunk in ("\n\nFirst I look.", "\n\n"):
            display.text(chunk)
        display.event("model.finished", {"message": {"calls": [{"id": "read", "name": "read"}]}})
        self.step(display, "read")
        # Text that is only empty lines does not split the steps.
        display.text("\n\n")
        display.event("model.finished", {"message": {"calls": []}})
        self.step(display, "edit")
        display.text("Done.\n\nTwo parts.\n")
        display.event("model.finished", {"message": {"calls": []}})
        display.reply_end("completed", 10, ReplyTiming())
        self.assertEqual(self.lines(written), [
            "", "    First I look.", "", "↺ 1 ● read  a.py  ✓ 1 line · 1.0 ms", "↺ 2 ● edit  a.py  ✓ 1 line · 1.0 ms", "",
            "    Done.", "", "    Two parts.", f"    ─ {ReplyTiming().describe()} · 10 tok", "", "",
        ])

    def test_each_result_stays_with_its_own_step(self):
        def started(display, *names):
            for name in names:
                display.event("tool.started", {"call_id": name, "name": name, "arguments": {"path": f"{name}.py"}})

        def finished(display, name, **data):
            display.event("tool.finished", {"call_id": name, "text": name, "elapsed_ns": 1_000_000, **data})

        def in_order(display):
            started(display, "a", "b", "c")
            finished(display, "a")
            finished(display, "b", is_error=True)
            finished(display, "c")

        def out_of_order(display):
            started(display, "a", "b")
            finished(display, "b", is_error=True)
            finished(display, "a")

        def after_a_question(display):
            started(display, "a")
            display.notice("A question.")
            finished(display, "a")

        done = "✓ 1 line · 1.0 ms"
        for steps, expected in (
            (in_order, [f"↺ 1 ● a  a.py  {done}", "↺ 2 ● b  b.py  ✗ b", f"↺ 3 ● c  c.py  {done}"]),
            # The first line was already on the screen, so it comes again with its result.
            (out_of_order, ["↺ 1 ● a  a.py", "↺ 2 ● b  b.py  ✗ b", f"↺ 1 ● a  a.py  {done}"]),
            (after_a_question, ["↺ 1 ● a  a.py", "    A question.", f"      {done}"]),
        ):
            with self.subTest(steps=steps.__name__):
                display, written = self.display(plain=True)
                steps(display)
                self.assertEqual(self.lines(written), [*expected, ""])

    def test_a_terminal_shows_styles_and_other_output_the_words_as_written(self):
        source = "## Result\n**Two** files:\n```python\nx = 1\n```"
        display, written = self.display()
        display.begin_reply()
        display.text(source)
        display.event("model.finished", {"message": {"calls": []}})
        display.line()
        self.assertIn(f"    {BOLD}Result{OFF}\n    {BOLD}Two{OFF} files:\n    {DIM}python{OFF}\n      x = 1{OFF}",
                      self.codes(written))
        self.assertEqual(self.words(written), "\n    Result\n    Two files:\n    python\n      x = 1\n\n")
        display, written = self.display(plain=True)
        display.begin_reply()
        display.text(source)
        display.event("model.finished", {"message": {"calls": []}})
        display.line()
        self.assertEqual(self.lines(written), ["", *("    " + line for line in source.split("\n")), "", ""])

    def test_text_that_was_held_back_survives_a_stop_and_a_notice(self):
        for stopped in (lambda display: display.event("model.finished", {"normalized_stop_reason": "cancelled"}),
                        lambda display: display.after_interrupt()):
            display, written = self.display()
            display.begin_reply()
            display.text("Kept **half a th")
            stopped(display)
            display.notice("stopped")
            self.assertEqual(self.words(written), "\n    Kept \n    **half a th\n    stopped\n")
        display, written = self.display()
        display.begin_reply()
        display.text("Kept **half a th")
        display.notice("Stopping.")
        display.event("model.finished", {"normalized_stop_reason": "cancelled"})
        display.line()
        self.assertEqual(self.words(written), "\n    Kept \n    Stopping.\n    **half a th\n\n")
        display, written = self.display()
        display.begin_reply()
        display.text("```py\na = 1\nb =")
        display.notice("Background tasks: done.")
        display.text(" 2\n```\nAfter **it")
        display.text("**.")
        display.event("model.finished", {"message": {"calls": []}})
        self.assertEqual(self.words(written), "\n    py\n      a = 1\n      b =\n    Background tasks: done.\n     2\n    After it.")

    def test_a_resumed_session_shows_the_same_format(self):
        display, written = self.display()
        display.recap("12345678", (("Question", "# Answer\n\n**Yes**, see:\nthree\nfour\nfive"),))
        text = self.codes(written)
        self.assertIn(f"    {BOLD}Answer{OFF}\n\n    {BOLD}Yes{OFF}, see:\n    three", text)
        self.assertNotIn("four", text)
        self.assertIn("…", text)


if __name__ == "__main__":
    unittest.main()
