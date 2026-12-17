"""Select a session by number or filter a snapshot using terminal key bindings."""

import sys
from datetime import datetime

from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.utils import get_cwidth

from ..core.session_lifecycle import LifecycleError, archive, archived_sessions, session_path
from ..core.session_visibility import is_hidden, shorten
from ..core.sessions import ResumeError, SessionSummary, archived_summary, find_session, list_sessions, restore
from .display import STYLE


def terminal_input(source) -> bool:
    return source is None and bool(sys.stdin and sys.stdin.isatty())


def preview(row: SessionSummary, started: dict) -> str:
    """Replay only on demand so abandoned and withdrawn exchanges stay out."""
    try:
        exchanges = restore(row.path, started).exchanges
    except (OSError, ResumeError):
        return "Cannot preview this session."
    if not exchanges:
        return "No exchange yet."
    user, reply = exchanges[-1]
    return f"You: {shorten(user, 160)}\nReply: {shorten(reply, 240) or '(no reply)'}"


def _fold(text, width):
    """Split by terminal columns, where a wide character takes two."""
    line = ""
    for char in text:
        if get_cwidth(line + char) > width:
            yield line
            line = ""
        line += char
    yield line


def _column(text, width):
    text = shorten(text, width)
    if get_cwidth(text) > width:
        text = next(_fold(text, width - 1)) + "…"
    return text + " " * (width - get_cwidth(text))


def row_text(row, now, number, width=40):
    start = f"{_age(row.updated, now):<10}  {_column(row.label, width)}"
    if row.unavailable is not None:
        return [("class:dim", f"     ·  {start}  · {shorten(row.unavailable, 100)}")]
    details = [f"{row.inputs} message" + ("" if row.inputs == 1 else "s"), row.cost.display()]
    if row.git_branch is not None:
        details.append(shorten(row.git_branch))
    if row.forked_from:
        details.append(f"branch of {shorten(row.forked_from[:8])}")
    line = [("", f"    {number:>2}  {start}"), ("class:dim", "  · " + " · ".join(details))]
    if row.interrupted:
        line += [("class:dim", " · "), ("class:accent", "interrupted")]
    return line


class Picker:
    def __init__(self, rows):
        self.rows = rows
        self.now = datetime.now().astimezone()
        self.filter("")

    def filter(self, text):
        self.detail = ""
        self.index = 0
        query = text.strip().casefold()
        self.accept = bool(query)
        numeric = query.isdecimal()
        term = "" if numeric else query.removeprefix("/")
        self.matches = [r for r in self.rows if not term or any(
            term in value.casefold() for value in (r.name, r.title, r.git_branch) if value)]
        self.available = [r for r in self.matches if not r.unavailable]
        if numeric:
            self.index = int(query) - 1 if len(query) <= 9 else -1

    def selected(self):
        return self.available[self.index] if 0 <= self.index < len(self.available) else None

    def lines(self, columns=sys.maxsize):
        # Count compatible sessions separately so unavailable rows never crowd them out.
        start = self.index // 10 * 10 if self.selected() else 0
        number = dim = 0
        page = []
        for row in self.matches:
            if row.unavailable:
                if number < start or dim == 10:
                    continue
                dim += 1
            else:
                number += 1
                if number <= start:
                    continue
            page.append((row, number))
            if number == start + 10:
                break
        # Selectable rows share one label width, so their details line up.
        shared = self.label_width([item for item in page if not item[0].unavailable], columns)
        for row, number in page:
            width = self.label_width([(row, number)], columns) if row.unavailable else shared
            yield row, row_text(row, self.now, number, width)

    def label_width(self, page, columns):
        """The label gives way on a narrow terminal, so the rest of a row still fits after the marker."""
        others = max((sum(get_cwidth(text) for _, text in row_text(row, self.now, number, 1)) - 1
                      for row, number in page), default=0)
        return min(40, max(10, columns - 2 - others))

    def screen(self, view, cancel, columns):
        """The prompt, which cuts a line that does not fit the terminal."""
        result = FormattedText([("class:dim", f"{view} · ↑↓ move · Ctrl+P preview · Ctrl+G switch archive view\n")])
        chosen = self.selected()
        if self.detail and chosen is not None:
            # A preview replaces the list, so a short terminal has room for it.
            row = "".join(text for _, text in row_text(chosen, self.now, self.index + 1)).strip()
            for text in (row, *self.detail.splitlines()):
                result.extend(("", f"  {line}\n") for line in _fold(text, max(20, columns - 3)))
        else:
            # On a short terminal, the list scrolls to the marked row.
            for row, line in self.lines(columns):
                marker = ("class:accent [SetCursorPosition]", "› ") if row is chosen else ("", "  ")
                result.extend([marker, *line, ("", "\n")])
            if self.detail:
                result.append(("", self.detail + "\n"))
        if not self.available:
            result.append(("class:dim", "No matching sessions available.\n"))
        result.append(("", f"Filter or number ({cancel}): "))
        return result


