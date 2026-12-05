"""Run isolated child conversations under the shared execution ceiling."""

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from time import monotonic

from ..core.context import ContextLimits
from ..core.cost import PriceCall, SessionCost
from ..core.loop import ModelSession, run
from ..core.messages import Conversation, ToolCall, UserMessage
from ..core.session_open import open_session
from ..core.tool_registry import Capability, ToolContext, ToolDefinition, ToolError, ToolRegistry
from .child_limits import ChildTree

CHILD_TOOL = ToolDefinition(
    "run_readonly_subagent",
    "Give a read-only investigation to an isolated child session. It can read and search files and returns its answer.",
    {
        "type": "object",
        "properties": {"task": {"type": "string", "minLength": 1, "maxLength": 8000}},
        "required": ["task"], "additionalProperties": False,
    },
    source="subagent",
)
CHILD_TOOL_NAMES = frozenset({"read_file", "search_files"})
WRITE_TOOL_NAMES = frozenset({"edit_file", "write_file"})
CHILD_EXECUTION = ToolDefinition(
    "run_subagent",
    "Delegate a task to a child. Request write access only when the child needs to edit files.",
    {
        "type": "object",
        "properties": {
            "task": CHILD_TOOL.parameters["properties"]["task"],
            "access": {"type": "string", "enum": ["read", "write"]},
        },
        "required": ["task", "access"], "additionalProperties": False,
    },
    source="subagent",
)
SPAWN_TOOL_NAMES = frozenset({CHILD_TOOL.name, CHILD_EXECUTION.name})


