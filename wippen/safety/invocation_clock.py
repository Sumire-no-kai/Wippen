"""Use active command time for every deadline owned by a broker invocation."""

import asyncio
from contextlib import asynccontextmanager
from time import monotonic


class InvocationClock:
    """Freeze logical time while the command's owner asks for approval."""

    def __init__(self):
        self._paused_at = None
        self._paused_seconds = 0.0
        self._timeouts = {}

    def now(self):
        # The command thread reads this after the broker thread has finished
        # pausing or resuming. Both use the system's monotonic clock.
        current = monotonic() if self._paused_at is None else self._paused_at
        return current - self._paused_seconds

    @asynccontextmanager
    async def until(self, deadline):
        when = deadline + self._paused_seconds if self._paused_at is None else None
        async with asyncio.timeout_at(when) as timeout:
            self._timeouts[timeout] = deadline
            try:
                yield
            finally:
                del self._timeouts[timeout]

    async def pause(self):
        self._paused_at = monotonic()
        for timeout in self._timeouts:
            when = timeout.when()
            if not timeout.expired() and when is not None and when > self._paused_at:
                timeout.reschedule(None)

    async def resume(self):
        spent = monotonic() - self._paused_at
        self._paused_seconds += spent
        self._paused_at = None
        for timeout, deadline in self._timeouts.items():
            if not timeout.expired():
                timeout.reschedule(deadline + self._paused_seconds)
        return round(spent * 1_000_000_000)
