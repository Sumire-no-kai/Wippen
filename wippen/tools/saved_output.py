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
    end = min(offset + arguments.get("length", TEXT_LIMIT), len(data))
    cap = " The archive is partial." if output.capped else ""
    return f"[Bytes {offset} to {end} of {len(data)}. Next offset: {end}.{cap}]\n" + data[offset:end].decode(
        "utf-8", errors="replace",
    )
