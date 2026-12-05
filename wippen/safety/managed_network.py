"""Bridge asynchronous broker connections to the session's synchronous UI."""

import asyncio
from base64 import b64encode
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from secrets import token_urlsafe
from threading import Thread
from time import monotonic

from .outbound_broker import BrokerEvent, OutboundBroker
from .outbound_policy import Destination, EndpointGrant


@dataclass(frozen=True)
class NetworkRequest:
    call_id: str
    directory: Path
    destination: Destination
    tool: str = "run_command"


class NetworkSession:
    """Own the broker and remembered destinations for one live session."""

    def __init__(self, *, choose=None, record=None):
        self.choose = choose
        self.record = record
        self._remembered = set()
        self._loop = None
        self._thread = None

    def forget(self):
        self._remembered.clear()

    def close(self):
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()
            self._loop = self._thread = None
        self.forget()

    def _run(self, coroutine):
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = Thread(target=self._loop.run_forever, name="wippen-network")
            self._thread.start()
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    @contextmanager
    def command(self, call_id, directory, roots, deadline, notify, *, grants=()):
        invocation = _CommandNetwork(self, call_id, directory, roots, deadline, notify, grants)
        try:
            yield invocation
        finally:
            invocation.close()


class _CommandNetwork:
    def __init__(self, session, call_id, directory, roots, deadline, notify, grants):
        self.session = session
        self.call_id = call_id
        self.directory = directory
        self.scope = (directory, roots)
        self.deadline = deadline
        self.notify = notify
        self.events = SimpleQueue()
        self.remember = set()
        self.explicit = tuple(grants)
        self.context = None
        self.password = None

    def open(self, listener=None, *, authenticate=False):
        """Accept from the host loopback or an already isolated Linux listener."""
        authorization = None
        if authenticate:
            self.password = token_urlsafe(24)
            authorization = b"Basic " + b64encode(f"wippen:{self.password}".encode("ascii"))

        async def start():
            grants = self.explicit + tuple(
                EndpointGrant(destination, self.deadline)
                for scope, destination in self.session._remembered if scope == self.scope
            )
            broker = OutboundBroker(audit=self.events.put)
            context = broker.invocation(
                self.call_id, deadline=self.deadline, grants=grants,
                approve=self._ask if self.session.choose is not None else None,
                listener=listener, authorization=authorization,
            )
            endpoint = await context.__aenter__()
            self.context = context
            return endpoint

        return self.session._run(start())

    async def _ask(self, destination):
        response = Future()
        self.events.put((destination, response))
        # Closing an abandoned connection cancels this future. A UI answer
        # cannot reopen the stream or authorize a later connection.
        try:
            return await asyncio.wrap_future(response)
        finally:
            response.cancel()

    def pump(self, *, closing=False):
        """Handle approvals and diagnostics on the command's owning thread."""
        while True:
            try:
                item = self.events.get_nowait()
            except Empty:
                return
            if isinstance(item, BrokerEvent):
                if item.outcome == "allowed" and item.destination in self.remember:
                    self.session._remembered.add((self.scope, item.destination))
                    self.remember.discard(item.destination)
                if self.session.record is not None:
                    self.session.record(item)
                continue
            destination, response = item
            if closing or response.done() or monotonic() >= self.deadline:
                continue
            choice = self.session.choose(NetworkRequest(self.call_id, self.directory, destination))
            if response.cancelled() or monotonic() >= self.deadline:
                if choice != "deny":
                    self.notify("The connection was approved too late. The command was not rerun.")
                continue
            # The future is shared with the broker thread. Claim it atomically
            # against cancellation before publishing a reply.
            if not response.set_running_or_notify_cancel():
                if choice != "deny":
                    self.notify("The connection was approved too late. The command was not rerun.")
                continue
            if choice == "remember":
                self.remember.add(destination)
            response.set_result(EndpointGrant(destination, self.deadline) if choice in {"once", "remember"} else None)

    def close(self):
        if self.context is not None:
            self.session._run(self.context.__aexit__(None, None, None))
        self.pump(closing=True)
