"""Create the built-in capabilities and state for one Wippen session."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import partial

from ..core.events import EventLog
from ..core.session_open import CurrentLog
from .file_tools import FileTools, read_file_tool
from .search import search
from .shell_tool import DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, run_command
from ..core.tool_registry import Capability, Tool, ToolDefinition, ToolRegistry
from .workspace import Workspace


@dataclass(frozen=True)
class Todo:
    """One entry displayed by a session consumer."""

    text: str
    status: str


class SessionTodos:
    """Store the current task plan and record each accepted replacement."""

    def __init__(self, log: EventLog | CurrentLog):
        self._log = log
        self._items: tuple[Todo, ...] = ()

    @property
    def items(self) -> list[dict]:
        """Return an independent JSON value suitable for the CLI or event log."""
        return [{"text": item.text, "status": item.status} for item in self._items]

    def restore(self, items: list[dict]) -> None:
        """Set the list from a log or clear it, without recording a new update."""
        self._items = tuple(Todo(item["text"], item["status"]) for item in items)

    def update(self, arguments: dict) -> str:
        """Replace the list only after its new value is recorded."""
        items = tuple(Todo(item["text"], item["status"]) for item in arguments["items"])
        self._log.append("todo.updated", items=[{"text": item.text, "status": item.status} for item in items])
        self._items = items
        return f"Updated the session todo list with {len(items)} entries."


def workspace_read_tools(workspace: Workspace, files: FileTools | None = None) -> tuple[Tool, Tool]:
    """Return only read and search, with independent state when no reader is supplied."""
    files = files if files is not None else FileTools(workspace)
    base_read = read_file_tool(workspace).definition
    line = {"type": ["integer", "null"], "minimum": 1}
    read = replace(
        base_read,
        description=base_read.description + " Use start_line and end_line for a 1-based inclusive line range instead.",
        parameters={
            **base_read.parameters,
            "properties": {
                **base_read.parameters["properties"],
                "start_line": {**line, "description": "First line to read, inclusive"},
                "end_line": {**line, "description": "Last line to read, inclusive"},
            },
        },
    )
    find = _definition(
        "search_files", "Find workspace paths by a glob or UTF-8 text lines by a regular expression. Skips ignored files.",
        {"pattern": {"type": "string", "minLength": 1}, "mode": {"type": "string", "enum": ["glob", "regex"]}},
        ["pattern", "mode"],
    )
    return Tool(read, files.read), Tool(find, partial(search, workspace))


def builtin_registry(
    workspace: Workspace, log: EventLog | CurrentLog, *, extra_tools: Iterable[Capability] = (),
    wrap_read_tool: Callable[[Tool], tuple[Tool, ...]] | None = None,
) -> tuple[ToolRegistry, SessionTodos]:
    """Give the CLI these handlers and the session-owned todo state."""
    files = FileTools(workspace)
    todos = SessionTodos(log)
    path = {"type": "string", "minLength": 1, "description": "Workspace-relative or approved absolute path"}
    text = {"type": "string"}
    edit = _definition(
        "edit_file", "Replace one exact occurrence in a UTF-8 file read in this session.",
        {"path": path, "old_text": {**text, "minLength": 1}, "new_text": text},
        ["path", "old_text", "new_text"], read_only=False,
    )
    write = _definition(
        "write_file", "Create or replace a whole UTF-8 file at the given workspace path.",
        {"path": path, "text": text}, ["path", "text"], read_only=False,
    )
    shell = _definition(
        "run_command",
        f"Run a shell command in a workspace directory with a {DEFAULT_TIMEOUT_SECONDS}-second default timeout.",
        {
            "command": {**text, "minLength": 1},
            "cwd": {"type": ["string", "null"], "description": "Defaults to the primary workspace"},
            "timeout_seconds": {"type": ["integer", "null"], "minimum": 1, "maximum": MAX_TIMEOUT_SECONDS},
        },
        ["command"], read_only=False,
    )
    todo = _definition(
        "update_todos", "Replace the session todo list, including status for each task. An empty list clears it.",
        {
            "items": {
                "type": "array", "maxItems": 40,
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "minLength": 1, "maxLength": 250},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                    },
                    "required": ["text", "status"], "additionalProperties": False,
                },
            },
        }, ["items"],
    )
    reader, search_tool = workspace_read_tools(workspace, files)
    readers = (reader,) if wrap_read_tool is None else wrap_read_tool(reader)
    return ToolRegistry((
        *readers,
        search_tool,
        Tool(edit, files.edit),
        Tool(write, files.write),
        Tool(shell, partial(run_command, workspace)),
        Tool(todo, todos.update, parallel_safe=False),
        *extra_tools,
    )), todos


def _definition(
    name: str, description: str, properties: dict, required: list[str], *, read_only: bool = True,
) -> ToolDefinition:
    """Provide the object schema shared by the three adapters' built-in encodings."""
    parameters = {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False,
    }
    return ToolDefinition(name, description, parameters, read_only=read_only)
