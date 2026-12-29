"""Format the Markdown of a streamed reply for the terminal's own scrollback.

What has been printed there cannot be redrawn. So text is passed on as soon as
its meaning is certain, and only an open marker is held back until its other
half arrives, its line ends or it grows too long to be one. A marker without
another half is printed as the model wrote it.

Three constructs change: headings and `**bold**` become bold, and fenced code
is indented under its language name. Everything else stays as written. That
includes `__name__`, which is more often Python than emphasis, and inline code,
whose backticks set it apart without a colour of its own.
"""

import re

Fragments = list[tuple[str, str]]

CODE_INDENT = "  "
# The longest marked text that is recognised, so an unmatched marker in a long
# line does not stop the stream until the line ends.
SPAN_LIMIT = 500

_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+")
_FENCE = re.compile(r"[ \t]*(?:(?P<ticks>`{3,})(?P<info>[^`]*)|(?P<tildes>~{3,})(?P<note>.*))")
# The start of a line that can still become a heading or a fence.
_UNDECIDED = re.compile(r" {0,3}#{0,6}[ \t]*|[ \t]*(?:`{0,2}|`{3,}[^`]*|~{1,2}|~{3,}.*)")
_MARKER = re.compile(r"`+|\*+")
# As in CommonMark, bold text neither starts nor ends with a space, and `(**`
# before a word opens rather than closes. Only ASCII counts there: Chinese has
# no spaces around bold text and often ends it with a full stop.
_BOLD = re.compile(
    r"\*\*((?![\s*])(?:`[^`]*`|[^`])+?(?<![\s*]))"
    r"(?:(?<![!-/:-@\[-`{-~])\*\*(?!\*)|\*\*(?![*0-9A-Za-z_]))"
)


class ReplyMarkdown:
    """Turns the chunks of one message into styled text. How the text is cut does not matter."""

    def __init__(self) -> None:
        self._held = ""
        self._line_start = True
        self._heading = False
        # The fence that opened the current code block.
        self._fence = ""
        # The character before `_held`, which decides whether `**` can open.
        self._previous = ""

    def feed(self, chunk: str) -> Fragments:
        """Format as much as is certain so far."""
        *lines, rest = (self._held + chunk).split("\n")
        shown: Fragments = []
        for line in lines:
            shown += self._end_line(line, "\n")
        formatted, self._held = self._advance(rest, ended=False)
        return shown + formatted

    def finish(self) -> Fragments:
        """Format what is still held back, because the message is over."""
        return self._end_line(self._held, "")

    def _end_line(self, line: str, newline: str) -> Fragments:
        """Format the rest of a line. A line that is only a fence is not printed."""
        if self._line_start and self._fence:
            mark = line.strip(" \t")
            if len(mark) >= len(self._fence) and not mark.strip(self._fence[0]):
                self._fence = ""
                return []
        elif self._line_start and (fence := _FENCE.fullmatch(line)):
            self._fence = fence["ticks"] or fence["tildes"]
            language = (fence["info"] or fence["note"] or "").strip()
            return [("class:dim", language), ("", newline)] if language else []
        shown, _ = self._advance(line, ended=True)
        self._line_start, self._heading, self._previous = True, False, ""
        return [*shown, ("", newline)]

    def _advance(self, text: str, *, ended: bool) -> tuple[Fragments, str]:
        """Format the part of a line whose meaning is certain and return the rest."""
        if self._line_start:
            if not ended and (not text.strip(" \t" + self._fence[0]) if self._fence else _UNDECIDED.fullmatch(text)):
                return [], text
            self._line_start = False
            if self._fence:
                text = CODE_INDENT + text if text else ""
            elif heading := _HEADING.match(text):
                self._heading = True
                text = text[heading.end():]
        if self._fence:
            return [("", text)], ""
        return self._inline(text, ended)

    def _inline(self, text: str, ended: bool) -> tuple[Fragments, str]:
        plain = "class:bold" if self._heading else ""
        shown: Fragments = []
        done = position = 0
        while marker := _MARKER.search(text, position):
            start, position = marker.span()
            limit = start + SPAN_LIMIT
            if position == len(text) and not ended:
                break  # The marker itself may still grow.
            before = text[start - 1] if start else self._previous
            if marker[0][0] == "`":
                # Inline code is printed as written. It is matched only so that
                # a `**` inside it is not taken for bold.
                span = re.compile(rf"{marker[0]}[^`].*?(?<!`){marker[0]}(?!`)").match(text, start, limit)
            elif len(marker[0]) != 2 or before == "\\" or re.fullmatch("[0-9A-Za-z_]", before):
                continue  # Not bold: a list item, `2**3` or an escaped marker.
            else:
                span = _BOLD.match(text, start, limit)
            if span is None and (ended or len(text) >= limit or text[position].isspace() and marker[0] == "**"):
                continue
            if span is None or span.end() == len(text) and not ended:
                break
            position = span.end()
            if span.re is _BOLD:
                shown += [(plain, text[done:start]), ("class:bold", span[1])]
                done = position
        else:
            start = len(text)
        shown.append((plain, text[done:start]))
        if start:
            self._previous = text[start - 1]
        return [fragment for fragment in shown if fragment[1]], text[start:]
