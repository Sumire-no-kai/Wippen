"""Register capabilities and enforce their execution boundary."""

import json
from collections.abc import Callable, Container, Iterable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from .background import Agents

from .attachments import ContentBlock
from ..safety.policy import Decision, PermissionPolicy, Resource
from .cost import SessionCost, SharedCostAllowance
from .file_versions import FileTracking, FileVersion
from .messages import ToolCall, ToolResult
from .saved_outputs import OutputStore, SavedOutput


@dataclass(frozen=True)
class MandatoryApproval(ToolCall):
    """An approval-only view of a call. The provider and handler keep the original."""

    explanation: str


class ToolError(Exception):
    """An actionable tool failure whose message is safe to show to the model."""

    def __init__(self, message: str, *, content_blocks: tuple[ContentBlock, ...] = ()):
        super().__init__(message)
        self.content_blocks = content_blocks


@dataclass(frozen=True)
class HookDecision:
    name: str
    outcome: Literal["allowed", "denied"]
    elapsed_ns: int
    failure: str | None = None


ExecutionFailure = Literal["sandbox_startup_failed", "command_timeout", "command_failed", "permission_denied"]


class ToolInterrupted(KeyboardInterrupt):
    """An interrupted tool with cleanup information for the paired result."""


class SlotUnavailable(ToolError):
    """Capacity refused a launch before a child started."""


class ReadOnlyResource(ToolError):
    """Decline a write and expose the canonical path within a visible root."""

    def __init__(self, message: str, path: str):
        super().__init__(message)
        self.path = path


class ResourceUnavailable(ToolError):
    """The call names a file or directory that does not exist."""

    def __init__(self, message: str, *, absence: FileVersion | None = None):
        super().__init__(message)
        self.absence = absence


# Every MCP tool name starts with this namespace. Resume relies on it to
# recognize MCP results in logs written before the provenance marker.
MCP_TOOL_PREFIX = "mcp__"
UNKNOWN_OUTCOME_REPEAT = ("An earlier identical call's outcome is unknown, and it may already have run. "
                          "Check the external service with a read-only lookup before repeating it.")


def call_identity(call: ToolCall) -> tuple[str, str]:
    """The tool name and canonical arguments, so key order does not make two calls differ."""
    return call.name, json.dumps(call.arguments, sort_keys=True, separators=(",", ":"))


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
    cost_allowance: SharedCostAllowance | None = None
    approve_child: Callable[[ToolCall], "ToolApproval"] | None = None
    report_approval_wait: Callable[[int], None] | None = None
    child_calls: int = 1
    file_tracking: FileTracking | None = None
    report_execution_failure: Callable[[ExecutionFailure], None] | None = None
    untrusted: bool = False
    report_untrusted: Callable[[str], None] | None = None
    report_hook: Callable[[HookDecision], None] | None = None
    output_store: OutputStore | None = None
    capture_output: bool = False
    report_output: Callable[[SavedOutput], None] | None = None
    tool_sequence: int | None = None
    # Identities of this session's earlier calls whose outcome is unknown.
    # An identical call needs a person's approval for that one invocation.
    unknown_outcomes: Container[tuple[str, str]] = frozenset()
    # A tool calls this when it cannot tell whether its request took effect.
    report_unknown_outcome: Callable[[], None] | None = None
    agents: "Agents | None" = None
    background_approval: Callable[[ToolCall], "ToolApproval"] | None = None
    # A background launch reports its child's final result here when the
    # owner settles it, so repeated failures count as they would in the foreground.
    report_settlement: Callable[[ToolResult], None] | None = None
    registry: "ToolRegistry | None" = None