def pick(repl, cancel, exclude):
    directory, started = repl.settings.log_dir, repl.settings.started
    rows = list_sessions(directory, started, exclude=exclude, other_routes=True)
    menu = Picker(rows)
    interactive = terminal_input(repl._input)
    if interactive and not rows and not (directory / ".archived").is_dir():
        repl.display.notice("No earlier sessions in this directory.")
        return None
    archived = False
    bindings = KeyBindings()

    @bindings.add("up")
    @bindings.add("down")
    def move(event):
        if menu.available:
            step = 1 if event.key_sequence[0].key == "down" else -1
            menu.index = (menu.index + step) % len(menu.available)
            menu.detail = ""
            menu.accept = True

    @bindings.add("c-p")
    def show(event):
        row = menu.selected()
        if row is not None:
            menu.detail = "" if menu.detail else preview(row, started)

    @bindings.add("c-g")
    def toggle(event):
        nonlocal archived, menu
        archived = not archived
        if archived:
            try:
                hidden = [item for path in archived_sessions(directory)
                          if (item := archived_summary(path, started, exclude)) is not None]
            except OSError:
                menu = Picker([])
                menu.detail = "Could not list archived sessions."
            else:
                menu = Picker(hidden)
        else:
            menu = Picker(rows)
        event.current_buffer.reset()

    def prompt():
        view = "Archived · Enter restores and resumes" if archived else "Sessions"
        return menu.screen(view, cancel, session.output.get_size().columns)

    if not interactive:
        if not rows:
            repl.display.notice("No earlier sessions in this directory.")
            return None
        for _, line in menu.lines():
            repl.display.line(line)
        if not menu.available:
            repl.display.notice("None of these can continue with the current provider and model.")
            return None
    session = PromptSession(input=repl._input, output=repl._output, key_bindings=bindings if interactive else None)
    if interactive:
        session.default_buffer.on_text_changed += lambda buffer: menu.filter(buffer.text)
    try:
        answer = session.prompt(prompt if interactive else f"    number to resume ({cancel}): ",
                                style=STYLE, include_default_pygments_style=False).strip()
    except (KeyboardInterrupt, EOFError):
        return None
    if not interactive:
        if not answer:
            return None
        if not answer.isdecimal() or len(answer) > 3 or not 1 <= int(answer) <= min(10, len(menu.available)):
            repl.display.error("No session with that number.")
            return None
        return menu.available[int(answer) - 1]
    chosen = menu.selected()
    if not menu.accept or chosen is None:
        return None
    if archived:
        try:
            archive(session_path(directory, chosen.session_id), restore=True)
        except (LifecycleError, OSError) as exc:
            raise ResumeError(f"Could not restore that session. {exc}") from exc
        return find_session(directory, started, chosen.session_id, exclude=exclude)
    if is_hidden(chosen.path, chosen.session_id):
        raise ResumeError("That session is no longer available.")
    return chosen


def _age(when: datetime, now: datetime) -> str:
    """How long ago, coarse enough to scan. After a week, the date."""
    seconds = (now - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 7 * 86400:
        return f"{int(seconds // 86400)} d ago"
    return f"{when:%Y-%m-%d}"
