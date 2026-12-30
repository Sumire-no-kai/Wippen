"""Terminal output of the interactive session.

The display is built only from the events the loop logs and the streamed
text, so another renderer could replace it without touching the core.
"""

import json
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass

from prompt_toolkit import print_formatted_text
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.output import Output
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.renderer import print_formatted_text as print_now
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from .interaction import ApprovalRequest
from .markdown import Fragments, ReplyMarkdown

# Brand colours map to the standard ANSI names (docs/brand/README.md), so the
# user's terminal theme decides the exact shades. Anything the user needs to
# read uses the default foreground: bright black is often close to the
# background, so it is kept for rules, hints, placeholders and separators.
# prompt_toolkit's own menu and toolbar styles use fixed RGB greys, so every
# class it draws is reset to the terminal's colours here.
STYLE = Style.from_dict({
    "dim": "ansibrightblack",
    "ok": "ansigreen",
    "bad": "ansired",
    "accent": "ansiyellow",
    "bold": "bold",
    # prompt_toolkit gives this class to a prompt once its input is submitted.
    "accepted": "bold",
    "prompt": "ansibrightblack",
    "placeholder": "ansibrightblack",
    "bottom-toolbar": "noreverse bg:default fg:default",
    "completion-menu": "bg:default fg:default",
    "completion-menu.completion": "bg:default fg:default",
    "completion-menu.completion.current": "noreverse bg:default ansiyellow bold",
    "completion-menu.meta.completion": "bg:default fg:default",
    "completion-menu.meta.completion.current": "noreverse bg:default ansiyellow",
    "completion-menu.multi-column-meta": "bg:default fg:default",
    "scrollbar.background": "bg:default",
    "scrollbar.button": "bg:default",
    "scrollbar.arrow": "bg:default",
    "dialog": "bg:default fg:default",
    "dialog.body": "bg:default fg:default",
    "dialog.body text-area": "bg:default fg:default",
    "dialog frame.label": "bg:default fg:default bold",
    "dialog shadow": "bg:default",
    "dialog.body shadow": "bg:default",
    "button.focused": "bg:default fg:default reverse bold",
})

# The piano-keys W. Only the pressed middle key uses the accent colour.
LOGO = (
    "██ ██ ██ ██ ██",
    "██ ██ ██ ██ ██",
    "   ██ ██ ██   ",
    "   ██    ██   ",
    "   ██    ██   ",
)
INDENT = "    "

_STOP_NOTES = {
    "max_turns": "stopped at the turn limit",
    "token_budget": "stopped at the token budget",
    "cost_limit": "stopped at the cost limit",
    "repeated_tool_failure": "stopped after repeated tool failures",
    "cancelled": "stopped with ctrl+c",
    "refusal": "the model declined",
    "max_tokens": "the reply reached the output limit",
    "incomplete": "the reply is incomplete",
    "context_limit": "the context window is full",
    "context_count_error": "the input could not be counted",
    "compaction_error": "compaction failed",
    "usage_unavailable": "the provider did not report usage, so tools were not run",
    "error": "the model call failed",
}
_FAILURES = {"context_limit", "context_count_error", "compaction_error", "usage_unavailable", "error"}


@dataclass(frozen=True)
class BannerInfo:
    """The facts shown beside the logo when a session starts."""

    version: str | None
    model: str
    protocol: str
    workdir: str
    instructions: str
    session: str
    rules: str | None = None
    newer_version: str | None = None