class ToolBudget:
    """Reserve parent token budget across child calls in the same batch."""

    def __init__(self, remaining: int):
        self._initial = remaining
        self._remaining = remaining
        self._lock = Lock()

    def reserve(self, limit: int | None, slots: int = 1) -> int:
        """Give a child at most the still-unreserved allowance.

        A child without its own limit gets an equal share of what the batch
        started with, so `slots` children can run at the same time.
        """
        with self._lock:
            cap = -(-self._initial // slots) if limit is None else limit  # Round up so a small allowance is still usable.
            reserved = max(0, min(self._remaining, cap))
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
    external: bool = False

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
    by: Literal["--yes", "user", "policy", "hook", "container_trusted"]
    reason: str | None = None
    scope: Literal["once", "session", "remembered_session"] | None = None
    # Why the approval interface itself failed, so a crash is not mistaken
    # for an ordinary policy denial.
    error: str | None = None
    admission: Decision | None = field(default=None, compare=False)
    resource: str | None = field(default=None, compare=False)
    source: str | None = field(default=None, compare=False)
    operation: str | None = field(default=None, compare=False)


def container_approval(admission: Decision, enabled: bool) -> ToolApproval | None:
    """Grant requests for consent while leaving policy denials and allows intact."""
    if enabled and admission.effect in ("ask", "human"):
        return ToolApproval(True, "container_trusted")
    return None


class ToolRegistry:
    """A per-session snapshot of declarations, handlers and JSON Schema validators."""

    def __init__(
        self, tools: Iterable[Capability], *, policy: PermissionPolicy | Callable[[], PermissionPolicy] = PermissionPolicy(),
        bind_resource: Callable[[ToolCall], Resource | None] | None = None,
        scope_snapshot: Callable[[], tuple] = tuple,
        pre_tool: Callable[[ToolCall, Resource | None, ToolContext | None], str | None] | None = None,
        output_directory_allowed: Callable[[Path], bool] | None = None,
        container_trusted: bool = False,
    ):
        """Freeze the declaration order and check schemas before any request."""
        from jsonschema import Draft202012Validator
        from jsonschema.validators import validator_for
        from referencing import Registry

        self._policy = policy
        self._container_trusted = container_trusted
        self._bind_resource = bind_resource
        self._scope_snapshot = scope_snapshot
        self._pre_tool = pre_tool
        self.output_directory_allowed = output_directory_allowed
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
            # A fresh session can advertise a subset of the arguments used
            # by older transcripts. Keep validation and live admission intact.
            if (parameters := getattr(tool, "advertised_parameters", None)) is not None:
                definition = replace(definition, parameters=deepcopy(parameters))
            self._definitions[definition.name] = definition

    @property
    def policy(self) -> PermissionPolicy:
        return self._policy() if callable(self._policy) else self._policy

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        """Give the adapter an independent, consistently ordered declaration snapshot."""
        return tuple(deepcopy(item) for item in self._definitions.values())

    def restrict(self, names: set[str]) -> "ToolRegistry":
        """Keep only the live handlers advertised by a resumed session."""
        return ToolRegistry(
            (tool for name, tool in self._tools.items() if name in names), policy=self._policy,
            bind_resource=self._bind_resource, scope_snapshot=self._scope_snapshot, pre_tool=self._pre_tool,
            output_directory_allowed=self.output_directory_allowed, container_trusted=self._container_trusted,
        )

    def with_tools(self, extra: Iterable[Capability]) -> "ToolRegistry":
        """Add session-discovered capabilities without losing resource admission."""
        return ToolRegistry(
            (*self._tools.values(), *extra), policy=self._policy,
            bind_resource=self._bind_resource, scope_snapshot=self._scope_snapshot, pre_tool=self._pre_tool,
            output_directory_allowed=self.output_directory_allowed, container_trusted=self._container_trusted,
        )

    def is_read_only(self, name: str) -> bool:
        """Treat an unregistered capability as ineligible for parallel execution."""
        definition = self._definitions.get(name)
        return definition is not None and definition.read_only

    def can_run_concurrently(self, name: str) -> bool:
        """Require both read-only behavior and safety across worker threads."""
        tool = self._tools.get(name)
        return (tool is not None and self._definitions[name].read_only and tool.parallel_safe
                and not self.policy.may_need_approval(name))

    def is_child_call(self, name: str) -> bool:
        definition = self._definitions.get(name)
        return definition is not None and definition.source == "subagent"

    def worker_limit(self, calls: Iterable[ToolCall], default: int) -> int:
        """Let explicitly sized child pools grow beyond the ordinary read worker cap."""
        requested = (getattr(self._tools.get(call.name), "preferred_parallelism", default) for call in calls)
        return max(default, max(requested, default=default))

    def execute(
        self,
        call: ToolCall,
        *,
        approve: Callable[[ToolCall], ToolApproval] | None = None,
        on_approval: Callable[[ToolApproval], None] | None = None,
        context: ToolContext | None = None,
        needs_human: bool = False,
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

        # Keep the user's spelling for a second resolution after prompting. Only
        # the admitted, canonical resource is shown to the user and dispatched.
        original = call
        scope = self._scope_snapshot()
        boundary = None
        denied_path = None
        try:
            binding = self._bind_resource(call) if self._bind_resource else None
        except ResourceUnavailable as exc:
            # A missing path is an ordinary tool error. Approval records stay
            # limited to authorization decisions.
            return self._unavailable(call, context, exc)
        except ToolError as exc:
            binding = None
            boundary = str(exc)
            if isinstance(exc, ReadOnlyResource):
                denied_path = exc.path
        if binding is not None:
            call = replace(call, arguments={**call.arguments, binding.key: binding.argument})
        marked_outbound = context is not None and context.untrusted and getattr(tool, "external", False)
        # The service may already have acted on an identical call whose result
        # was lost. No automatic grant may send it again, not even in
        # container-trusted mode, where nobody is present to ask.
        uncertain_repeat = context is not None and call_identity(original) in context.unknown_outcomes
        mandatory = getattr(tool, "mandatory_operation", None)
        match = mandatory(call) if mandatory is not None and not boundary else None
        operation = match.operation if match is not None else None
        explanation = None
        if operation is not None:
            explanation = f"{operation} requires human approval for this invocation."
        elif uncertain_repeat:
            explanation = UNKNOWN_OUTCOME_REPEAT
        elif marked_outbound:
            explanation = "Untrusted context requires approval for each outbound invocation."
        # The prompt also quotes the matched segment of a long command. Denial
        # reasons and the audit record keep only the family, without operands.
        prompt = f"{explanation} Matched: {match.segment}" if match is not None else explanation
        if explanation is not None:
            needs_human = True
        admission = self.policy.decide(
            call.name, read_only=self._definitions[call.name].read_only, resource=binding.path if binding else None,
            boundary=boundary, needs_human=needs_human,
        )
        def record(decision: ToolApproval) -> None:
            if on_approval is not None:
                path = str(binding.path) if binding is not None else denied_path
                source = decision.source
                if source is None and admission.effect == "human":
                    if operation is not None:
                        source = "destructive_command"
                    elif uncertain_repeat:
                        source = "unknown_outcome"
                    elif marked_outbound:
                        source = "untrusted_context"
                on_approval(replace(decision, admission=admission, resource=path, source=source, operation=operation))

        if admission.effect == "deny":
            record(ToolApproval(False, "policy", admission.reason))
            return ToolResult(call.id, admission.reason, True)
        if self._pre_tool is not None:
            rejection = self._pre_tool(deepcopy(call), binding, context)
            if rejection is not None:
                record(ToolApproval(False, "hook", rejection, source="hook"))
                return ToolResult(call.id, rejection, True)
            # An external process ran between binding and dispatch. Preserve
            # the same resource and scope invariant as the approval prompt.
            try:
                current = self._bind_resource(original) if self._bind_resource else None
            except ToolError:
                unchanged = False
            else:
                unchanged = binding == current and scope == self._scope_snapshot()
            if not unchanged:
                reason = "The permission scope or destination changed during the pre-tool hook."
                record(ToolApproval(False, "policy", reason))
                return ToolResult(call.id, reason, True)
        if admission.effect in ("ask", "human"):
            automatic = None if uncertain_repeat else container_approval(admission, self._container_trusted)
            decision = automatic or ToolApproval(False, "policy", explanation)
            if automatic is None and approve is not None:
                try:
                    request = (
                        MandatoryApproval(call.id, call.name, call.arguments, prompt)
                        if prompt is not None else call
                    )
                    proposed = approve(deepcopy(request))
                except Exception as exc:
                    # An unavailable approval interface must fail closed. As for
                    # handler failures below, keep only the exception type.
                    decision = ToolApproval(False, "policy", error=f"The approval prompt failed ({type(exc).__name__}).")
                else:
                    # Only the registry decides by policy, and the log records
                    # `approved` as given, so anything else is a broken interface.
                    if (isinstance(proposed, ToolApproval) and isinstance(proposed.approved, bool)
                            and proposed.by in ("--yes", "user")):
                        decision = proposed
                    else:
                        decision = ToolApproval(
                            False, "policy",
                            error=f"The approval prompt returned an invalid decision ({type(proposed).__name__}).",
                        )
            if decision.approved:
                if (admission.effect == "human" and automatic is None
                        and (decision.by != "user" or decision.scope != "once")):
                    decision = ToolApproval(False, "policy", explanation or admission.reason)
                else:
                    try:
                        current = self._bind_resource(original) if self._bind_resource else None
                    except ToolError as exc:
                        decision = ToolApproval(False, "policy", str(exc))
                    else:
                        if binding != current or scope != self._scope_snapshot():
                            decision = ToolApproval(False, "policy", "The permission scope or destination changed during approval.")
            record(decision)
            if decision.approved is not True:
                message = "Tool was not approved and was not executed."
                if decision.reason:
                    message += f" Reason: {decision.reason}"
                if decision.error:
                    message += f" {decision.error}"
                return ToolResult(call.id, message, True)

        elif not self._definitions[call.name].read_only or admission.rule is not None:
            record(ToolApproval(True, "policy"))

        try:
            text = tool.invoke(deepcopy(call), context)
            if isinstance(text, tuple):
                return ToolResult.from_blocks(call.id, text)
            if not isinstance(text, str):
                raise TypeError("tool result is not text")
        except ResourceUnavailable as exc:
            return self._unavailable(call, context, exc)
        except ToolError as exc:
            if exc.content_blocks:
                return ToolResult.from_blocks(call.id, exc.content_blocks, is_error=True)
            return ToolResult(call.id, str(exc), True)
        except Exception as exc:
            # Arbitrary handler messages can include credentials or data that
            # a library included in a failed request. Keep only its type.
            return ToolResult(call.id, f"Tool {call.name} failed ({type(exc).__name__}).", True)
        finally:
            if self._definitions[call.name].source == "mcp" and context is not None and context.report_untrusted is not None:
                context.report_untrusted("mcp")
        return ToolResult(call.id, text)

    @staticmethod
    def _unavailable(call: ToolCall, context: ToolContext | None, error: ResourceUnavailable) -> ToolResult:
        if error.absence is not None and context is not None and context.file_tracking is not None:
            context.file_tracking.report(error.absence)
        return ToolResult(call.id, str(error), True)
