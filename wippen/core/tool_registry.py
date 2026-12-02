"""Register capabilities and enforce their execution boundary."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Literal, Protocol

from .attachments import ContentBlock
from .cost import SessionCost
from .messages import ToolCall, ToolResult
from ..tools.workspace import READ_FILE_DESCRIPTION, READ_FILE_NAME, READ_FILE_PARAMETERS, ReadError, Workspace, read_text


class ToolError(Exception):
    """An actionable tool failure whose message is safe to show to the model."""

    def __init__(self, message: str, *, content_blocks: tuple[ContentBlock, ...] = ()):
        super().__init__(message)
        self.content_blocks = content_blocks


@dataclass(frozen=True)
class ToolDefinition:
    """Provider-neutral declaration and execution policy for a capability."""

    name: str
    description: str
    parameters: dict
    source: Literal["builtin", "mcp", "skill", "subagent"] = "builtin"
    read_only: bool = True


@dataclass(frozen=True)
class ToolContext:
    """Run data for capabilities that create an independent child session."""

    session_id: str
    turn: int
    cancelled: Callable[[], bool]
    report_child: Callable[[str, int | None], bool]
    budget: "ToolBudget | None" = None
    report_child_cost: Callable[[SessionCost], None] | None = None


class ToolBudget:
    """Reserve parent token budget across child calls in the same batch."""

    def __init__(self, remaining: int):
        self._remaining = remaining
        self._lock = Lock()

    def reserve(self, limit: int) -> int:
        """Give a child at most the still-unreserved allowance."""
        with self._lock:
            reserved = max(0, min(self._remaining, limit))
            self._remaining -= reserved
            return reserved

    def settle(self, reserved: int, spent: int) -> None:
        """Release the reserved amount, charging the actual reported use."""
        with self._lock:
            self._remaining += reserved - spent

    def exhausted(self) -> bool:
        """Report that no further use should be started."""
        with self._lock:
            return self._remaining <= 0


@dataclass(frozen=True)
class Tool:
    """A capability declaration paired with its execution handler."""

    definition: ToolDefinition
    handler: Callable[[dict], str | tuple[ContentBlock, ...]]
    parallel_safe: bool = True

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str | tuple[ContentBlock, ...]:
        """Run a capability whose handler only needs validated arguments."""
        return self.handler(call.arguments)


class Capability(Protocol):
    """Shared boundary for argument-only tools and tools that need run context."""

    definition: ToolDefinition
    parallel_safe: bool

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str | tuple[ContentBlock, ...]:
        ...


@dataclass(frozen=True)
class ToolApproval:
    """The decision and who made it, including the default refusal."""

    approved: bool
    by: Literal["--yes", "user", "policy"]
    reason: str | None = None
    scope: Literal["once", "session", "remembered_session"] | None = None


class ToolRegistry:
    """A per-session snapshot of declarations, handlers and JSON Schema validators."""

    def __init__(self, tools: Iterable[Capability]):
        """Freeze the declaration order and check schemas before any request."""
        from jsonschema import Draft202012Validator
        from jsonschema.validators import validator_for
        from referencing import Registry

        self._tools = {}
        self._definitions = {}
        self._validators = {}
        for tool in sorted(tools, key=lambda tool: tool.definition.name):
            definition = replace(tool.definition, parameters=deepcopy(tool.definition.parameters))
            if definition.name in self._tools:
                raise ValueError(f"Duplicate tool name: {definition.name}")
            validator = validator_for(definition.parameters, default=Draft202012Validator)
            validator.check_schema(definition.parameters)
            # An empty referencing registry resolves local fragments without
            # fetching external schemas. See docs/architecture.md.
            self._validators[definition.name] = validator(definition.parameters, registry=Registry())
            self._tools[definition.name] = tool
            self._definitions[definition.name] = definition

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        """Give the adapter an independent, consistently ordered declaration snapshot."""
        return tuple(deepcopy(item) for item in self._definitions.values())

    def is_read_only(self, name: str) -> bool:
        """Treat an unregistered capability as ineligible for parallel execution."""
        definition = self._definitions.get(name)
        return definition is not None and definition.read_only

    def can_run_concurrently(self, name: str) -> bool:
        """Require both read-only behavior and safety across worker threads."""
        tool = self._tools.get(name)
        return tool is not None and self._definitions[name].read_only and tool.parallel_safe

    def execute(
        self,
        call: ToolCall,
        *,
        approve: Callable[[ToolCall], ToolApproval] | None = None,
        on_approval: Callable[[ToolApproval], None] | None = None,
        context: ToolContext | None = None,
    ) -> ToolResult:
        """Validate, authorize and execute one call, preserving its result ID."""
        from referencing.exceptions import Unresolvable

        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResult(call.id, f"Unknown tool: {call.name}.", True)
        if not isinstance(call.arguments, dict):
            return ToolResult(call.id, "Tool arguments must be a JSON object.", True)
        try:
            error = next(self._validators[call.name].iter_errors(call.arguments), None)
        except Unresolvable:
            # Schema resolution can fail for an unregistered $ref. Keep the
            # call paired and leave the handler untouched.
            return ToolResult(call.id, "This tool's argument schema could not be resolved.", True)
        if error is not None:
            if error.validator == "required":
                missing = next(key for key in error.validator_value if key not in error.instance)
                expected = error.schema.get("properties", {}).get(missing, {}).get("type")
                if isinstance(expected, str):
                    article = "an" if expected[0] in "aeiou" else "a"
                    return ToolResult(call.id, f"{call.name} requires {article} {expected} {missing}.", True)
            return ToolResult(call.id, f"Invalid arguments for {call.name}: {error.message[:500]}", True)

        if not self._definitions[call.name].read_only:
            decision = ToolApproval(False, "policy")
            if approve is not None:
                try:
                    proposed = approve(deepcopy(call))
                except Exception:
                    # An unavailable approval interface must fail closed.
                    proposed = decision
                if isinstance(proposed, ToolApproval) and proposed.by in ("--yes", "user"):
                    decision = proposed
            if on_approval is not None:
                on_approval(decision)
            if decision.approved is not True:
                message = "Tool was not approved and was not executed."
                if decision.reason:
                    message += f" Reason: {decision.reason}"
                return ToolResult(call.id, message, True)

        try:
            text = tool.invoke(deepcopy(call), context)
            if isinstance(text, tuple):
                return ToolResult.from_blocks(call.id, text)
            if not isinstance(text, str):
                raise TypeError("tool result is not text")
        except ToolError as exc:
            if exc.content_blocks:
                return ToolResult.from_blocks(call.id, exc.content_blocks, is_error=True)
            return ToolResult(call.id, str(exc), True)
        except Exception as exc:
            # Arbitrary handler messages can include credentials or data that
            # a library included in a failed request. Keep only its type.
            return ToolResult(call.id, f"Tool {call.name} failed ({type(exc).__name__}).", True)
        return ToolResult(call.id, text)


READ_FILE_DEFINITION = ToolDefinition(READ_FILE_NAME, READ_FILE_DESCRIPTION, READ_FILE_PARAMETERS)
DEFAULT_TOOL_DEFINITIONS = (READ_FILE_DEFINITION,)


def read_file_tool(workdir: Path | Workspace) -> Tool:
    """Bind the built-in read operation to the selected workspace."""
    def read(arguments: dict) -> str:
        offset = arguments.get("offset")
        try:
            return read_text(workdir, arguments["path"], 0 if offset is None else offset)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc

    if isinstance(workdir, Workspace):
        definition = replace(
            READ_FILE_DEFINITION,
            description=(
                READ_FILE_DESCRIPTION
                + " Use absolute paths for files in additional workspace directories."
            ),
            parameters={
                **READ_FILE_PARAMETERS,
                "properties": {
                    **READ_FILE_PARAMETERS["properties"],
                    "path": {"type": "string", "description": "Workspace-relative or approved absolute path"},
                },
            },
        )
        return Tool(definition, read)
    return Tool(READ_FILE_DEFINITION, read)
