"""Let a blocking wait notice that its run was stopped."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar


# The loop asks its own `should_cancel` between operations. A provider adapter
# reads this one while it waits for a model that sends nothing.
stop_requested: ContextVar[Callable[[], bool] | None] = ContextVar("stop_requested", default=None)


@contextmanager
def stoppable(check: Callable[[], bool] | None) -> Iterator[None]:
    """Apply `check` to the blocking waits of one run, in its own thread."""
    token = stop_requested.set(check)
    try:
        yield
    finally:
        stop_requested.reset(token)