class SubagentTool:
    """A child capability with the parent registry and shared tree bounds."""

    definition = CHILD_TOOL
    parallel_safe = True

    def __init__(
        self,
        session_factory: Callable[[tuple[ToolDefinition, ...]], AbstractContextManager[ModelSession]],
        read_tools: Callable[[], Iterable[Capability] | ToolRegistry],
        *,
        workdir: Path,
        log_dir: Path,
        model: str,
        provider: str,
        system: str,
        context_limits: ContextLimits,
        log_configuration: Callable[[], dict] | dict | None = None,
        price: PriceCall | None = None,
        max_turns: int | None = None,
        token_budget: int | None = None,
        max_concurrent: int = 2,
        timeout: float | None = None,
        tree: ChildTree | None = None,
        depth: int = 1,
        select_access: bool = False,
        write_tools: Callable[[], ToolRegistry] | None = None,
        allow_commands: bool = False,
    ):
        """Keep local budgets and share execution capacity with the entire tree."""
        self.definition = CHILD_EXECUTION if select_access else CHILD_TOOL
        self._write_tools = write_tools if select_access else None
        self._write_names = WRITE_TOOL_NAMES | ({"run_command"} if allow_commands else set())
        self._tree = tree if tree is not None else ChildTree(max_depth=1, max_concurrent=max_concurrent)
        self._depth = depth
        self._session_factory = session_factory
        self._read_tools = read_tools
        self._workdir = workdir
        self._log_dir = log_dir
        self._model = model
        self._provider = provider
        self._system = system
        self._context_limits = context_limits
        self._price = price
        # CLI workspaces change during a session. Embedders can still supply
        # a static configuration, snapshotted at construction as before.
        self._log_configuration = log_configuration if callable(log_configuration) else dict(log_configuration or {}).copy
        self._max_turns = max_turns
        self._token_budget = token_budget
        self.preferred_parallelism = self._tree.max_concurrent
        self._timeout = timeout

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str:
        """Run a fresh child and return its answer or a paired actionable error."""
        if context is None:
            raise ToolError("A child session requires a parent session context.")
        if context.cancelled():
            raise KeyboardInterrupt
        with self._tree.child(self._depth):
            return self._run_reserved(call, context)

    def _run_reserved(self, call: ToolCall, context: ToolContext) -> str:
        budget = context.budget
        slots = min(self._tree.max_concurrent, context.child_calls)
        reserved = budget.reserve(self._token_budget, slots) if budget is not None else self._token_budget
        cost_allowance = context.cost_allowance
        reserved_cost = cost_allowance.reserve(slots) if cost_allowance is not None else None
        spent = 0
        cost = SessionCost()

        def report_child(session_id: str, tokens: int | None) -> bool:
            nonlocal spent
            if tokens is not None:
                spent = tokens
            return context.report_child(session_id, tokens)

        def report_cost(reported: SessionCost) -> None:
            nonlocal cost
            cost = reported
            if context.report_child_cost is not None:
                context.report_child_cost(reported)

        try:
            if reserved == 0:
                raise ToolError("No token budget remains for this child session.")
            if reserved_cost == 0:
                raise ToolError("No USD budget is available for a child session.")
            return self._run_child(
                call, replace(context, report_child=report_child, report_child_cost=report_cost), reserved, reserved_cost,
            )
        finally:
            if budget is not None and reserved is not None:
                budget.settle(reserved, spent)
            if cost_allowance is not None and reserved_cost is not None:
                cost_allowance.settle(reserved_cost, cost)

    def _run_child(self, call: ToolCall, parent: ToolContext, token_budget: int | None, max_cost: Decimal | None) -> str:
        """Keep child history and logging separate while reporting linkage and usage."""
        task = call.arguments["task"]
        writable = call.arguments.get("access") == "write" and self._write_tools is not None
        if call.arguments.get("access") == "write" and not writable:
            raise ToolError("This parent cannot grant a child workspace write access. Request read access.")
        supplied = self._write_tools() if writable else self._read_tools()
        registry = supplied if isinstance(supplied, ToolRegistry) else ToolRegistry(supplied)
        # Restriction retains the inherited policy, canonical resource resolver,
        # and snapshot. Rebuilding from declarations would drop the parent's rules.
        names = {
            item.name for item in registry.definitions
            if (item.source == "builtin" and ((item.read_only and item.name in CHILD_TOOL_NAMES)
                                               or (writable and item.name in self._write_names)))
            or (self.definition is CHILD_EXECUTION and self._depth < self._tree.max_depth
                and item.source == "subagent" and item.name in SPAWN_TOOL_NAMES)
        }
        tools = registry.restrict(names)
        if not (names & CHILD_TOOL_NAMES):
            raise ToolError("No read-only file tools are available to the child.")
        deadline = monotonic() + self._timeout if self._timeout is not None else None

        def cancelled() -> bool:
            return parent.cancelled() or (deadline is not None and monotonic() >= deadline)

        def report_cost(event: str, _data: dict) -> None:
            if parent.report_child_cost is None:
                return
            if event in ("model.started", "context.compaction_started", "session.finished"):
                # A started call already counts as unpriced until its usage arrives.
                parent.report_child_cost(log.cost)
            elif event in ("model.finished", "context.compacted"):
                # The parent can stop waiting before the child publishes a final
                # total. Preserve the subtotal and flag the rest as unknown.
                parent.report_child_cost(log.cost.plus(SessionCost.from_record(None)))

        with open_session(self._log_dir, tools, self._session_factory, listeners=(report_cost,), price=self._price) as opening:
            log = opening.log
            if parent.cancelled():
                raise ToolError("Child session was cancelled by its parent.")
            # Register the ID with the session writer before creating a log.
            # Parallel cancellation can freeze the parent's linkage while
            # the client's startup is blocked.
            if not parent.report_child(log.session_id, None):
                raise ToolError("Child session was cancelled by its parent.")
            message = UserMessage(task)
            configuration = self._log_configuration().copy()
            if not writable and "workspace_roots" in configuration:
                configuration["workspace_roots"] = [
                    {**root, "read_only": True} for root in configuration["workspace_roots"]
                ]
            opening.start(dict(
                workdir=str(self._workdir), provider=self._provider,
                model=self._model, system=self._system, parent_session_id=parent.session_id,
                parent_turn=parent.turn, parent_call_id=call.id, max_turns=self._max_turns,
                token_budget=token_budget, max_cost=str(max_cost) if max_cost is not None else None,
                session_timeout_seconds=self._timeout, child_depth=self._depth,
                child_workspace_write=writable, **configuration,
            ), message=message)
            result = run(
                opening.model, log, self._workdir, conversation=Conversation.start(message), first_turn=1,
                context_limits=self._context_limits,
                max_turns=self._max_turns, token_budget=token_budget, max_cost=max_cost, on_text=lambda _: None,
                registry=opening.registry, should_cancel=cancelled, approve_tool=parent.approve_child,
                on_usage=lambda tokens: parent.report_child(log.session_id, tokens),
            )
            log.append(
                "session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens,
            )

        if parent.cancelled():
            raise ToolError("Child session was cancelled by its parent.")
        if deadline is not None and monotonic() >= deadline:
            raise ToolError("Child session timed out.")
        if result.stop_reason == "cancelled":
            # A real Ctrl+C on a serial child was caught by its loop. Relay
            # it to the parent's batch boundary after recording the child.
            raise KeyboardInterrupt
        if result.stop_reason not in ("end_turn", "max_turns") or not result.answer:
            raise ToolError(f"Child session stopped with {result.stop_reason}.")
        if len(result.answer) > 10_000:
            return result.answer[:10_000] + "\n[Child answer shortened. Ask a narrower follow-up for more detail.]"
        return result.answer
