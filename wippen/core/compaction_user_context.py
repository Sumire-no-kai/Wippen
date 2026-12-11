"""Keep bounded user input and validate quotations against the session log."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from .context import _text_tokens

PIN_TOKENS = 4_096
FIRST_INPUT_TOKENS = 1_024
CONSTRAINT_TOKENS = 1_024
CONSTRAINT_SOURCE_TOKENS = 2_048
CONSTRAINT_HEADING = "Constraints and requirements"
EXTRACTION = (
    "\nAdd a '## Constraints and requirements' section with explicit requirements from the "
    "separate excerpts of user input below. Put one exact quotation per line, as a Markdown bullet "
    "containing a JSON string. Quote a whole sentence, paragraph, or standalone list item. "
    "When a list depends on surrounding text, quote the source input as a whole. "
    "Leave the section empty when there are no quotations."
)


# ASCII . ! ? end a sentence only before whitespace, so "3.12" or "setup.py"
# stay whole. Full-width forms end one directly, as no space follows them.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[\u3002\uff0e\uff01\uff1f])")
_LIST_MARKER = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class UserPins:
    kept: tuple[str, ...]
    excluded: tuple[str, ...]
    # Every input that is partly or wholly excluded, in full, for checking quotations.
    sources: tuple[str, ...] = ()


def recorded_events(path: Path, through_sequence: int | None = None) -> Iterator[dict]:
    """Read original events in order, up to an optional inclusive benchmark cut."""
    with path.open("rb") as stream:
        for line in islice(stream, through_sequence):
            yield json.loads(line)


def recorded_user_inputs(path: Path, through_sequence: int | None = None) -> tuple[str, ...]:
    """Take only submitted user text that the conversation kept, before any harness expansion.

    An input the model never got must not come back as a pinned request or a
    quotation source. These are the input boundaries `sessions._restore`
    replays: a withdrawn input, a REPL input interrupted and not kept (its
    `reply.finished` has neither an answer nor tokens), and an input still open
    when a later process resumed the session are rolled back. A durable media
    replacement during the input keeps it, as replay does. The input still open
    at the end of the read is the one being worked on, so it counts.

    Older REPLs offered withdrawn input as expanded text. Before 0.1.0b4,
    sending that draft unchanged logged it without `typed`, so
    such a resend takes the withdrawn input's own words, which a start record
    without `typed` does not have.
    """
    inputs = {}
    targets = {
        row["data"]["input_sequence"]
        for row in recorded_events(path, through_sequence)
        if row["event"] == "conversation.rewound"
    }
    before_input = {}
    sent = {}  # The expanded text each input recorded, to recognize a resent draft.
    draft = None  # (expanded text, own words) of a withdrawn input, until the next input.
    open_input = None
    replaced = False
    for event in recorded_events(path, through_sequence):
        name, data = event["event"], event["data"]
        if event["sequence"] in targets:
            before_input[event["sequence"]] = inputs.copy()
        if name == "conversation.rewound":
            inputs = before_input[data["input_sequence"]].copy()
            open_input, replaced, draft = None, False, None
        elif name == "session.started":
            if "parent_session_id" in data:
                return ()  # Child requests come from the parent model.
            # Without `typed`, an older one-shot log has only the expanded task,
            # which can be a custom command's template or referenced file
            # content. None of it may come back as the user's own words.
            sent[event["sequence"]] = data.get("task")
            if isinstance(data.get("typed"), str):
                inputs[event["sequence"]] = data["typed"]
        elif name == "inbox.delivered":
            # Only the local user's corrections can become verbatim user pins.
            inputs[event["sequence"]] = "\n".join(row["text"] for row in data["inbox"]
                                                 if row["kind"] == "steer")
            replaced = True
        elif name == "user.message":
            text = data["text"]
            if "typed" in data:
                inputs[event["sequence"]] = data["typed"]
            elif draft is not None and text == draft[0]:
                inputs[event["sequence"]] = draft[1]
            else:
                inputs[event["sequence"]] = text
            sent[event["sequence"]], draft = text, None
            open_input, replaced = event["sequence"], "inbox" in data
        elif name == "tool.result_replaced":
            replaced = True
        elif name in {"session.finished", "reply.finished"} and data.get("input_disposition") == "withdrawn":
            sequence = data["input_sequence"]
            draft = (sent.get(sequence), inputs.pop(sequence, None))
            open_input = None
        elif name in {"reply.finished", "session.resumed"}:
            rolled_back = name == "session.resumed" or data.get("answer") is None and data.get("tokens") is None
            if open_input is not None and rolled_back and not replaced:
                inputs.pop(open_input)
            open_input = None
        elif name in {"input.tool_progress_retained", "tool.batch_recovered"}:
            open_input = None
    return tuple(text for text in inputs.values() if text)


def select_user_pins(inputs: tuple[str, ...], tokens: int) -> UserPins:
    """Reserve a quarter for the first request when the newest inputs would displace it."""
    remaining = tokens * 3
    newest = newest_pins(inputs, remaining)
    if not newest.excluded:
        return newest
    original = inputs[0]
    allowance = min(FIRST_INPUT_TOKENS, tokens // 4) * 3
    first = original.encode("utf-8")[:allowance].decode("utf-8", errors="ignore")
    if not first or any(text.startswith(first) for text in newest.kept):
        return newest

    recent = newest_pins(inputs[1:], max(0, remaining - len(first.encode("utf-8")) - 2))
    omitted_first = (original[len(first):],) if len(first) < len(original) else ()
    original_source = (original,) if omitted_first else ()
    return UserPins((*recent.kept, first), omitted_first + recent.excluded, original_source + recent.sources)


def newest_pins(inputs: tuple[str, ...], remaining: int) -> UserPins:
    """Clip newest input to the byte budget while keeping excluded source text."""
    kept = []
    for index in range(len(inputs) - 1, -1, -1):
        if remaining <= 0:
            return UserPins(tuple(kept), inputs[:index + 1], inputs[:index + 1])
        raw = inputs[index].encode("utf-8")
        excerpt = raw[:remaining].decode("utf-8", errors="ignore")
        if excerpt:
            kept.append(excerpt)
        if len(raw) > remaining:
            return UserPins(tuple(kept), inputs[:index] + (inputs[index][len(excerpt):],), inputs[:index + 1])
        remaining -= len(raw) + 2  # Budget for separating the excerpts.
    return UserPins(tuple(kept), ())


def split_constraint_section(summary: str) -> tuple[str, tuple[str, ...]]:
    """Discard the designated section from the summary and read only exact-quote candidates."""
    other_lines = []
    quotes = []
    in_section = False
    for line in summary.splitlines(keepends=True):
        stripped = line.strip()
        heading = stripped.lstrip("#").strip().rstrip(":")
        if heading == CONSTRAINT_HEADING:
            in_section = True
            continue
        if stripped.startswith("#"):
            in_section = False
        if not in_section:
            other_lines.append(line)
        elif stripped.startswith("- "):
            try:
                quote = json.loads(stripped[2:])
            except ValueError:
                continue
            if isinstance(quote, str) and quote.strip():
                quotes.append(quote)
    return "".join(other_lines).strip(), tuple(quotes)


def is_whole_statement(quote: str, text: str) -> bool:
    """Accept a complete statement without separating a list from its context."""

    wanted = " ".join(quote.split())
    if not wanted:
        return False
    if wanted == " ".join(text.split()):
        return True

    lines = text.strip("\r\n").splitlines()
    first_list = next((index for index, line in enumerate(lines) if _LIST_MARKER.match(line)), len(lines))
    prose = "\n".join(lines[:first_list])
    for paragraph in (*re.split(r"\n[^\S\n]*\n", prose), *_paragraphs_after_list(lines[first_list:])):
        unit = " ".join(paragraph.split())
        if wanted == unit or wanted in _SENTENCE_END.split(unit):
            return True
    # A list introduced by prose can depend on its meaning. Retain it only
    # together with the source input, rather than guessing from the wording.
    return not prose.strip() and first_list < len(lines) and any(
        wanted in (item, _LIST_MARKER.sub("", item, count=1))
        for item in _standalone_list_items(lines[first_list:])
    )


def _paragraphs_after_list(lines: list[str]) -> Iterator[str]:
    """Yield prose that follows a list, so its own sentences stay quotable.

    A paragraph starts after a blank line at or left of the list's margin.
    Deeper text continues a list item, and a line directly below an item
    without a blank line is a lazy continuation of that item.
    """
    if not lines:
        return
    first_line = lines[0].expandtabs()
    margin = len(first_line) - len(first_line.lstrip())
    paragraph: list[str] = []
    blank = False
    for line in lines:
        if not line.strip() or _LIST_MARKER.match(line):
            if paragraph:
                yield "\n".join(paragraph)
            paragraph = []
            blank = not line.strip()
            continue
        expanded = line.expandtabs()
        if paragraph or (blank and len(expanded) - len(expanded.lstrip()) <= margin):
            paragraph.append(line)
        blank = False
    if paragraph:
        yield "\n".join(paragraph)


def _standalone_list_items(lines: list[str]) -> tuple[str, ...]:
    """Keep subordinate list items with their enclosing top-level item."""
    first_line = lines[0].expandtabs()
    margin = len(first_line) - len(first_line.lstrip())
    items: list[list[str]] = []
    blank = False
    for line in lines:
        if not line.strip():
            blank = True
            continue
        expanded = line.expandtabs()
        depth = len(expanded) - len(expanded.lstrip())
        if depth <= margin and _LIST_MARKER.match(line):
            items.append([])
        elif blank and depth <= margin:
            return ()  # A following paragraph can qualify the list too.
        items[-1].append(line)
        blank = False
    return tuple(" ".join(" ".join(item).split()) for item in items)


def validate_quotes(candidates: tuple[str, ...], inputs: tuple[str, ...], tokens: int) -> tuple[str, ...]:
    """Only authentically quoted statements can enter the durable constraint list."""
    quotes = []
    for quote in dict.fromkeys(candidates):
        size = _text_tokens(quote) + 2
        if size <= tokens and any(is_whole_statement(quote, user_input) for user_input in inputs):
            quotes.append(quote)
            tokens -= size
    return tuple(quotes)
