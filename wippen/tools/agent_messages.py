"""Small serial tools for live, session-scoped communication."""

import json
from dataclasses import dataclass

from .team_tasks import DECISION, REPORT, decide, extended, report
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
            sequence = agents.send(args["target"], args["text"])
            return f"Queued message #{sequence}. Delivery is pending."
        if self.definition.name == "report_task":
            return report(args, context)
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
# Only the owner of a tracked task gets this one, so every other request stays as it was.
REPORT_TASK = _tool("report_task", "Report your evidence on the assigned task to the lead. The last report counts. "
                    "It grants no permission.", **REPORT)


def lead_tools(teams):
    if not teams:
        return AGENT_TOOLS
    send, wait, stop = AGENT_TOOLS
    return send, AgentTool(extended(wait.definition, "decision", DECISION)), stop
