"""Own capacity and workspace write authority across one agent tree."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock

from ..core.messages import ToolCall
from ..core.tool_registry import Capability, ToolContext, ToolDefinition, ToolError, SlotUnavailable
from ..safety.destructive_commands import DestructiveCommand


class ChildTree:
    """Count every live descendant and admit one workspace writer at a time."""

    def __init__(self, *, max_depth: int, max_concurrent: int):
        if max_depth < 1 or max_concurrent < 1:
            raise ValueError("Child depth and concurrency must both be positive.")
        self.max_depth = max_depth
        self.max_concurrent = max_concurrent
        self._children = BoundedSemaphore(max_concurrent)
        self._writer = Lock()

    @contextmanager
    def child(self, depth: int):
        if depth > self.max_depth:
            raise ToolError("The child-session depth limit is reached.")
        if not self._children.acquire(blocking=False):
            # A parent holding a slot cannot wait here for capacity that only
            # its own return would release. Return an actionable result instead.
            raise SlotUnavailable("The child-session limit is reached. Retry after the other children finish.")
        try:
            yield
        finally:
            self._children.release()

    @contextmanager
    def write(self, cancelled: Callable[[], bool]):
        if cancelled():
            raise KeyboardInterrupt
        if not self._writer.acquire(blocking=False):
            raise ToolError("An agent is already writing to the workspace. Retry after its operation finishes.")
        try:
            if cancelled():
                raise KeyboardInterrupt
            yield
        finally:
            self._writer.release()


@dataclass(frozen=True)
class WorkspaceWrite:
    """Acquire a lease after policy admission and hold it through tool cleanup."""

    tool: Capability
    tree: ChildTree
    parallel_safe: bool = False

    @property
    def definition(self) -> ToolDefinition:
        return self.tool.definition

    @property
    def external(self) -> bool:
        return getattr(self.tool, "external", False)

    def mandatory_operation(self, call: ToolCall) -> DestructiveCommand | None:
        check = getattr(self.tool, "mandatory_operation", None)
        return check(call) if check is not None else None

    def invoke(self, call: ToolCall, context: ToolContext | None):
        cancelled = context.cancelled if context is not None else lambda: False
        with self.tree.write(cancelled):
            return self.tool.invoke(call, context)
