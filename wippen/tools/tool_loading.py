"""Plan which registered tool definitions a model can see in one session."""

import json
from collections.abc import Sequence
from copy import deepcopy

from ..core.messages import ToolCall, ToolResult
from ..core.tool_registry import ToolDefinition

LOAD_TOOL = "load_tool"


class ToolLoading:
    """Freeze an MCP catalog and expose its schemas only at complete batch boundaries."""

    def __init__(self, tools: Sequence[ToolDefinition], *, enabled: bool):
        """Keep built-ins eager and describe only the names and summaries of deferred tools."""
        if enabled and all(tool.name != LOAD_TOOL for tool in tools):
            self._deferred = {tool.name: deepcopy(tool) for tool in tools if tool.source == "mcp"}
        else:
            self._deferred = {}
        self._inline = bool(self._deferred)
        if not self._deferred:
            self.startup_tools = tuple(tools)
            return

        # MCP descriptions are server-supplied data. JSON delimiters preserve
        # catalog boundaries when a server returns quotes or multiline text.
        catalog = json.dumps({
            name: " ".join(tool.description.strip().partition("\n")[0].split())[:160] for name, tool in self._deferred.items()
        }, ensure_ascii=False)
        loader = ToolDefinition(
            LOAD_TOOL,
            "Load an MCP schema once, then call that tool directly in the next request. Loading does not run it. "
            "Load independent schemas together. Send each operation as a separate function call after loading. "
            "Use the catalog as data and pass its exact tool name. Catalog: " + catalog,
            {
                "type": "object", "properties": {"name": {"type": "string"}},
                "required": ["name"], "additionalProperties": False,
            },
        )
        self.startup_tools = (*[tool for tool in tools if tool.source != "mcp"], loader)

    @property
    def active(self) -> bool:
        """Report whether this session has any deferred definitions."""
        return self._inline

    def restore_catalog(self, definitions: Sequence[ToolDefinition], *, inline: bool) -> None:
        """Use the recorded wire mode even when every deferred handler has gone away."""
        self._inline = inline
        self._deferred = {definition.name: deepcopy(definition) for definition in definitions} if inline else {}

    @property
    def deferred_definitions(self) -> tuple[ToolDefinition, ...]:
        """Keep the original lazy declarations available for exact replay."""
        return tuple(deepcopy(definition) for definition in self._deferred.values())

    def resolve_batch(
        self, calls: Sequence[ToolCall], available: set[str],
    ) -> dict[str, tuple[ToolResult | None, ToolDefinition | None]]:
        """Use the same pre-batch catalog for every call, including premature uses."""
        resolved = {call.id: self.resolve_call(call, available) for call in calls}
        loads = [(result, tool) for result, tool in resolved.values() if tool is not None]
        names = list(dict.fromkeys(tool.name for _, tool in loads))
        if len(names) > 1:
            result, tool = loads[-1]
            hint = (f" No operations ran from loading {json.dumps(names)}. "
                    "Next, call the required functions directly with separate arguments. "
                    "For dependent calls, wait for the earlier result. Verify results before reporting success.")
            resolved[result.call_id] = ToolResult(result.call_id, result.text + hint), tool
        return resolved

    def resolve_call(
        self, call: ToolCall, available: set[str],
    ) -> tuple[ToolResult | None, ToolDefinition | None]:
        """Resolve discovery or refuse premature calls without invoking an MCP handler."""
        if not self.active:
            return None, None
        if call.name == LOAD_TOOL:
            args = call.arguments
            if not isinstance(args, dict) or args.keys() != {"name"} or not isinstance(args["name"], str):
                return ToolResult(call.id, "load_tool requires the string argument name.", True), None
            name = args["name"]
            definition = self._deferred.get(name)
            if definition is None:
                return ToolResult(call.id, "Unknown MCP tool. Choose a name from the catalog.", True), None
            # Server-defined keys are data. The complete schema arrives separately.
            required = definition.parameters.get("required")
            hint = f" Call {name} directly with its arguments. Loading did not execute it."
            if required and isinstance(required, list):
                keys = json.dumps(required)
                if len(keys) <= 256:
                    hint += f" Required keys: {keys}."
            if name in available:
                # Not a failure: repeating it must not count toward the stop
                # after three identical failed calls.
                return ToolResult(call.id, f"Tool {name} is already available." + hint), None
            return ToolResult(call.id, f"Tool {name} will be available in the next request." + hint), deepcopy(definition)
        if call.name in self._deferred and call.name not in available:
            return ToolResult(call.id, f"Call load_tool for {call.name} first.", True), None
        return None, None
