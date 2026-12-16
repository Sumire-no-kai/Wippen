"""Session-owned, invocation-scoped HTTP and CONNECT listeners."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import math
import socket

from anyio import fail_after

from .invocation_clock import InvocationClock
from .outbound_http import ProxyAuthorizationRequired, ProxyRequest, parse_request
from .outbound_policy import Address, Destination, EndpointGrant, decide_destination, numeric_address

_BUFFER_SIZE = 65536
_MAX_CLIENTS = 32
Resolver = Callable[[Destination], Awaitable[tuple[Address, ...]]]
Approval = Callable[[Destination], Awaitable[EndpointGrant | None]]


@dataclass(frozen=True)
class BrokerEvent:
    scope: str
    destination: Destination
    outcome: str
    by: str
    grant_scope: str | None = None


class _Rejected(Exception):
    def __init__(self, outcome: str, status: bytes = b"403 Forbidden"):
        self.outcome = outcome
        self.status = status


class _Client(asyncio.StreamReaderProtocol):
    def __init__(self, reader, connected):
        super().__init__(reader, connected)
        self.lost = asyncio.Event()
        self.waiting = False
        # Admitted by an approval for one invocation, which on a long-lived
        # route ends with the current tool call.
        self.call_scoped = False
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        super().connection_made(transport)

    def connection_lost(self, exc):
        self.lost.set()
        super().connection_lost(exc)

    def eof_received(self):
        self.lost.set()
        return super().eof_received()

    def data_received(self, data):
        super().data_received(data)
        self.check_pending_buffer()

    def check_pending_buffer(self):
        # Backpressure can hide peer EOF after the stream pauses. Close this
        # pending client at that limit so an approval cannot revive it.
        if self.waiting and self.transport is not None and not self.transport.is_reading():
            self.lost.set()
            self.transport.abort()


def _consume_approval(task):
    # A trusted UI callback can finish after cancellation. The abandoned task
    # has no path to the invocation's grant table or to its client connection.
    if not task.cancelled():
        task.exception()


async def _resolve(destination: Destination) -> tuple[Address, ...]:
    records = await asyncio.get_running_loop().getaddrinfo(
        destination.host, destination.port, type=socket.SOCK_STREAM,
    )
    return tuple(numeric_address(record[4][0]) for record in records)


async def _destination_addresses(destination: Destination, resolve: Resolver) -> tuple[Address, ...]:
    try:
        address = numeric_address(destination.host)
    except ValueError:
        return await resolve(destination)
    return (address,)


async def _dial(addresses: tuple[Address, ...], port: int):
    loop = asyncio.get_running_loop()
    for address in addresses:
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            # This numeric address came from the trusted resolution and policy.
            # A second DNS lookup could select an address we never checked.
            await loop.sock_connect(sock, (str(address), port))
            return await asyncio.open_connection(sock=sock)
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise OSError("No permitted endpoint could be reached.")


async def _copy(reader, writer, length=None):
    while length is None or length:
        data = await reader.read(_BUFFER_SIZE if length is None else min(length, _BUFFER_SIZE))
        if not data:
            if length:
                raise ConnectionError("The request body ended before its declared length.")
            break
        writer.write(data)
        await writer.drain()
        if length is not None:
            length -= len(data)


async def _tunnel(reader, writer, remote_reader, remote_writer):
    async def relay(source, target):
        await _copy(source, target)
        if target.can_write_eof():
            target.write_eof()

    tasks = [asyncio.create_task(relay(reader, remote_writer)),
             asyncio.create_task(relay(remote_reader, writer))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class _Invocation:
    def __init__(self, scope, deadline, grants, approve, resolve, audit, authorization, clock, require_human):
        self.scope = scope
        self.deadline = deadline
        self.clock = clock
        self.grants = {grant.destination: grant for grant in grants}
        self.approvals: dict[Destination, tuple[asyncio.Task[EndpointGrant], set[_Client]]] = {}
        # A marked context keeps its answers apart from the grants above. They
        # last until close_connections() ends the current tool invocation.
        self.human_grants: dict[Destination, EndpointGrant] = {}
        self.human_approvals: dict[Destination, tuple[asyncio.Task[EndpointGrant], set[_Client]]] = {}
        self.approve = approve
        self.require_human = require_human
        self.resolve = resolve
        self.audit = audit
        self.authorization = authorization
        self.clients = {}
        self.server = None
        self.closed = False
        self.loop = asyncio.get_running_loop()

    async def start(self, listener):
        def factory():
            reader = asyncio.StreamReader(limit=_BUFFER_SIZE)
            return _Client(reader, self.connected)

        if listener is None:
            self.server = await self.loop.create_server(factory, "127.0.0.1", 0)
        else:
            self.server = await self.loop.create_server(factory, sock=listener)
        return self.server.sockets[0].getsockname()[:2]

    def connected(self, reader, writer):
        if self.closed or self.clock.now() >= self.deadline or len(self.clients) >= _MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self.serve(reader, writer))
        self.clients[task] = writer
        task.add_done_callback(self.finished)

    def finished(self, task):
        self.clients.pop(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            # Report failures from trusted callbacks without exposing their
            # exception messages, arguments or captured request data.
            self.loop.call_exception_handler({"message": f"Outbound broker handler failed ({type(error).__name__})."})

    async def close(self):
        self.closed = True
        self.server.close()
        await self.close_connections()
        await self.server.wait_closed()

    async def close_connections(self):
        """End every open relay and the answers given for one tool invocation.

        The listener stays open for a long-lived client, such as an MCP
        server, but its next connection is decided as if it were the first.
        """
        await self._abort(lambda _client: True)
        for approval, _ in self.human_approvals.values():
            approval.cancel()
        self.human_approvals.clear()
        self.human_grants.clear()

    async def end_call(self):
        """End the answers a long-lived route received during one tool call.

        An approval for one invocation and a refusal apply to the current
        call only. Relays admitted by such an approval close with it, as do
        clients still waiting for an answer. Preapproved and remembered
        destinations keep their relays. In a marked context every relay
        closes, because each call needs its own answers.
        """
        if self.require_human():
            await self.close_connections()
        else:
            await self._abort(lambda client: client.call_scoped or client.waiting)
        for approval, _ in self.approvals.values():
            approval.cancel()
        self.approvals.clear()
        self.grants = {destination: grant for destination, grant in self.grants.items() if grant.scope != "once"}

    async def _abort(self, selected):
        clients = tuple((task, writer) for task, writer in self.clients.items()
                        if selected(writer.transport.get_protocol()))
        for task, writer in clients:
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*(task for task, _ in clients), return_exceptions=True)

    def record(self, destination, outcome, grant=None):
        if self.audit is not None:
            if grant is not None:
                by, scope = grant.by, grant.scope
            else:
                by = ("user" if outcome == "refused" else
                      "policy" if outcome in {"ungranted", "address_denied", "invalid_or_expired_grant", "human_required"} else "broker")
                scope = None
            self.audit(BrokerEvent(self.scope, destination, outcome, by, scope))

    async def request_grant(self, destination, clients, pending, *, forced, existing):
        try:
            grant = await self.approve(destination)
        except Exception:
            raise _Rejected("approval_failed", b"503 Service Unavailable") from None
        now = self.clock.now()
        if self.closed or not any(not client.lost.is_set() for client in clients):
            current = pending.get(destination)
            if current is not None and current[1] is clients:
                del pending[destination]
            raise _Rejected("abandoned")
        if now >= self.deadline:
            raise _Rejected("expired", b"408 Request Timeout")
        if grant is None:
            raise _Rejected("refused")
        if forced and (grant.by != "user" or grant.scope != "once"):
            raise _Rejected("human_required")
        if forced and existing is not None:
            # The prompt cannot expand an existing private-address ceiling.
            grant = replace(grant, private_addresses=existing.private_addresses,
                            loopback_only=existing.loopback_only, expires_at=existing.expires_at)
        if decide_destination(destination, grant, None, now=now).effect != "allow":
            raise _Rejected("invalid_or_expired_grant")
        # Approval belongs to the invocation, even when DNS or a dial fails.
        (self.human_grants if forced else self.grants)[destination] = grant
        return grant

    async def wait_for_approval(self, destination, client: _Client, *, forced=False, existing=None):
        if self.approve is None:
            raise _Rejected("human_required" if forced else "ungranted")
        client.waiting = True
        client.check_pending_buffer()
        disconnected = asyncio.create_task(client.lost.wait())

        pending = self.human_approvals if forced else self.approvals
        shared = pending.get(destination)
        if shared is None:
            clients = {client}
            approval = asyncio.create_task(
                self.request_grant(destination, clients, pending, forced=forced, existing=existing),
            )
            approval.add_done_callback(_consume_approval)
            pending[destination] = approval, clients
        else:
            approval, clients = shared
            clients.add(client)
        try:
            async with self.clock.until(self.deadline):
                done, _ = await asyncio.wait((disconnected, approval), return_when=asyncio.FIRST_COMPLETED)
            if client.lost.is_set() or self.closed:
                raise _Rejected("abandoned")
            if approval not in done or self.clock.now() >= self.deadline:
                raise _Rejected("expired", b"408 Request Timeout")
            try:
                return approval.result()
            except asyncio.CancelledError:
                raise _Rejected("abandoned") from None
        finally:
            client.waiting = False
            disconnected.cancel()
            clients.discard(client)
            if not clients and not approval.done():
                # Only the last departing client can abandon the shared
                # question. A completed refusal stays cached for this run.
                if pending.get(destination, (None,))[0] is approval:
                    del pending[destination]
                approval.cancel()

    async def endpoint(self, request: ProxyRequest, client: _Client):
        destination = request.destination
        grant = self.grants.get(destination)
        if grant is not None and grant.expires_at is not None and self.clock.now() >= grant.expires_at:
            raise _Rejected("expired", b"408 Request Timeout")
        effect = decide_destination(destination, grant, None, now=self.clock.now()).effect
        if effect == "deny":
            raise _Rejected("address_denied")
        if self.require_human():
            # A marked context asks a person once per tool invocation and
            # destination. No earlier grant can stand in for that answer.
            grant = (self.human_grants.get(destination)
                     or await self.wait_for_approval(destination, client, forced=True, existing=grant))
        elif effect == "ask":
            grant = await self.wait_for_approval(destination, client)
        assert grant is not None
        client.call_scoped = grant.scope == "once"
        deadline = self.deadline if grant.expires_at is None else min(self.deadline, grant.expires_at)
        if client.lost.is_set() or self.closed:
            raise _Rejected("abandoned")
        async with self.clock.until(deadline):
            resolved = await _destination_addresses(destination, self.resolve)
        decision = decide_destination(destination, grant, resolved, now=self.clock.now())
        if decision.effect != "allow":
            raise _Rejected("address_denied")
        if client.lost.is_set() or self.closed:
            raise _Rejected("abandoned")
        async with self.clock.until(deadline):
            upstream = await _dial(decision.addresses, destination.port)
        if client.lost.is_set() or self.closed or self.clock.now() >= deadline:
            upstream[1].close()
            raise _Rejected("abandoned" if client.lost.is_set() or self.closed else "expired")
        return upstream[0], upstream[1], deadline, grant

    async def serve(self, reader, writer):
        request = None
        remote_writer = None
        client = writer.transport.get_protocol()
        started = False
        try:
            try:
                async with self.clock.until(self.deadline):
                    head = await reader.readuntil(b"\r\n\r\n")
                request = parse_request(head, self.authorization)
            except ProxyAuthorizationRequired:
                writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                             b'Proxy-Authenticate: Basic realm="Wippen"\r\n'
                             b'Connection: close\r\nContent-Length: 0\r\n\r\n')
                return
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                raise _Rejected("invalid_request", b"400 Bad Request") from None
            remote_reader, remote_writer, deadline, grant = await self.endpoint(request, client)
            self.record(request.destination, "allowed", grant)
            started = True
            async with self.clock.until(deadline):
                await self.forward(request, reader, writer, remote_reader, remote_writer)
        except _Rejected as exc:
            if request is not None:
                self.record(request.destination, exc.outcome)
            if not client.lost.is_set():
                self.respond(writer, exc.status)
        except asyncio.TimeoutError:
            if request is not None:
                self.record(request.destination, "expired")
            if started:
                writer.transport.abort()
                remote_writer.transport.abort()
            else:
                self.respond(writer, b"408 Request Timeout")
        except (OSError, ValueError):
            # A connection already recorded as allowed has no second outcome.
            # A reset then only ends that relay, as a client closing it would.
            # Expiry above stays recorded because the broker enforces it.
            if not started:
                if request is not None:
                    self.record(request.destination, "upstream_failed")
                self.respond(writer, b"502 Bad Gateway")
        except asyncio.CancelledError:
            # Closing the route ends an allowed relay in the same way.
            if request is not None and not started:
                self.record(request.destination, "cancelled")
            if remote_writer is not None:
                remote_writer.transport.abort()
            raise
        finally:
            if remote_writer is not None:
                remote_writer.close()
            writer.close()

    @staticmethod
    def respond(writer, status):
        writer.write(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")

    @staticmethod
    async def forward(request, reader, writer, remote_reader, remote_writer):
        if request.forward is None:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await _tunnel(reader, writer, remote_reader, remote_writer)
        else:
            remote_writer.write(request.forward)
            await remote_writer.drain()
            await _copy(reader, remote_writer, request.content_length)
            await _copy(remote_reader, writer)


class OutboundBroker:
    """Own invocation listeners on one event loop for the lifetime of a session."""

    def __init__(self, *, resolve: Resolver = _resolve, audit: Callable[[BrokerEvent], None] | None = None):
        self._resolve = resolve
        self._audit = audit
        self._invocations: set[_Invocation] = set()
        self._closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self._closed = True
        await asyncio.gather(*(invocation.close() for invocation in tuple(self._invocations)))

    async def close_connections(self):
        await asyncio.gather(*(invocation.close_connections() for invocation in tuple(self._invocations)))

    async def end_call(self):
        await asyncio.gather(*(invocation.end_call() for invocation in tuple(self._invocations)))

    @asynccontextmanager
    async def connection_route(self, renew: Callable[[float], EndpointGrant]):
        """Give one trusted client a private resolver scoped to its connection.

        A fresh grant bounds each dial. The owning client closes its connection
        pool before releasing this scope, so idle streams need no dial timer.
        """
        active = True
        now = asyncio.get_running_loop().time

        async def addresses(destination: Destination, deadline: float) -> tuple[Address, ...]:
            if not active or self._closed:
                return ()
            grant = renew(deadline)
            if decide_destination(destination, grant, None, now=now()).effect != "allow":
                return ()
            with fail_after(max(0, deadline - now())):
                resolved = await _destination_addresses(destination, self._resolve)
            if not active or self._closed:
                return ()
            return decide_destination(destination, grant, resolved, now=now()).addresses

        try:
            yield addresses
        finally:
            active = False

    @asynccontextmanager
    async def invocation(
        self, scope: str, *, deadline: float | None, grants: Iterable[EndpointGrant] = (), approve: Approval | None = None,
        listener: socket.socket | None = None, authorization: bytes | None = None,
        clock: InvocationClock | None = None, require_human: Callable[[], bool] = lambda: False,
    ):
        """Expose a loopback address. The launcher must restrict who can reach it."""
        if self._closed:
            raise RuntimeError("The outbound broker is closed.")
        clock = clock if clock is not None else InvocationClock()
        if deadline is not None and (not math.isfinite(deadline) or clock.now() >= deadline):
            raise ValueError("An invocation deadline must be finite and in the future.")
        invocation = _Invocation(scope, math.inf if deadline is None else deadline, grants, approve, self._resolve, self._audit, authorization, clock, require_human)
        endpoint = await invocation.start(listener)
        self._invocations.add(invocation)
        try:
            if self._closed:
                raise RuntimeError("The outbound broker is closed.")
            yield endpoint
        finally:
            await invocation.close()
            self._invocations.discard(invocation)
