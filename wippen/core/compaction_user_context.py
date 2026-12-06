"""Keep bounded user input and validate quotations against the session log."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from .context import _text_tokens

PIN_TOKENS = 4_096
CONSTRAINT_TOKENS = 1_024
CONSTRAINT_SOURCE_TOKENS = 2_048
CONSTRAINT_HEADING = "Constraints and requirements"
EXTRACTION = (
    "\nAdd a '## Constraints and requirements' section with explicit requirements from the "
    "separate excerpts of user input below. Put one exact quotation per line, as a Markdown "
    "bullet containing a JSON string. Leave the section empty when there are no quotations."
)


@dataclass(frozen=True)
class UserPins:
    kept: tuple[str, ...]
    excluded: tuple[str, ...]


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
            if isinstance(data.get("typed"), str):
                inputs[event["sequence"]] = data["typed"]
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
    """Prefer the newest request text and retain even a partial message at the budget edge."""
    kept = []
    remaining = tokens * 3
    for index in range(len(inputs) - 1, -1, -1):
        if remaining <= 0:
            return UserPins(tuple(kept), inputs[:index + 1])
        raw = inputs[index].encode("utf-8")
        excerpt = raw[:remaining].decode("utf-8", errors="ignore")
        if excerpt:
            kept.append(excerpt)
        if len(raw) > remaining:
            return UserPins(tuple(kept), inputs[:index] + (inputs[index][len(excerpt):],))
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


def validate_quotes(candidates: tuple[str, ...], inputs: tuple[str, ...], tokens: int) -> tuple[str, ...]:
    """Only authentically quoted fragments can enter the durable constraint list."""
    quotes = []
    for quote in dict.fromkeys(candidates):
        size = _text_tokens(quote) + 2
        if size <= tokens and any(quote in user_input for user_input in inputs):
            quotes.append(quote)
            tokens -= size
    return tuple(quotes)
