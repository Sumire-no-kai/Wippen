"""Search text that belongs to the calling session's event log."""

from bisect import bisect_left
from collections import deque
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
from unicodedata import normalize

from ..core.saved_outputs import OutputStore, SavedOutput
from ..core.tool_registry import ToolDefinition, ToolError
from .workspace import TEXT_LIMIT

EXCERPT = 300
# An archive line is matched together with the lines before it that a
# multiline query can span, so the cost grows with the query's lines.
QUERY_CHARACTERS = 1_000
QUERY_LINES = 20


def fold(text: str) -> str:
    """Apply the same literal, script-independent transform to queries and records."""
    return normalize("NFKC", text).casefold()


def matching_excerpt(text: str, query: str) -> tuple[int, str] | None:
    """Return an original-text excerpt so the model can see the exact spelling."""
    index = fold(text).find(query)
    if index < 0:
        return None
    # Prefix lengths map a case-fold expansion back to the original text.
    # Surrounding context also keeps any combining characters with the hit.
    position = bisect_left(range(len(text) + 1), index, key=lambda end: len(fold(text[:end])))
    start = max(0, position - EXCERPT // 3)
    end = min(len(text), position + max(EXCERPT, len(query) + 2))
    return start, ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def record_text(record: dict, *, tool_output: bool = True) -> str:
    """Select textual projections and avoid exposing raw provider state or arguments."""
    name, data = record["event"], record["data"]
    if name == "session.started":
        return data.get("typed", data.get("task")) or ""
    if name in ("inbox.delivered", "user.message") and "inbox" in data:
        return "\n".join(f'{item["sequence"]} {item["kind"]} from {item["sender"]}: {item["text"]}'
                         for item in data["inbox"])
    if name == "user.message":
        return data.get("typed", data["text"])
    if name == "model.finished":
        message = data.get("message") or {}
        return message.get("text", "") or data.get("partial_text") or ""
    if name == "tool.finished" and tool_output:
        return data["text"]
    if name == "tool.result_replaced" and tool_output:
        return data["result"]["text"]
    if name == "context.compacted" and (window := data.get("window")) is not None:
        texts = [message["text"] for message in window["messages"]
                 if message.get("kind") == "compaction_resume"]
        checkpoint = window.get("checkpoint") or {}
        texts.extend(item["content"] for item in checkpoint.get("items", ())
                     if item.get("type") == "compaction" and isinstance(item.get("content"), str))
        return "\n\n".join(texts)
    return ""


def log_records(path: Path) -> Iterator[dict]:
    """Read complete records while the owning writer may append new ones."""
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            yield json.loads(line)


def archived_excerpt(store: OutputStore, output: SavedOutput, query: str) -> tuple[int, str] | None:
    """Match one archive at a time and keep enough prior lines for multiline queries."""
    previous = deque(maxlen=query.count("\n"))
    offset = 0
    hit = None
    for line in store.output_lines(output):
        if hit is None:
            data = b"".join(previous) + line if previous else line
            decoded = data.decode("utf-8", errors="surrogateescape")
            if excerpt := matching_excerpt(decoded, query):
                start, text = excerpt
                hit = (offset + len(line) - len(data) + len(decoded[:start].encode("utf-8", "surrogateescape")),
                       text.encode("utf-8", "surrogateescape").decode("utf-8", "replace"))
            previous.append(line)
        offset += len(line)
    return hit


class Hits:
    def __init__(self):
        self.lines = []
        self.size = 0
        self.omitted = 0

    def add(self, reference: str, text: str) -> None:
        self.add_line(f"{reference}\n{text}\n\n")

    def add_line(self, line: str) -> None:
        size = len(line.encode("utf-8"))
        if self.size + size > TEXT_LIMIT - 500:
            self.omitted += 1
            return
        self.lines.append(line)
        self.size += size

    def result(self, status: str = "") -> str:
        lines = self.lines or ["No matching text.\n"]
        omitted = f"{self.omitted} additional hits omitted.\n" if self.omitted else ""
        return "".join(lines) + omitted + status


def sequence_result(records: Iterator[dict], sequence: int, offset: int = 0) -> str:
    """Page through one record by character offset, as read_file does, within the result byte limit."""
    for record in records:
        if record["sequence"] != sequence:
            continue
        text = record_text(record)
        if not text:
            raise ToolError("This record has no searchable text.")
        if offset and offset >= len(text):
            raise ToolError(f"The offset must be below the record's length ({len(text)} characters).")
        header = f"Sequence {sequence} from character {offset}\n" if offset else f"Sequence {sequence}\n"
        page = text[offset:]
        room = TEXT_LIMIT - len(header.encode("utf-8"))
        if len(page.encode("utf-8")) <= room:
            return header + page
        note = "\n[Record exceeds the text limit. Continue with offset={} (next_offset).]"
        # Size the note for the largest offset it can name.
        room -= len(note.format(len(text)).encode("utf-8"))
        shown = page.encode("utf-8")[:room].decode("utf-8", "ignore")
        return header + shown + note.format(offset + len(shown))
    raise ToolError("No record with that sequence belongs to this session.")


@dataclass(frozen=True)
class Recall:
    parallel_safe = True
    past_scope: str = "off"
    secrets: tuple[str, ...] = ()
    # Set in a --temporary run, which reads no memory in any session it opens.
    temporary: bool = False

    @property
    def definition(self) -> ToolDefinition:
        scopes = ["session", "past"] if self.past_scope != "off" else ["session"]
        return ToolDefinition(
            "recall",
            "Search this session's history and saved tool output. Use recall when a summary lacks an exact detail, "
            "such as an error message, a path, a number or a user requirement. Pass either a query, "
            "or a sequence to read one record of this session, with the returned next_offset as offset for the "
            "next page."
            + (" Use scope past to search earlier sessions under the user's memory settings."
               if self.past_scope != "off" else ""),
            # A plain object schema: the Anthropic Messages API rejects oneOf,
            # anyOf and allOf at the top level of input_schema, so invoke
            # checks that exactly one of query and sequence is given.
            {"type": "object", "additionalProperties": False, "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": QUERY_CHARACTERS},
                "scope": {"enum": scopes, "default": "session"},
                "sequence": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            }},
        )

    def invoke(self, call, context):
        if context is None or context.output_store is None:
            raise ToolError("Recall requires an active session.")
        if ("query" in call.arguments) == ("sequence" in call.arguments):
            raise ToolError("Pass either query or sequence, not both.")
        if "sequence" in call.arguments and call.arguments.get("scope", "session") != "session":
            raise ToolError("A sequence reads a record of this session. Omit scope past.")
        if "offset" in call.arguments and "sequence" not in call.arguments:
            raise ToolError("An offset pages through a record read by sequence.")
        query = fold(call.arguments["query"]) if "query" in call.arguments else None
        # The schema bounds the typed query. NFKC can expand one character
        # into many, so the normalized query is checked as well.
        if query is not None and (len(query) > QUERY_CHARACTERS or query.count("\n") >= QUERY_LINES):
            raise ToolError(f"A query is limited to {QUERY_CHARACTERS:,} characters and {QUERY_LINES} lines "
                            "after normalization. Search for a shorter, distinctive part.")
        store = context.output_store
        if call.arguments.get("scope") == "past":
            if self.temporary:
                raise ToolError("Past-session recall is disabled in a temporary session.")
            if self.past_scope == "off":
                raise ToolError("Past-session recall is disabled in user settings.")
            from functools import partial
            from ..core.memory_privacy import redact_memory
            from .recall_past import search_past

            try:
                with closing(log_records(store.log_path)) as rows:
                    first = next(rows)
                    temporary = first["data"].get("memory_temporary") if first["event"] == "session.started" else True
            except (OSError, ValueError, KeyError, StopIteration) as exc:
                raise ToolError("The session's memory mode could not be checked.") from exc
            if temporary:
                raise ToolError("Past-session recall is disabled in a temporary session.")
            scrub = partial(redact_memory, secrets=self.secrets)
            if self.past_scope == "all" and len(query) >= 3 and "\0" not in query:
                from .recall_index import search_index

                indexed = search_index(store.log_path, query, context.report_untrusted, scrub=scrub)
                if indexed is not None:
                    return indexed
            return search_past(store.log_path, query, context.report_untrusted, scope=self.past_scope, scrub=scrub)
        records = log_records(store.log_path)
        try:
            if query is None:
                return sequence_result(records, call.arguments["sequence"], call.arguments.get("offset", 0))
            return self.search(store, records, query)
        except (ValueError, KeyError, OSError) as exc:
            raise ToolError("The session history could not be read.") from exc
        finally:
            records.close()

    def search(self, store: OutputStore, records: Iterator[dict], query: str) -> str:
        hits = Hits()
        recall_calls = set()
        unavailable = 0
        for record in records:
            name, data = record["event"], record["data"]
            if name == "tool.started" and data.get("name") == "recall":
                recall_calls.add(data["call_id"])
            if name == "tool.finished" and data.get("call_id") in recall_calls:
                continue
            if excerpt := matching_excerpt(record_text(record), query):
                hits.add(f"Sequence {record['sequence']}", excerpt[1])
            if name == "tool.finished" and (reference := data.get("saved_output")) is not None:
                try:
                    output = SavedOutput.from_record(reference)
                    excerpt = archived_excerpt(store, output, query)
                except (OSError, ValueError):
                    unavailable += 1
                    continue
                if excerpt is not None:
                    offset, text = excerpt
                    hits.add(f"Saved output {output.id}, byte {offset} (read_saved_output)", text)
        status = f"{unavailable} saved outputs could not be read." if unavailable else ""
        return hits.result(status)
