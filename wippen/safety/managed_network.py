"""Bridge asynchronous broker connections to the session's synchronous UI."""

import asyncio
from base64 import b64encode
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, replace
from ipaddress import ip_address
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from secrets import token_urlsafe
from threading import Thread

from .invocation_clock import InvocationClock
from .outbound_broker import BrokerEvent, OutboundBroker
from .outbound_policy import Destination, EndpointGrant

# A command that runs Git or an SSH client, or output that shows a failed
# lookup, a refused connection or an SSH or git:// remote.
_TRANSPORT_COMMAND = re.compile(r"(?:^|[\s;&|(`/])(?:git|ssh|scp|sftp)(?=$|[\s;&|)`])")
_TRANSPORT_FAILURE = re.compile(
    r"resolve host|name resolution|nodename nor servname|name or service not known|"
    r"connection refused|network is unreachable|ssh:|git@|git://",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NetworkRequest:
    call_id: str
    directory: Path
    destination: Destination
    tool: str = "run_command"
    human_only: bool = False
    # What an approval for one invocation covers, as the prompt names it.
    once: str = "this invocation"


class NetworkSession:
    """Own the broker and remembered destinations for one live session."""

    def __init__(self, *, choose=None, record=None, preapproved=(), require_human=lambda: False):
        self.choose = choose
        self.record = record
        self.require_human = require_human
        self.preapproved = frozenset(preapproved)
        self._remembered = set()
        self._routes = set()
        self._loop = None
        self._thread = None
        self._hinted = False

    def forget(self):
        self._remembered.clear()

    def new_session(self):
        self.forget()
        self._hinted = False

    def transport_hint(self, command, output):
        """Explain the HTTP(S)-only route once per session, after a failure that involved a network transport.

        A failed command that only met a filesystem boundary gets no hint.
        """
        if self._hinted or not (_TRANSPORT_COMMAND.search(command) or _TRANSPORT_FAILURE.search(output)):
            return None
        self._hinted = True
        return "Confined network access uses HTTP(S). For Git, use an HTTPS URL instead of SSH or git://."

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
    def command(self, call_id, directory, roots, deadline, notify, *, grants=(), report_approval_wait=None, tool="run_command",
                on_connected=None, once="this invocation"):
        invocation = _CommandNetwork(self, call_id, directory, roots, deadline, notify, grants, report_approval_wait, tool,
                                     on_connected, once)
        self._routes.add(invocation)
        try:
            yield invocation
        finally:
            self._routes.discard(invocation)
            invocation.close()

    def close_connections(self):
        """Close every open relay when the context becomes marked.

        An MCP server keeps its route and process. Data it sends after this
        needs a new connection, which the broker decides under the marker.
        """
        for route in tuple(self._routes):
            route.close_connections()


class _CommandNetwork:
    def __init__(self, session, call_id, directory, roots, deadline, notify, grants, report_approval_wait, tool,
                 on_connected, once):
        self.session = session
        self.call_id = call_id
        # The tool call a long-lived route is serving, if any. See call().
        self.active_call = None
        self.tool = tool
        self.once = once
        self.on_connected = on_connected
        self.directory = directory
        self.scope = roots
        self.deadline = deadline
        self.clock = InvocationClock()
        self.report_approval_wait = report_approval_wait
        self.notify = notify
        self.events = SimpleQueue()
        self.remember = set()
        self.explicit = tuple(grants)
        self.context = None
        self.broker = None
        self.password = None

    def remaining(self):
        return float("inf") if self.deadline is None else self.deadline - self.clock.now()

    def open(self, listener=None, *, authenticate=False):
        """Accept from the host loopback or an already isolated Linux listener."""
        authorization = None
        if authenticate:
            self.password = token_urlsafe(24)
            authorization = b"Basic " + b64encode(f"wippen:{self.password}".encode("ascii"))

        async def start():
            grants = list(self.explicit)
            for destination in self.session.preapproved:
                try:
                    private_addresses = frozenset({ip_address(destination.host)})
                except ValueError:
                    private_addresses = frozenset()
                grants.append(EndpointGrant(
                    destination, self.deadline, private_addresses, loopback_only=destination.local_name, by="preapproved",
                ))
            grants.extend(
                EndpointGrant(destination, self.deadline, by="user", scope="remembered_session")
                for scope, destination in self.session._remembered if scope == self.scope
                if destination not in self.session.preapproved
            )
            broker = self.broker = OutboundBroker(audit=self._audit)
            context = broker.invocation(
                self.call_id, deadline=self.deadline, grants=grants,
                approve=self._ask if self.session.choose is not None else None,
                listener=listener, authorization=authorization, clock=self.clock, require_human=self.session.require_human,
            )
            endpoint = await context.__aenter__()
            self.context = context
            return endpoint

        return self.session._run(start())

    def _audit(self, event):
        # The broker thread calls this as it decides. A decision made while a
        # tool call is in progress belongs to that call.
        active = self.active_call
        self.events.put(event if active is None else replace(event, scope=active))

    @contextmanager
    def call(self, call_id):
        """Serve one tool call on a long-lived route, such as an MCP server's.

        The call's ID labels its connection records, and the answers it
        received end with it. Records outside a call keep the route's own ID.
        """
        self.active_call = call_id
        try:
            yield
        finally:
            try:
                self.end_call()
            finally:
                self.active_call = None

    def end_call(self):
        """End the answers given for the current call. Discovery ends its own scope this way too."""
        if self.broker is not None:
            self.session._run(self.broker.end_call())
        self.pump(closing=True)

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
                if item.outcome == "allowed" and self.on_connected is not None:
                    self.on_connected()
                if item.outcome == "human_required":
                    self.notify("Untrusted context requires interactive approval for outbound connections in each invocation.")
                if item.outcome == "allowed" and item.destination in self.remember:
                    self.session._remembered.add((self.scope, item.destination))
                    self.remember.discard(item.destination)
                if self.session.record is not None:
                    self.session.record(item)
                continue
            destination, response = item
            if closing or response.done() or self.remaining() <= 0:
                # Refuse rather than leave the connection waiting for a
                # question nobody will be asked.
                response.cancel()
                continue
            self.session._run(self.clock.pause())
            try:
                human_only = self.session.require_human()
                choice = self.session.choose(NetworkRequest(
                    self.active_call or self.call_id, self.directory, destination, self.tool, human_only, self.once,
                ))
                if human_only and choice != "once":
                    choice = "deny"
            finally:
                waited = self.session._run(self.clock.resume())
                if self.report_approval_wait is not None:
                    self.report_approval_wait(waited)
            if response.cancelled() or self.remaining() <= 0:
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
            scope = {"once": "once", "remember": "session"}.get(choice)
            response.set_result(EndpointGrant(destination, self.deadline, by="user", scope=scope) if scope else None)

    def close_connections(self):
        """End this route's relays and its answers for one tool invocation."""
        if self.broker is not None:
            self.session._run(self.broker.close_connections())
        self.pump(closing=True)

    def close(self):
        if self.context is not None:
            self.session._run(self.context.__aexit__(None, None, None))
        self.pump(closing=True)
