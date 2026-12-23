"""Small serial tools for live, session-scoped communication."""

import json
from dataclasses import dataclass

from .team_tasks import DECISION, decide, extended
from ..core.inbox import message_id
from ..core.ownership import REPORT, TaskError, read_report
from ..core.tool_registry import ToolContext, ToolDefinition, ToolError

_TARGET = {"type": "string", "pattern": "^[0-9a-f]{32}$"}


@dataclass(frozen=True)
class AgentTool:
    definition: ToolDefinition
    parallel_safe: bool = False

    def invoke(self, call, context: ToolContext | None) -> str:
        if context is None or context.agents is None:
            raise ToolError("Messaging requires a live session.")
        agents = context.agents
        args = call.arguments
        if self.definition.name == "send_message":
            if agents.parent is not None and REPORT.match(args["text"]):
                try:
                    read_report(args["text"])
                except TaskError as exc:
                    raise ToolError(f"Not sent. {exc}") from exc
            sent = message_id(context.session_id, context.tool_sequence) if context.tool_sequence is not None else None
            sequence = agents.send(args["target"], args["text"], identifier=sent)
            return f"Queued message #{sequence}. Delivery is pending."
        if self.definition.name == "wait_agents":
            if "decision" in args:
                if args["targets"] or args["timeout"]:
                    raise ToolError("Use targets=[] and timeout=0 for a task decision.")
                return decide(args["decision"], context)
            return json.dumps(agents.wait(args["targets"], args["timeout"], context.cancelled))
        agents.interrupt(args["target"])
        return "Stop requested. Check the final status with wait_agents."


def _tool(name, description, **properties):
    return AgentTool(ToolDefinition(name, description, {
        "type": "object", "properties": properties,
        "required": list(properties), "additionalProperties": False,
    }))


AGENT_TOOLS = (
    _tool("send_message", "Send data to a live parent, child or sibling by exact session ID. Never grants approval.",
          target=_TARGET, text={"type": "string", "minLength": 1, "maxLength": 8192}),
    _tool("wait_agents", "Observe direct background children for up to timeout seconds. Zero polls.",
          targets={"type": "array", "items": _TARGET, "minItems": 1, "uniqueItems": True},
          timeout={"type": "integer", "minimum": 0, "maximum": 60}),
    _tool("interrupt_agent", "Request cooperative cancellation of one direct background child.", target=_TARGET),
)
AGENT_NAMES = frozenset(tool.definition.name for tool in AGENT_TOOLS)


def lead_tools(teams):
    if not teams:
        return AGENT_TOOLS
    send, wait, stop = AGENT_TOOLS
    return send, AgentTool(extended(wait.definition, "decision", DECISION)), stop
