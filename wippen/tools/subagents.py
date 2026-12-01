"""Run isolated, bounded read-only child conversations."""

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic

from ..core.context import ContextLimits
from ..core.cost import SessionCost
from ..core.events import EventLog
from ..core.loop import ModelSession, run
from ..core.messages import Conversation, ToolCall
from ..core.tool_registry import Capability, ToolContext, ToolDefinition, ToolError, ToolRegistry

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


class SubagentTool:
    """One parent session's child capability and parallel-slot limit."""

    definition = CHILD_TOOL
    parallel_safe = True

    def __init__(
        self,
        session_factory: Callable[[tuple[ToolDefinition, ...]], AbstractContextManager[ModelSession]],
        read_tools: Callable[[], Iterable[Capability]],
        *,
        workdir: Path,
        log_dir: Path,
        model: str,
        provider: str,
        system: str,
        context_limits: ContextLimits,
        log_configuration: Callable[[], dict] | dict | None = None,
        max_turns: int = 4,
        token_budget: int = 10_000,
        max_concurrent: int = 2,
        timeout: float = 120,
    ):
        """Set bounded defaults shared by the children of this parent only."""
        self._session_factory = session_factory
        self._read_tools = read_tools
        self._workdir = workdir
        self._log_dir = log_dir
        self._model = model
        self._provider = provider
        self._system = system
        self._context_limits = context_limits
        # CLI workspaces change during a session. Embedders can still supply
        # a static configuration, snapshotted at construction as before.
        self._log_configuration = log_configuration if callable(log_configuration) else dict(log_configuration or {}).copy
        self._max_turns = max_turns
        self._token_budget = token_budget
        self._slots = BoundedSemaphore(max_concurrent)
        self._timeout = timeout

    def invoke(self, call: ToolCall, context: ToolContext | None) -> str:
        """Run a fresh child and return its answer or a paired actionable error."""
        if context is None:
            raise ToolError("A child session requires a parent session context.")
        if context.cancelled():
            raise KeyboardInterrupt
        if not self._slots.acquire(blocking=False):
            raise ToolError("The child-session limit is reached. Retry after the other children finish.")
        budget = context.budget
        reserved = budget.reserve(self._token_budget) if budget is not None else self._token_budget
        spent = 0

        def report_child(session_id: str, tokens: int | None) -> bool:
            nonlocal spent
            if tokens is not None:
                spent = tokens
            return context.report_child(session_id, tokens)

        try:
            if not reserved:
                raise ToolError("No parent token budget remains for a child session.")
            return self._run_child(call, replace(context, report_child=report_child), reserved)
        finally:
            if budget is not None:
                budget.settle(reserved, spent)
            self._slots.release()

    def _run_child(self, call: ToolCall, parent: ToolContext, token_budget: int) -> str:
        """Keep child history and logging separate while reporting linkage and usage."""
        task = call.arguments["task"]
        registry = ToolRegistry(
            tool for tool in self._read_tools()
            if tool.definition.name in CHILD_TOOL_NAMES
            and tool.definition.source == "builtin" and tool.definition.read_only
        )
        if not registry.definitions:
            raise ToolError("No read-only file tools are available to the child.")
        deadline = monotonic() + self._timeout

        def cancelled() -> bool:
            return parent.cancelled() or monotonic() >= deadline

        with self._session_factory(registry.definitions) as session:
            if parent.cancelled():
                raise ToolError("Child session was cancelled by its parent.")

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

            log = EventLog(self._log_dir, listeners=[report_cost])
            # Register the ID with the session writer before creating a log.
            # Parallel cancellation can freeze the parent's linkage while
            # the client's startup is blocked.
            if not parent.report_child(log.session_id, None):
                raise ToolError("Child session was cancelled by its parent.")
            with log:
                log.append(
                    "session.started", task=task, workdir=str(self._workdir), provider=self._provider,
                    model=self._model, system=self._system, parent_session_id=parent.session_id,
                    parent_turn=parent.turn, parent_call_id=call.id, max_turns=self._max_turns,
                    token_budget=token_budget, tools=list(session.tools), **self._log_configuration(),
                )
                result = run(
                    session, log, self._workdir, conversation=Conversation.start(task), first_turn=1,
                    context_limits=self._context_limits,
                    max_turns=self._max_turns, token_budget=token_budget, on_text=lambda _: None,
                    registry=registry, should_cancel=cancelled,
                    on_usage=lambda tokens: parent.report_child(log.session_id, tokens),
                )
                log.append(
                    "session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens,
                )

        if parent.cancelled():
            raise ToolError("Child session was cancelled by its parent.")
        if monotonic() >= deadline:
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
