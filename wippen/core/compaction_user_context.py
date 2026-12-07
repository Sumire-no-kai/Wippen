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
    "separate excerpts of user input below. Put one exact quotation of a whole sentence or line "
    "per line, as a Markdown bullet containing a JSON string. Leave the section empty when there "
    "are no quotations."
)


# Old one-shot logs predate typed text. Their inline reference renderer
# appends labeled blocks after a blank line.
_LEGACY_REFERENCE = re.compile(r'\n\nReferenced (?:file|directory|path) "')

# ASCII . ! ? end a sentence only before whitespace, so "3.12" or "setup.py"
# stay whole. Full-width forms end one directly, as no space follows them.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[\u3002\uff0e\uff01\uff1f])")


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
    """
    inputs = {}
    open_input = None
    replaced = False
    for event in recorded_events(path, through_sequence):
        name, data = event["event"], event["data"]
        if name == "session.started":
            if "parent_session_id" in data:
                return ()  # Child requests come from the parent model.
            typed = data.get("typed", data.get("task"))
            if isinstance(typed, str):
                inputs[event["sequence"]] = (_LEGACY_REFERENCE.split(typed, maxsplit=1)[0]
                                               if "typed" not in data else typed)
        elif name == "user.message":
            inputs[event["sequence"]] = data.get("typed", data["text"])
            open_input, replaced = event["sequence"], False
        elif name == "tool.result_replaced":
            replaced = True
        elif name in {"session.finished", "reply.finished"} and data.get("input_disposition") == "withdrawn":
            inputs.pop(data["input_sequence"], None)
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
    """Accept a quotation only as a whole line or a whole sentence of the user's text.

    A substring check would let a summary cut "Never touch migrations/." down to
    "touch migrations/." and carry the reversed meaning as a requirement. Lines
    and sentences are compared with whitespace runs collapsed, because a summary
    reflows text and a sentence can be wrapped across lines.
    """
    wanted = " ".join(quote.split())
    if not wanted:
        return False
    lines = text.splitlines()
    units = (*lines, *(part for unit in (*lines, " ".join(text.split())) for part in _SENTENCE_END.split(unit)))
    return any(" ".join(unit.split()) == wanted for unit in units)


def validate_quotes(candidates: tuple[str, ...], inputs: tuple[str, ...], tokens: int) -> tuple[str, ...]:
    """Only authentically quoted statements can enter the durable constraint list."""
    quotes = []
    for quote in dict.fromkeys(candidates):
        size = _text_tokens(quote) + 2
        if size <= tokens and any(is_whole_statement(quote, user_input) for user_input in inputs):
            quotes.append(quote)
            tokens -= size
    return tuple(quotes)