@dataclass
class ReplyTiming:
    """The four timings of every turn in one reply, added up, with the wait for the user kept apart."""

    total_ns: int = 0
    model_ns: int = 0
    tool_ns: int = 0
    context_ns: int = 0
    harness_ns: int = 0
    approval_ns: int = 0

    def add(self, turn: dict) -> None:
        """Add one `turn.finished` record."""
        self.total_ns += turn["total_ns"]
        self.model_ns += turn["model_ns"]
        self.tool_ns += turn["tool_ns"]
        self.context_ns += turn["context_ns"]
        self.harness_ns += turn["harness_ns"]
        # Logs written before approval waits were split out have no such field.
        self.approval_ns += turn.get("approval_ns", 0)

    def describe(self) -> str:
        """Seconds in the order the log defines: model, tools, context API, local harness.

        The total is the sum of those four. Time spent waiting for the user,
        at approval prompts and `ask_user` questions alike, is not part of it
        and follows on its own, only when there was any.
        """
        return (
            f"{self.total_ns / 1e9:.1f} s · model {self.model_ns / 1e9:.1f} · tools {self.tool_ns / 1e9:.1f}"
            f" · context {self.context_ns / 1e9:.1f} · harness {self.harness_ns / 1e9:.1f}"
            + (f" · waiting for you {self.approval_ns / 1e9:.1f} s" if self.approval_ns else "")
        )


