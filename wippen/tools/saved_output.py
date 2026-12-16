"""Read a bounded excerpt of the caller's own saved tool output."""

from dataclasses import dataclass

from ..core.saved_outputs import OutputStore
from ..core.tool_registry import ToolDefinition, ToolError
from .workspace import TEXT_LIMIT


@dataclass(frozen=True)
class ReadSavedOutput:
    parallel_safe = False
    definition = ToolDefinition(
        "read_saved_output", "Read a byte range of saved tool output from this session.",
        {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
            "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "length": {"type": "integer", "minimum": 1, "maximum": TEXT_LIMIT, "default": TEXT_LIMIT},
        }},
    )

    def invoke(self, call, context):
        if context is None or context.output_store is None:
            raise ToolError("Saved output is unavailable without an active session.")
        return read_range(context.output_store, call.arguments)


def _split_character(data: bytes, offset: int) -> tuple[int, int]:
    """Return the intact UTF-8 span only when the offset splits a valid character."""
    if offset == len(data) or not 0x80 <= data[offset] <= 0xBF:
        return offset, offset
    start = offset
    while start > max(0, offset - 3) and 0x80 <= data[start] <= 0xBF:
        start -= 1
    lead = data[start]
    if not 0xC2 <= lead <= 0xF4:
        return offset, offset
    width = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    end = start + width
    if end <= offset or end > len(data):
        return offset, offset
    try:
        data[start:end].decode("utf-8")
    except UnicodeDecodeError:
        return offset, offset
    return start, end


def read_range(store: OutputStore, arguments: dict) -> str:
    try:
        output = store.lookup(arguments["id"])
        data = store.read_output(output)
    except OSError as exc:
        raise ToolError("Saved output is missing or cannot be read.") from exc
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    offset = arguments.get("offset", 0)
    if offset >= len(data):
        raise ToolError(f"The offset must be below the saved size ({len(data)} bytes).")
    offset, _ = _split_character(data, offset)
    end = min(offset + arguments.get("length", TEXT_LIMIT), len(data))
    before, after = _split_character(data, end)
    end = before if before > offset else after
    cap = " The archive is partial." if output.capped else ""
    return f"[Bytes {offset} to {end} of {len(data)}. Next offset: {end}.{cap}]\n" + data[offset:end].decode(
        "utf-8", errors="replace",
    )
