"""Create the built-in capabilities and state for one Wippen session."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import sys
import time

from ..core.events import EventLog
from ..core.messages import ToolCall
from ..core.session_open import CurrentLog
from .file_tools import FileTools, VersionedFileTool, read_file_tool
from .search import search
from .child_limits import ChildTree, WorkspaceWrite
from .hooks import pre_tool_check
from .shell_tool import DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, ShellTool
from ..core.tool_registry import (
    Capability, ReadOnlyResource, ResourceUnavailable, Tool, ToolContext, ToolDefinition, ToolError, ToolInterrupted, ToolRegistry,
)
from ..safety.policy import EDIT_ACTIONS, PermissionPolicy, Resource
from .recall import Recall
from .saved_output import ReadSavedOutput
from .workspace import MissingPathError, ReadOnlyPath, ReadError, Workspace


@dataclass(frozen=True)
class Todo:
    """One entry displayed by a session consumer."""

    text: str
    status: str


class Wait:
    """Pause one foreground turn without tying up a shell or polling the model."""

    parallel_safe = False
    definition = ToolDefinition(
        "wait",
        "Pause for a known delay in seconds instead of repeating shell sleeps. "
        "May return early for messages or background children. Check the outcome separately.",
        {"type": "object", "properties": {"seconds": {"type": "integer", "minimum": 1, "maximum": 3600}},
         "required": ["seconds"], "additionalProperties": False},
    )

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str:
        if context is None:
            raise ToolError("Waiting requires a live session.")
        seconds = call.arguments["seconds"]
        deadline = time.monotonic() + seconds
        while True:
            if context.cancelled():
                raise ToolInterrupted("Wait cancelled.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return f"Waited {seconds} seconds. No external status was checked."
            if context.agents is not None:
                # The session collects results and asks for approvals between
                # tool batches, so a child would otherwise wait for this delay.
                if context.agents.needs_owner():
                    return "Wait ended early. A background child has finished or needs approval."
                inbox = context.agents.log.inbox
                if any(row.kind != "queue" and (row.kind != "steer" or row.target == inbox.receipts.instructions.task)
                       for row in inbox.pending()):
                    return "Wait ended early for pending input."
            time.sleep(min(remaining, 0.25))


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
        changed = items != self._items
        self._items = items
        result = f"Updated the session todo list with {len(items)} entries."
        if changed and items and all(item.status == "completed" for item in items):
            result += (" Before reporting completion, compare the evidence with each requested outcome "
                       "under the requested conditions. Identify any failed, proxy-only or missing checks.")
        return result


def workspace_read_tools(workspace: Workspace, *, bound_paths: bool = False) -> tuple[Tool, Tool]:
    """Return only read and search for this workspace."""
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
    return VersionedFileTool(read, FileTools(workspace, bound_paths=bound_paths).read), Tool(find, partial(search, workspace))


def builtin_registry(
    workspace: Workspace, log: EventLog | CurrentLog, *, extra_tools: Iterable[Capability] = (),
    policy: PermissionPolicy | Callable[[], PermissionPolicy] = PermissionPolicy(), offline_shell: bool = False,
    network=None, shell_notice=None, tree: ChildTree | None = None, backend_problem=None,
    child_shell: bool = False, hooks=(), recall_scope: str = "off",
    container_trusted: bool = False,
    memory_secrets: tuple[str, ...] = (),
    resolve_skill: Callable[[str], Resource] | None = None,
    wrap_read_tool: Callable[[Tool], tuple[Tool, ...]] | None = None,
) -> tuple[ToolRegistry, SessionTodos]:
    """Give the CLI these handlers and the session-owned todo state."""
    files = FileTools(workspace, bound_paths=True)
    todos = SessionTodos(log)
    path = {"type": "string", "minLength": 1, "description": "Workspace-relative or approved absolute path"}
    text = {"type": "string"}
    edit = _definition(
        "edit_file", "Replace one occurrence in a UTF-8 file up to 16 MiB. Match equivalent line endings and preserve the file's BOM.",
        {"path": path, "old_text": {**text, "minLength": 1}, "new_text": text},
        ["path", "old_text", "new_text"], read_only=False,
    )
    write = _definition(
        "write_file", "Create or replace a whole UTF-8 file at the given workspace path.",
        {"path": path, "text": text}, ["path", "text"], read_only=False,
    )
    shell = _definition(
        "run_command",
        (f"Run a Windows PowerShell command in a workspace directory with a {DEFAULT_TIMEOUT_SECONDS}-second default timeout."
         if sys.platform == "win32" else
         f"Run a shell command in a workspace directory with a {DEFAULT_TIMEOUT_SECONDS}-second default timeout.")
        + (" The child shell is confined and offline." if child_shell and offline_shell else ""),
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
    reader, search_tool = workspace_read_tools(workspace, bound_paths=True)
    readers = (reader,) if wrap_read_tool is None else wrap_read_tool(reader)
    writes = (
        VersionedFileTool(edit, files.edit),
        VersionedFileTool(write, files.write),
        ShellTool(shell, workspace, offline_shell, network, shell_notice, backend_problem=backend_problem),
    )
    if tree is not None:
        writes = tuple(WorkspaceWrite(tool, tree) for tool in writes)
    return workspace_registry(workspace, (
        *readers,
        search_tool,
        ReadSavedOutput(),
        Wait(),
        Recall(recall_scope, memory_secrets),
        *writes,
        Tool(todo, todos.update, parallel_safe=False),
        *extra_tools,
    ), policy, resolve_skill=resolve_skill if any(tool.definition.name == "use_skill" for tool in readers) else None,
       pre_tool=pre_tool_check(workspace, hooks, backend_problem), container_trusted=container_trusted), todos


def workspace_registry(
    workspace: Workspace, tools: Iterable[Capability], policy: PermissionPolicy | Callable[[], PermissionPolicy], *,
    resolve_skill: Callable[[str], Resource] | None = None,
    pre_tool=None, container_trusted: bool = False,
) -> ToolRegistry:
    """Bind parent or child admission to the same workspace used by its handlers."""
    files = FileTools(workspace)

    def bind_resource(call: ToolCall) -> Resource | None:
        # A skill URI names a catalog resource and has its own bundle resolver.
        # Other tools have no single file (search) or have no file argument.
        args = call.arguments
        key = "cwd" if call.name == "run_command" else "path"
        try:
            if call.name in EDIT_ACTIONS:
                target = files.write_target(args[key], allow_missing=call.name == "write_file")
            elif call.name == "read_file":
                if resolve_skill is not None and args[key].startswith("skill:"):
                    skill = resolve_skill(args[key])
                    workspace.check_private(skill.path)
                    return skill
                target, _ = files.read_target(args[key])
            elif call.name == "run_command":
                target = workspace.resolve(args.get(key) or ".", write=True)
            else:
                return None
            return Resource.capture(key, target, str(target))
        except ReadOnlyPath as exc:
            raise ReadOnlyResource(str(exc), str(exc.path)) from exc
        except MissingPathError as exc:
            raise ResourceUnavailable(str(exc)) from exc
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except (OSError, RuntimeError, ValueError) as exc:
            raise ToolError("The tool resource could not be verified.") from exc

    def private_output_directory(directory: Path) -> bool:
        return directory in workspace.private_paths and all(
            not directory.is_relative_to(root.path) and not root.path.is_relative_to(directory)
            for root in workspace.roots
        )

    return ToolRegistry(tools, policy=policy, bind_resource=bind_resource, scope_snapshot=lambda: workspace.roots,
                        pre_tool=pre_tool, output_directory_allowed=private_output_directory, container_trusted=container_trusted)


def _definition(
    name: str, description: str, properties: dict, required: list[str], *, read_only: bool = True,
) -> ToolDefinition:
    """Provide the object schema shared by the three adapters' built-in encodings."""
    parameters = {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False,
    }
    return ToolDefinition(name, description, parameters, read_only=read_only)