class TerminalDisplay:
    """Prints a session into the terminal's own scrollback."""

    def __init__(self, output: Output):
        """Write to `output`; a test passes a plain-text output."""
        self.output = output
        # Plain output cannot show bold text, so a reply stays as it was written.
        self._formats = not isinstance(output, PlainTextOutput)
        self._markdown = ReplyMarkdown()
        self._at_line_start = True
        # Line ends of the reply, printed only once more text follows them.
        self._line_ends = 0
        # What was printed last, "text" or "tools". An empty line separates them.
        self._block = ""
        self._open_step = False
        # Clears the editor drawn below the output for a print, while there is one.
        self._cleared: Callable[[], AbstractContextManager] | None = None
        # The line still being written, while the editor shows it.
        self._open_line: Fragments = []
        self._step = 0
        # The line of each step without a result, and the call whose line was printed last.
        self._step_lines: dict[str, Fragments] = {}
        self._shown_step: str | None = None
        self._names: dict[str, str] = {}

    def line(self, fragments: Iterable[tuple[str, str]] = ()) -> None:
        """Print one complete line after ending any partial one."""
        self._close()
        self._write(list(fragments), end="\n")

    def notice(self, text: str) -> None:
        """Print an indented line of information."""
        self.line([("", INDENT + text)])

    def step_notice(self, text: str) -> None:
        """Print a notice from a running tool above its step, which still waits for the result."""
        with self.above_open_line():
            self.notice(text)

    def hint(self, text: str) -> None:
        """Print an indented hint about keys or commands."""
        self.line([("class:dim", INDENT + text)])

    def error(self, text: str) -> None:
        """Print an indented failure."""
        self.line([("", INDENT), ("class:bad", "✗ "), ("", text)])

    def banner(self, info: BannerInfo, columns: int) -> None:
        """Print the logo with the session's basic facts beside it, or below it on a narrow terminal."""
        name = [("class:bold", "wippen")] + ([("class:dim", f" {info.version}")] if info.version else [])
        beside = columns >= 72
        logo_width = max(map(get_cwidth, LOGO))
        room = columns - 2 - (logo_width + 4 if beside else 0)
        details = [
            name,
            [("", _fit_end(f"{info.model} · {info.protocol}", room))],
            [("", _fit_start(info.workdir, room))],
            [("", _fit_end(info.instructions, room))],
            [("", f"session {info.session}"), ("class:dim", " · /usage shows the log")],
        ]
        self.line()
        for row, detail in zip(LOGO, details):
            self.line([("", "  "), *_logo_row(row), *([("", " " * (4 + logo_width - get_cwidth(row))), *detail] if beside else [])])
        if not beside:
            self.line()
            for detail in details:
                self.line([("", "  "), *detail])
        self.line()
        if info.rules is not None:
            self.line([("", "  " + info.rules)])
        if info.newer_version is not None:
            self.line([("", f"  wippen {info.newer_version} is available"), ("class:dim", " · quit and run wippen update")])
        self.line([("class:dim", "  /help lists commands · ctrl+c stops a turn · ctrl+c twice or /exit quits")])
        self.line()

    def recap(self, session_id: str, exchanges: tuple[tuple[str, str], ...]) -> None:
        """Remind the user where a resumed session left off: its last two exchanges."""
        count = f"{len(exchanges)} earlier message" + ("" if len(exchanges) == 1 else "s")
        self.notice(f"resumed session {session_id[:8]} · {count}")
        for user, reply in exchanges[-2:]:
            self.line()
            self.line([("class:dim", " ›  "), ("class:bold", _head(user))])
            lines = reply.splitlines()
            self._start_reply()
            self.text("\n".join(lines[:4]))
            self._finish_text()
            if len(lines) > 4:
                self.hint("…")
        self.line()

    def begin_reply(self) -> None:
        """Separate a reply from the input above it."""
        self.line()
        self._start_reply()

    def _start_reply(self) -> None:
        self._markdown = ReplyMarkdown()
        self._block, self._line_ends = "", 0

    def text(self, chunk: str) -> None:
        """Stream model text, as far as its Markdown is certain."""
        self._print_text(self._markdown.feed(chunk) if self._formats else [("", chunk)])

    def _finish_text(self, *, interrupted: bool = False) -> None:
        """Print what the formatter still holds back once a message is over."""
        held = self._markdown.finish() if self._formats else []
        self._markdown = ReplyMarkdown()
        if interrupted and not self._at_line_start and any(text for _, text in held):
            # The terminal may have echoed ^C after the text.
            self._line_ends += 1
        self._print_text(held)

    def _print_text(self, fragments: Fragments) -> None:
        """Print reply text, indenting each new line and dropping empty lines around it."""
        shown: Fragments = []
        for style, text in fragments:
            for index, piece in enumerate(text.split("\n")):
                self._line_ends += bool(index)
                if not piece:
                    continue
                if self._block != "text":
                    self._separate("text")
                if self._line_ends:
                    shown.append(("", "\n" * self._line_ends))
                    self._line_ends, self._at_line_start = 0, True
                if self._at_line_start:
                    shown.append(("", INDENT))
                    self._at_line_start = False
                shown.append((style, piece))
        if shown:
            self._write(shown)

    def _separate(self, block: str) -> None:
        """Leave one empty line between the reply's text and its tool steps."""
        self._close()
        if self._block and self._block != block:
            self.line()
        self._block, self._line_ends = block, 0

    def event(self, name: str, data: dict) -> None:
        """Show what a logged event means for the user."""
        if name == "model.finished":
            self._finish_text(interrupted=data.get("normalized_stop_reason") == "cancelled")
            message = data.get("message")
            for call in (message or {}).get("calls", ()):
                self._names[call["id"]] = call["name"]
            if message is None and data.get("normalized_stop_reason") != "cancelled":
                self.error(f"model call failed: {data.get('error')}")
        elif name == "tool.started":
            self._step += 1
            self._names[data["call_id"]] = data["name"]
            self._step_lines[data["call_id"]] = [
                ("class:dim", f"↺ {self._step} "), ("", f"● {data['name']}  "),
                ("", _describe_arguments(data.get("arguments"))),
            ]
            # Calls that ran in parallel are logged once all have ended. Each
            # further line waits for its result, which follows at once.
            if not self._open_step:
                self._show_step(data["call_id"])
        elif name == "tool.finished":
            self._tool_finished(data)
        elif name == "context.compacted":
            if data.get("status") == "ok":
                before, after = data.get("input_tokens_before"), data.get("input_tokens_after")
                if before is not None and after is not None:
                    self.notice(f"─ context compacted: {before:,} → {after:,} tokens")
                else:
                    self.notice("─ context compacted")
            else:
                self.error(f"compaction failed ({data.get('status')})")
        elif name == "context.checked" and data.get("status") not in ("ok", "unavailable"):
            detail = data.get("error") or f"{data.get('input_tokens')} of {data.get('allowed_input_tokens')} tokens"
            self.error(f"context check: {data.get('status')}, {detail}")

    def reply_end(self, stop_reason: str, tokens: int, timing: ReplyTiming) -> None:
        """Close a reply with its timings, token use and why it stopped."""
        if stop_reason == "cancelled":
            self.after_interrupt()
        summary = [("class:dim", f"{INDENT}─ {timing.describe()} · {_tokens(tokens)}")]
        note = _STOP_NOTES.get(stop_reason)
        if note is None:
            self.line(summary)
        elif stop_reason in _FAILURES:
            self.line([*summary, ("", " · "), ("class:bad", "✗ "), ("", note)])
        else:
            self.line([*summary, ("", f" · {note}")])
        self.line()

    def after_interrupt(self) -> None:
        """Start a new line, since the terminal may have echoed ^C after the output."""
        self._at_line_start = False
        self._finish_text(interrupted=True)

    def approval(self, request: ApprovalRequest) -> None:
        """Show what a tool is about to do. The accent marks the only thing waiting for the user."""
        self._separate("tools")
        self.line([("", INDENT), ("class:accent", "? "), ("class:bold", request.title)])
        self.line([("", f"{INDENT}  {request.subject}")])
        self.line([("", f"{INDENT}  {request.effect}")])

    def _tool_finished(self, data: dict) -> None:
        """Finish the step line, or say that a call was not run."""
        text = data.get("text") or ""
        if data.get("status") == "skipped":
            name = self._names.get(data.get("call_id"), "tool")
            self._separate("tools")
            self.notice(f"· {name} not run: {text}")
            return
        if data.get("is_error"):
            result = [("class:bad", "✗ "), ("", _first_line(text))]
        else:
            result = [("class:ok", "✓ "), ("", f"{_size(text)} · {_duration(data.get('elapsed_ns'))}")]
        call_id = data.get("call_id")
        if self._shown_step != call_id:
            self._show_step(call_id)
        elif not self._open_step:
            # A question or a notice ended the line.
            self._close()
            self._write([("", INDENT)])
        self._step_lines.pop(call_id, None)
        self._write([("", "  "), *result], end="\n")
        self._open_step = False
        self._at_line_start = True

    def _show_step(self, call_id: str | None) -> None:
        """Print a step's line and leave it open for the result."""
        self._separate("tools")
        self._write(self._step_lines.get(call_id, [("", INDENT)]))
        self._shown_step = call_id
        self._open_step, self._at_line_start = True, False

    def _close(self) -> None:
        """End a partial line before printing something else."""
        if self._open_step or not self._at_line_start:
            self._write([], end="\n")
            self._line_ends = max(0, self._line_ends - 1)
        self._open_step = False
        self._at_line_start = True

    @contextmanager
    def above_editor(self, cleared: Callable[[], AbstractContextManager]) -> Iterator[None]:
        """Print above an editor, which shows `open_line` itself.

        An editor redraws from the start of its row. Printed there, a line that
        is still being written would be erased with it. So only whole lines are
        printed, each while `cleared` keeps the editor off the screen.
        """
        self._close()
        self._cleared = cleared
        try:
            yield
        finally:
            self._cleared = None
            if self._open_line:
                self._write([])

    @contextmanager
    def above_open_line(self) -> Iterator[None]:
        """Print whole lines above the line an editor shows, so what the user does there never cuts it."""
        if not self._open_line or self._line_ends:
            # No line is open, or its end has arrived and only waits for more text.
            yield
            return
        kept = self._open_line, self._at_line_start, self._open_step
        self._open_line, self._at_line_start, self._open_step = [], True, False
        try:
            yield
        finally:
            self._open_line, self._at_line_start, self._open_step = kept

    def open_line(self, columns: int, rows: int) -> Fragments:
        """The line still being written, wrapped to the terminal and cut to its last rows."""
        # Only a single-cell prefix can be skipped without changing where later rows wrap.
        columns = max(1, columns)
        skipped = 0
        if all(text.isascii() for _, text in self._open_line):
            skipped = max(0, sum(len(text) for _, text in self._open_line) // columns - rows) * columns
        wrapped: deque[Fragments] = deque([[]], maxlen=rows)
        width = 0
        for style, text in self._open_line:
            for char in text[skipped:]:
                width += get_cwidth(char)
                if width > columns:
                    wrapped.append([])
                    width = get_cwidth(char)
                wrapped[-1].append((style, char))
            skipped = max(0, skipped - len(text))
        return [fragment for row in wrapped for fragment in (*row, ("", "\n"))] if self._open_line else []

    def _write(self, fragments: Fragments, *, end: str = "") -> None:
        fragments = [*self._open_line, *fragments, ("", end)]
        if self._cleared is None:
            print_formatted_text(
                FormattedText(fragments), end="", style=STYLE, output=self.output,
                include_default_pygments_style=False,
            )
            self.output.flush()
            self._open_line = []
            return
        fragments, pending = _split_last_line(fragments)
        if fragments:
            # While an application runs, the function above prints later. The
            # editor would be redrawn before that without the finished line.
            with self._cleared():
                print_now(self.output, FormattedText(fragments), STYLE)
        self._open_line = pending


def _split_last_line(fragments: Fragments) -> tuple[Fragments, Fragments]:
    """Separate whole lines from the start of the next one."""
    whole: Fragments = []
    last: Fragments = []
    for style, text in fragments:
        head, newline, tail = text.rpartition("\n")
        if newline:
            whole += [*last, (style, head + newline)]
            last = []
        if tail and last and last[-1][0] == style:
            last[-1] = (style, last[-1][1] + tail)
        elif tail:
            last.append((style, tail))
    return whole, last


def _logo_row(row: str) -> Fragments:
    """Colour the third key, the one being pressed, with the accent."""
    middle = row[6:8]
    return [("", row[:6]), ("class:accent" if middle.strip() else "", middle), ("", row[8:])]


def _fit_end(text: str, width: int) -> str:
    """Cut the end of a line that does not fit."""
    if get_cwidth(text) <= width:
        return text
    room = width - get_cwidth("…")
    if room < 0:
        return ""
    for end, char in enumerate(text):
        room -= get_cwidth(char)
        if room < 0:
            return text[:end] + "…"
    return text


def _fit_start(text: str, width: int) -> str:
    """Cut the start of a path that does not fit, keeping the directory name."""
    return _fit_end(text[::-1], width)[::-1]


def _describe_arguments(arguments: object) -> str:
    """Show a command or a path as is and anything else as compact JSON, cut to one line."""
    if isinstance(arguments, dict) and isinstance(arguments.get("command"), str):
        command = arguments["command"].strip().splitlines()[0] if arguments["command"].strip() else ""
        return command if len(command) <= 60 else command[:59] + "…"
    if isinstance(arguments, dict) and isinstance(arguments.get("path"), str):
        offset = arguments.get("offset")
        return arguments["path"] + (f" from character {offset}" if offset else "")
    text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= 60 else text[:59] + "…"


def _head(text: str) -> str:
    """The first line of a message, marked when more follows."""
    lines = text.strip().splitlines()
    return (lines[0] + (" …" if len(lines) > 1 else "")) if lines else ""


def _first_line(text: str) -> str:
    """The first line of an error message."""
    return text.strip().splitlines()[0] if text.strip() else "error"


def _size(text: str) -> str:
    """Count result lines the way an editor would."""
    lines = len(text.splitlines())
    return f"{lines} line" if lines == 1 else f"{lines} lines"


def _duration(elapsed_ns: object) -> str:
    """Milliseconds below a second, seconds above."""
    if not isinstance(elapsed_ns, int):
        return "?"
    return f"{elapsed_ns / 1e6:.1f} ms" if elapsed_ns < 1_000_000_000 else f"{elapsed_ns / 1e9:.1f} s"


def _tokens(count: int) -> str:
    return f"{count} tok" if count < 1000 else f"{count / 1000:.1f}k tok"
