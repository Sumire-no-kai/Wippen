"""Admit one configured HTTP(S) origin and keep its HTTP client on the broker."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit

from anyio import CancelScope
import httpx2

from .outbound_broker import OutboundBroker
from .outbound_policy import Destination, EndpointGrant


@dataclass(frozen=True)
class RemoteOrigin:
    scheme: str
    destination: Destination

    @classmethod
    def from_url(cls, url, *, approval=False):
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("Use an HTTP(S) destination with a host and port.")
        if approval and (parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("A remote MCP approval must name exactly one HTTP(S) origin.")
        port = parsed.port
        return cls(parsed.scheme, Destination(parsed.hostname, port if port is not None else (
            443 if parsed.scheme == "https" else 80
        )))

    def __str__(self):
        host = self.destination.host
        authority = f"[{host}]" if ":" in host else host
        return f"{self.scheme}://{authority}:{self.destination.port}"

    def grant(self, deadline):
        # Only an expressly approved IP literal names a private address. A
        # hostname approval does not carry through to a private DNS answer.
        try:
            private_addresses = frozenset({ip_address(self.destination.host)})
        except ValueError:
            private_addresses = frozenset()
        return EndpointGrant(self.destination, deadline, private_addresses, loopback_only=self.destination.local_name)


POLICY_DENIALS = frozenset({"address_denied", "ungranted", "invalid_or_expired_grant", "refused"})


class RemoteDestinationDenied(httpx2.ConnectError):
    """Broker rejection safe to surface in a transport diagnostic."""

    def __init__(self, outcome):
        super().__init__("The remote destination was denied by network policy.")
        self.outcome = outcome


class _ScopedResponse(httpx2.AsyncByteStream):
    """Keep the operation's route alive only until its response is closed."""

    def __init__(self, stream, resources):
        self.stream = stream
        self.resources = resources

    async def __aiter__(self):
        async for data in self.stream:
            yield data

    async def aclose(self):
        with CancelScope(shield=True):
            await self.resources.aclose()


class ApprovedRemoteTransport(httpx2.AsyncBaseTransport):
    """Forward exchanges through a checked route while preserving origin TLS."""

    def __init__(self, origin, timeout):
        self.origin = origin
        self.timeout = timeout

    async def handle_async_request(self, request):
        try:
            allowed = RemoteOrigin.from_url(str(request.url)) == self.origin
        except ValueError:
            allowed = False
        if not allowed:
            raise httpx2.ConnectError("The requested origin is outside the remote MCP approval.")
        deadline = asyncio.get_running_loop().time() + self.timeout
        grant = self.origin.grant(deadline)

        denial = None

        def audit(event):
            nonlocal denial
            if event.outcome in POLICY_DENIALS:
                denial = event.outcome

        async with AsyncExitStack() as resources:
            broker = await resources.enter_async_context(OutboundBroker(audit=audit))
            host, port = await resources.enter_async_context(broker.invocation("mcp", deadline=deadline, grants=(grant,)))
            transport = await resources.enter_async_context(httpx2.AsyncHTTPTransport(
                proxy=f"http://{host}:{port}", trust_env=False,
            ))
            # Cancellation still closes the response, proxy and origin socket.
            try:
                response = await transport.handle_async_request(request)
            except BaseException as exc:
                with CancelScope(shield=True):
                    await resources.aclose()
                if denial is not None and isinstance(exc, Exception):
                    raise RemoteDestinationDenied(denial) from None
                raise
            stream = response.stream
            resources.push_async_callback(stream.aclose)
            if denial is not None:
                raise RemoteDestinationDenied(denial)
            response.stream = _ScopedResponse(stream, resources.pop_all())
            return response
