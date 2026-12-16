"""Admit one configured HTTP(S) origin and keep its HTTP client on the broker."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit

from anyio import CancelScope, fail_after
import httpcore2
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
# Leave room for a supported 20 MB image, its base64 encoding, and the JSON envelope.
_RESPONSE_LIMIT = 32 * 1024 * 1024
RESPONSE_LIMIT_ERROR = "The remote MCP response exceeded the response size limit."
RESPONSE_ENCODING_ERROR = "The remote MCP response did not use identity encoding."


class RemoteDestinationDenied(httpx2.ConnectError):
    """Broker rejection safe to surface in a transport diagnostic."""

    def __init__(self, outcome):
        super().__init__("The remote destination was denied by network policy.")
        self.outcome = outcome


class _RouteBackend(httpcore2.AnyIOBackend):
    """Dial only broker-approved numeric addresses and let HTTP Core verify TLS."""

    def __init__(self, resolve, timeout):
        self.resolve = resolve
        self.timeout = timeout

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (self.timeout if timeout is None else timeout)
        try:
            with fail_after(max(0, deadline - loop.time())):
                addresses = await self.resolve(Destination(host, port), deadline)
                if not addresses:
                    raise RemoteDestinationDenied("address_denied")
                for address in addresses:
                    try:
                        return await super().connect_tcp(
                            str(address), port, deadline - loop.time(), local_address, socket_options,
                        )
                    except httpcore2.ConnectError:
                        # The connection has not carried an HTTP request yet.
                        continue
        except TimeoutError as exc:
            raise httpcore2.ConnectTimeout("The remote destination did not connect in time.") from exc
        raise httpcore2.ConnectError("The approved remote address did not accept a connection.")


class _ResponseStream(httpx2.AsyncByteStream):
    """Adapt the pool's response stream to the client transport interface."""

    def __init__(self, stream, *, limit: int | None, encoding: str):
        self.stream = stream
        self.limit = limit
        self.encoding = encoding

    async def __aiter__(self):
        try:
            # Reject unexpected compression before HTTPX can expand a chunk.
            if self.encoding not in ("", "identity"):
                raise httpx2.StreamError(RESPONSE_ENCODING_ERROR)
            received = 0
            async for data in self.stream:
                received += len(data)
                if self.limit is not None and received > self.limit:
                    raise httpx2.StreamError(RESPONSE_LIMIT_ERROR)
                yield data
        except httpx2.StreamError:
            with CancelScope(shield=True):
                await self.aclose()
            raise
        except httpcore2.TimeoutException as exc:
            raise httpx2.ReadTimeout("Timed out reading the remote MCP response.") from exc
        except (httpcore2.NetworkError, httpcore2.ProtocolError) as exc:
            raise httpx2.ReadError("Could not finish reading the remote MCP response.") from exc

    async def aclose(self):
        await self.stream.aclose()


class ApprovedRemoteTransport(httpx2.AsyncBaseTransport):
    """Keep a private broker route and HTTP pool until the MCP server closes."""

    def __init__(self, origin, timeout):
        self.origin = origin
        self.timeout = timeout
        self._resources = AsyncExitStack()
        self._pool = None

    async def __aenter__(self):
        async with AsyncExitStack() as resources:
            broker = await resources.enter_async_context(OutboundBroker())
            resolve = await resources.enter_async_context(broker.connection_route(self.origin.grant))
            self._pool = await resources.enter_async_context(httpcore2.AsyncConnectionPool(
                ssl_context=httpx2.create_ssl_context(trust_env=False),
                network_backend=_RouteBackend(resolve, self.timeout),
                keepalive_expiry=None,
            ))
            self._resources = resources.pop_all()
        return self

    async def aclose(self):
        self._pool = None
        with CancelScope(shield=True):
            await self._resources.aclose()

    async def handle_async_request(self, request):
        try:
            allowed = RemoteOrigin.from_url(str(request.url)) == self.origin
        except ValueError:
            allowed = False
        if not allowed:
            raise httpx2.ConnectError("The requested origin is outside the remote MCP approval.")
        pool = self._pool
        if pool is None:
            raise httpx2.ConnectError("The approved remote MCP route is closed.")
        extensions = dict(request.extensions)
        if request.method == "GET":
            # The SDK uses GET for the server's event stream. It can sit idle
            # until the session ends. DNS, connection setup and RPCs stay bounded.
            extensions["timeout"] = {**extensions.get("timeout", {}), "read": None}
        headers = request.headers.copy()
        headers["accept-encoding"] = "identity"
        req = httpcore2.Request(
            method=request.method,
            url=httpcore2.URL(
                scheme=request.url.raw_scheme, host=request.url.raw_host,
                port=request.url.port, target=request.url.raw_path,
            ),
            headers=headers.raw, content=request.stream, extensions=extensions,
        )
        try:
            response = await pool.handle_async_request(req)
        except RemoteDestinationDenied:
            raise
        except httpcore2.TimeoutException as exc:
            raise httpx2.TimeoutException("The remote MCP request timed out.") from exc
        except (httpcore2.NetworkError, httpcore2.ProtocolError) as exc:
            raise httpx2.TransportError("The remote MCP exchange failed.") from exc
        response_headers = httpx2.Headers(response.headers)
        content_type = response_headers.get("content-type", "").partition(";")[0].strip().lower()
        # The SDK bounds individual SSE events. Only its successful streaming
        # responses may remain open without a total body limit.
        event_stream = (request.method in ("GET", "POST") and 200 <= response.status < 300
                        and content_type == "text/event-stream")
        return httpx2.Response(
            response.status, headers=response_headers, stream=_ResponseStream(
                response.stream, limit=None if event_stream else _RESPONSE_LIMIT,
                encoding=response_headers.get("content-encoding", "").strip().lower(),
            ),
            extensions=response.extensions,
        )
