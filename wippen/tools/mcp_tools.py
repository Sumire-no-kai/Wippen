"""Publish a fixed session snapshot of tools from eligible MCP servers."""

import json
import logging
import os
import re
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, wait
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Event

import httpx2
from anyio import EndOfStream, Event as AsyncEvent, fail_after
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from anyio.from_thread import BlockingPortal, start_blocking_portal
from jsonschema import SchemaError
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from mcp.types import CONNECTION_CLOSED, PARSE_ERROR, REQUEST_TIMEOUT, CallToolResult, ImageContent, TextContent

from ..config import MCPServerConfig
from ..core.attachments import ContentBlock, ImageBlock, TextBlock, text_projection
from ..core.messages import ModelError
from ..core.saved_outputs import begin_capture, complete_capture, redact_text
from ..core.tool_registry import MCP_TOOL_PREFIX, Tool, ToolDefinition, ToolError, ToolRegistry
from ..safety.remote_endpoint import (
    ApprovedRemoteTransport, POLICY_DENIALS, RESPONSE_ENCODING_ERROR, RESPONSE_LIMIT_ERROR,
    RemoteDestinationDenied, RemoteOrigin,
)
from .attachments import ATTACHMENT_LIMIT, image_from_bytes
from .workspace import TEXT_LIMIT

_SERVER_TIMEOUT = 15.0
_TOOL_NAME_LIMIT = 64
MCPEvent = dict[str, str | int]
_UNKNOWN_OUTCOME = ("The outcome is unknown. "
                    "Check the external service with a read-only lookup before repeating any write.")


@dataclass
class _Delivery:
    """Whether the transport accepted one tool call's request."""

    sent: bool = False


# Each tool call runs as its own task on the portal's event loop, and the SDK
# writes the request from that task. The writer marks the delivery found here.
_call_delivery: ContextVar[_Delivery | None] = ContextVar("_call_delivery", default=None)


def _tool_name(server: str, name: str) -> str:
    """Use a stable server namespace without overflowing provider name limits."""
    original = f"{MCP_TOOL_PREFIX}{server}__{name}"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", original)
    if safe != original or len(safe) > _TOOL_NAME_LIMIT:
        digest = sha256(original.encode()).hexdigest()[:12]
        return f"{safe[:_TOOL_NAME_LIMIT - len(digest) - 1]}_{digest}"
    return safe


def _failure(exc: Exception) -> str:
    """Identify timeouts and disconnects without forwarding transport diagnostics."""
    if isinstance(exc, RemoteDestinationDenied):
        return exc.outcome
    if isinstance(exc, (TimeoutError, httpx2.TimeoutException)):
        return "timeout"
    if isinstance(exc, MCPError):
        if exc.code == REQUEST_TIMEOUT:
            return "timeout"
        if exc.code == CONNECTION_CLOSED:
            return "connection_closed"
        # The pinned SDK turns body-stream failures into a JSON-RPC parse error.
        # Recognize only our fixed diagnostics and never pass on response data.
        if exc.code == PARSE_ERROR:
            if exc.message == f"Failed to parse JSON response: {RESPONSE_LIMIT_ERROR}":
                return "response_too_large"
            if exc.message == f"Failed to parse JSON response: {RESPONSE_ENCODING_ERROR}":
                return "unsupported_response_encoding"
    for failure in getattr(exc, "exceptions", ()):
        if isinstance(failure, Exception):
            reason = _failure(failure)
            if reason in {"timeout", "connection_closed"} or reason in POLICY_DENIALS:
                return reason
    if isinstance(exc, (OSError, ValueError, SchemaError, MCPError, RuntimeError)):
        return type(exc).__name__
    return "transport_error"


class _StdioReader(ObjectReceiveStream[SessionMessage | Exception]):
    """Record peer EOF without consuming an additional message or RPC."""

    def __init__(self, source: ObjectReceiveStream, disconnected: Event):
        self.source = source
        self.disconnected = disconnected

    async def receive(self) -> SessionMessage | Exception:
        try:
            return await self.source.receive()
        except EndOfStream:
            self.disconnected.set()
            raise

    async def aclose(self) -> None:
        await self.source.aclose()


class _RequestWriter(ObjectSendStream[SessionMessage]):
    """Record that the transport accepted a tool call's request.

    From then on the server may act on it, whatever fails afterwards. A call
    that fails before that point is known never to have reached the server.
    """

    def __init__(self, target: ObjectSendStream[SessionMessage]):
        self.target = target

    async def send(self, item: SessionMessage) -> None:
        await self.target.send(item)
        if (delivery := _call_delivery.get()) is not None:
            delivery.sent = True

    async def aclose(self) -> None:
        await self.target.aclose()


@asynccontextmanager
async def _connect(server: MCPServerConfig, workdir: Path, timeout: float, disconnected: Event,
                   origin: RemoteOrigin | None, confined=None):
    """Keep each transport in one async task for the life of its session."""
    # The pinned SDK negotiates current and older versions. In stdio its
    # default child environment is an allowlist and excludes provider keys.
    # Server stderr is private to the transport rather than the CLI log.
    options = {"read_timeout_seconds": timeout, "cache": None}
    if confined is not None:
        @asynccontextmanager
        async def transport():
            async with confined as (read, write):
                yield _StdioReader(read, disconnected), _RequestWriter(write)

        async with Client(transport(), **options) as client:
            yield client
    elif server.transport == "stdio":
        parameters = StdioServerParameters(command=server.command, args=list(server.args), cwd=workdir)
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            @asynccontextmanager
            async def transport():
                async with stdio_client(parameters, errlog=errlog) as (read, write):
                    yield _StdioReader(read, disconnected), _RequestWriter(write)

            async with Client(transport(), **options) as client:
                yield client
    else:
        # Bound transport shutdown and keep ambient HTTP credentials out.
        assert origin is not None  # Discovery admission precedes this branch.
        # The SDK follows some redirects itself. The transport checks the
        # exact approved origin on every request, including redirected ones.
        async with httpx2.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False,
                                      transport=ApprovedRemoteTransport(origin, timeout)) as http:
            @asynccontextmanager
            async def transport():
                async with streamable_http_client(server.url, http_client=http) as (read, write):
                    yield read, _RequestWriter(write)

            async with Client(transport(), **options) as client:
                yield client


async def _discover(client: Client, timeout: float):
    """Read every page of tools once, preserving the discovery snapshot."""
    discovered = []
    cursor = None
    cursors = set()
    with fail_after(timeout):
        while True:
            page = await client.list_tools(cursor=cursor)
            discovered.extend(page.tools)
            cursor = page.next_cursor
            if cursor is None:
                return discovered
            if cursor in cursors:
                raise ToolError("MCP server returned a repeated discovery cursor.")
            cursors.add(cursor)


async def _invoke(client: Client, name: str, arguments: dict, timeout: float, delivery: _Delivery) -> CallToolResult:
    """Perform one approved operation without retrying side effects."""
    _call_delivery.set(delivery)
    # Use the underlying session. The higher-level Client.call_tool may
    # repeat a call or drive input requests according to the new revision.
    return await client.session.call_tool(name, arguments, read_timeout_seconds=timeout)


def _image_content(item: ImageContent) -> ImageBlock:
    """Bound decoding first. The adapter sizes valid image results against its request limits before logging."""
    if len(item.data) > 4 * ((ATTACHMENT_LIMIT + 2) // 3):
        raise ModelError("The image exceeds 20 MB.")
    try:
        decoded = b64decode(item.data, validate=True)
    except ValueError as exc:
        raise ModelError("The server supplied invalid base64.") from exc
    image = image_from_bytes(decoded)
    if image.media_type != item.mime_type.casefold():
        raise ModelError("The image bytes do not match the declared media type.")
    return image


def _credential_redactor(password: str | None) -> Callable[[str], str]:
    """Remove a confined server's proxy password and its Basic authorization.

    A JSON escape can conceal a credential from the raw transport filter, so
    decoded text is scrubbed again before the model or the log sees it.
    """
    secrets = (password, b64encode(f"wippen:{password}".encode("ascii")).decode("ascii")) if password else ()

    def redact(text: str) -> str:
        return redact_text(text, secrets, "[proxy credential]")

    return redact


def _redact_json(value, redact: Callable[[str], str]):
    """Apply `redact` to every string in decoded JSON, object keys included."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_json(item, redact) for item in value]
    if isinstance(value, dict):
        return {_redact_json(key, redact): _redact_json(item, redact) for key, item in value.items()}
    return value


def _result_content(
    result: CallToolResult, *, capture=None, report_output=None, proxy_password: str | None = None,
) -> str | tuple[ContentBlock, ...]:
    """Preserve text and images in order, leaving endpoint policy to the result normalizer."""
    redact = _credential_redactor(proxy_password)
    parts: list[str | ImageBlock] = []
    invalid_image = False
    unsupported = False
    has_text = False
    has_text_item = False
    for item in result.content:
        if isinstance(item, TextContent):
            parts.append(redact(item.text))
            has_text = has_text or has_text_item or bool(item.text)
            has_text_item = True
        elif isinstance(item, ImageContent):
            try:
                parts.append(_image_content(item))
            except ModelError as exc:
                invalid_image = True
                parts.append(f"[MCP image omitted: {exc}]")
        else:
            unsupported = True
    if not has_text:
        parts = [part for part in parts if part != ""]
        if result.structured_content is not None:
            parts.insert(0, redact(json.dumps(result.structured_content, ensure_ascii=False, allow_nan=False)))
    if unsupported:
        parts.append("MCP returned content that this version cannot attach.")

    if capture is not None:
        first = True
        for part in parts:
            if isinstance(part, str):
                if not first:
                    capture.add(b"\n")
                first = False
                for offset in range(0, len(part), 8192):
                    capture.add(part[offset:offset + 8192].encode("utf-8"))
    blocks: list[ContentBlock] = []
    used = 0
    has_previous_text = False
    for part in parts:
        if isinstance(part, ImageBlock):
            blocks.append(part)
        elif used <= TEXT_LIMIT:
            separator = "\n" if has_previous_text else ""
            has_previous_text = True
            available = TEXT_LIMIT - used
            line = separator[:available] + part[:max(0, available - len(separator))]
            used += len(separator) + len(part)
            if used > TEXT_LIMIT:
                line += "\n[More MCP output omitted. Use a narrower or paginated request.]"
            blocks.append(TextBlock(line))
    note = complete_capture(capture, report_output, omitted=used > TEXT_LIMIT)
    if note:
        blocks.append(TextBlock("\n" + note))
    mixed = tuple(blocks)
    text = text_projection(mixed)
    has_image = any(isinstance(part, ImageBlock) for part in mixed)
    if result.is_error or invalid_image:
        if not text:
            text = "MCP server reported a tool error."
            mixed = (TextBlock(text), *mixed)
        raise ToolError(text, content_blocks=mixed if has_image else ())
    return mixed if has_image else text



def _wait_for_server(future, pump):
    """Resolve portal work on the owner thread, where approvals and logging belong."""
    if pump is None:
        return future.result()
    while not wait((future,), timeout=0.05).done:
        pump()
    pump()
    return future.result()


@contextmanager
def _open_client(portal, manager, pump):
    if pump is None:
        with portal.wrap_async_context_manager(manager) as client:
            yield client
        return
    available = Future()
    closing = portal.call(AsyncEvent)

    async def hold():
        try:
            async with manager as client:
                available.set_result(client)
                await closing.wait()
        except BaseException as exc:
            if not available.done():
                available.set_exception(exc)
            raise

    running = portal.start_task_soon(hold)
    opened = False
    try:
        client = _wait_for_server(available, pump)
        opened = True
        yield client
    finally:
        # Do not release the broker while the transport's task owns the
        # process and its mounts. Startup is bounded by the MCP timeout.
        portal.call(closing.set)
        wait((running,))
        if opened:
            running.result()

def _tool(
    portal: BlockingPortal, client: Client, spec, server: MCPServerConfig,
    emit: Callable[[MCPEvent], None], timeout: float, route=None, *, external=True,
) -> Tool:
    # Discovery metadata enters the tool list, which the log and every
    # request carry. Calls still use the server's own name, spec.name.
    redact = _credential_redactor(getattr(route, "password", None))
    name = _tool_name(server.name, redact(spec.name))
    pump = route.pump if route is not None else None

    def invoke(arguments: dict, call_id: str | None = None, context=None) -> str | tuple[ContentBlock, ...]:
        # A confined server's route asks about destinations for this call
        # only, so a pooled client cannot reuse a once-approved connection
        # in the next call. See _CommandNetwork.call().
        with route.call(call_id) if route is not None else nullcontext():
            delivery = _Delivery()
            running = portal.start_task_soon(_invoke, client, spec.name, arguments, timeout, delivery)
            try:
                result = _wait_for_server(running, pump)
            except KeyboardInterrupt:
                running.cancel()
                # The request may already be with the server.
                _report_unknown_outcome(context)
                raise
            except Exception as exc:
                reason = _failure(exc)
                emit({"server": server.name, "transport": server.transport, "status": "request_failed", "reason": reason})
                if reason == "timeout":
                    message = f"MCP server {server.name} timed out."
                elif reason == "connection_closed":
                    message = f"MCP server {server.name} disconnected."
                elif reason == "response_too_large":
                    message = f"MCP server {server.name} returned too much data. Try a narrower request."
                else:
                    message = f"MCP server {server.name} could not complete the request ({reason})."
                # After the transport accepted the request, no failure shows
                # whether the service acted on it: it may have committed and
                # then disconnected, or answered with a reply that was lost.
                if delivery.sent:
                    message += f" {_UNKNOWN_OUTCOME}"
                    _report_unknown_outcome(context)
                raise ToolError(message) from exc
        with ExitStack() as resources:
            store = context.output_store if context is not None and context.capture_output else None
            capture = begin_capture(resources, store)
            return _result_content(result, capture=capture,
                                   report_output=context.report_output if context else None,
                                   proxy_password=getattr(route, "password", None))

    # Read-only server annotations are hints. Every external call uses the
    # same execution approval path as other side-effect tools.
    definition = ToolDefinition(name, redact(spec.description or "MCP tool."), _redact_json(spec.input_schema, redact),
                                source="mcp", read_only=False)
    return _MCPTool(definition, invoke, external=external)


def _report_unknown_outcome(context) -> None:
    """Let the session require a person before an identical call is sent again.

    Wippen keeps no MCP annotations (see `_tool`), so every MCP tool is
    treated as one that can change something.
    """
    if context is not None and context.report_unknown_outcome is not None:
        context.report_unknown_outcome()


class _MCPTool(Tool):
    """Give the handler the call ID, which links the call's connection records to it."""

    def invoke(self, call, context):
        return self.handler(call.arguments, call.id, context)


@contextmanager
def open_mcp_tools(
    servers: Sequence[MCPServerConfig], workdir: Path, emit: Callable[[MCPEvent], None],
    *, timeout: float = _SERVER_TIMEOUT, remote_origins: frozenset[RemoteOrigin] = frozenset(),
    approve_remote: Callable[[MCPServerConfig, RemoteOrigin], bool] | None = None,
    workspace=None, network=None, backend_problem=None, notice=None,
    require_human: Callable[[], bool] = lambda: False,
) -> Iterator[tuple[Tool, ...]]:
    """Discover eligible servers, keep tools fixed, and isolate lifecycle failures."""
    if not servers:
        yield ()
        return

    with start_blocking_portal() as portal, ExitStack() as sessions:
        # The pinned SDK's transport loggers can include raw invalid responses
        # or endpoint details. Wippen emits categorized errors below.
        hide_transport_diagnostics = lambda _: False
        for name in ("mcp.client.stdio", "mcp.client.streamable_http"):
            logger = logging.getLogger(name)
            logger.addFilter(hide_transport_diagnostics)
            sessions.callback(logger.removeFilter, hide_transport_diagnostics)
        active: dict[str, Tool] = {}
        notify = notice if notice is not None else lambda _: None
        for server in servers:
            scope = {"server": server.name, "transport": server.transport}
            origin = None
            if server.transport == "streamable-http":
                try:
                    origin = RemoteOrigin.from_url(server.url)
                except ValueError:
                    emit({**scope, "status": "failed", "reason": "invalid_destination"})
                    continue
                requires_approval = require_human() or origin not in remote_origins
                if requires_approval and (approve_remote is None or not approve_remote(server, origin)):
                    emit({**scope, "status": "failed", "reason": "destination_not_approved"})
                    continue
            emit({**scope, "status": "starting"})
            disconnected = Event()
            stderr = None
            try:
                with ExitStack() as pending:
                    launch, route = None, None
                    if server.transport == "stdio" and workspace is not None:
                        if backend_problem is not None:
                            emit({**scope, "status": "failed", "reason": "sandbox_unavailable"})
                            continue
                        from .confined_stdio import StderrTail, confined_stdio

                        route = pending.enter_context(network.command(
                            f"mcp:{server.name}", workdir, ("mcp", server.name, *workspace.roots),
                            None, notify, tool=f"MCP {server.name}", once="this call",
                        )) if network is not None else None
                        stderr = StderrTail()
                        launch = confined_stdio(server, workspace, route, timeout, notify, stderr)
                    pump = route.pump if route is not None else None
                    client = pending.enter_context(_open_client(
                        portal, _connect(server, workdir, timeout, disconnected, origin, launch), pump,
                    ))
                    specs = _wait_for_server(portal.start_task_soon(_discover, client, timeout), pump)
                    if route is not None:
                        # Discovery is its own scope. Its answers do not carry
                        # over to the first tool call.
                        route.end_call()
                    tools = [_tool(portal, client, spec, server, emit, timeout, route, external=launch is None)
                             for spec in specs]
                    ToolRegistry(tools)
                    if any(tool.definition.name in active for tool in tools):
                        raise ToolError("MCP tool names collide across configured servers.")
                    session = pending.pop_all()
            except Exception as exc:
                emit({**scope, "status": "failed", "reason": _failure(exc)})
                if stderr is not None and (lines := stderr.lines()):
                    # The log records only the classified reason. The server's
                    # own diagnostics, with the proxy credential removed, are
                    # for the user at the terminal.
                    notify(f"MCP server {server.name} wrote this to stderr before it stopped:")
                    for line in lines:
                        notify(f"  {line}")
                continue

            def stop(session: ExitStack = session, scope: dict[str, str] = scope, peer: Event = disconnected) -> None:
                peer_closed = peer.is_set()
                try:
                    session.close()
                except Exception as exc:
                    emit({**scope, "status": "exit_failed", "reason": _failure(exc)})
                else:
                    if peer_closed:
                        emit({**scope, "status": "exit_failed", "reason": "connection_closed"})
                    else:
                        emit({**scope, "status": "exited"})

            sessions.callback(stop)
            active.update((tool.definition.name, tool) for tool in tools)
            emit({**scope, "status": "ready", "tool_count": len(tools), "protocol_version": client.session.protocol_version})
        yield tuple(active.values())


class ScopedRemoteMCP:
    """Replace scoped MCP connections when their workspace scope changes.

    Capabilities already advertised to a model keep the original schema.
    A replacement server can satisfy them only with the same definitions.
    """

    def __init__(self, servers, workdir, emit, origins, scope, *, approve_remote=None, workspace=None,
                 network=None, backend_problem=None, notice=None, require_human=lambda: False):
        self.servers = servers
        self.workdir = workdir
        self.emit = emit
        self.origins = origins
        self.approve_remote = approve_remote
        self.prompt_decisions = {}
        self.scope = scope
        self.workspace = workspace
        self.network = network
        self.backend_problem = backend_problem
        self.notice = notice
        self.require_human = require_human
        self.active_scope = None
        self.resources = ExitStack()
        self.current = {}
        # Servers whose discovery the user declined during the last refresh.
        self.declined = set()

    def new_session(self):
        self.close()
        self.prompt_decisions.clear()

    def _approve(self, server, origin):
        if self.require_human():
            approved = self.approve_remote is not None and self.approve_remote(server, origin)
        else:
            if origin not in self.prompt_decisions:
                self.prompt_decisions[origin] = self.approve_remote is not None and self.approve_remote(server, origin)
            approved = self.prompt_decisions[origin]
        if not approved:
            self.declined.add(server.name)
        return approved

    def refresh(self):
        scope = self.scope()
        if scope != self.active_scope:
            self.close()
            self.declined.clear()
            tools = self.resources.enter_context(open_mcp_tools(
                self.servers, self.workdir, self.emit, remote_origins=self.origins, approve_remote=self._approve,
                workspace=self.workspace, network=self.network, backend_problem=self.backend_problem, notice=self.notice,
                require_human=self.require_human,
            ))
            self.current = {tool.definition.name: tool for tool in tools}
            self.active_scope = scope

    def close(self):
        self.active_scope = None
        self.current.clear()
        self.resources.close()

    def tools(self):
        self.refresh()
        return tuple(_MCPTool(tool.definition, self._dispatch(tool.definition), parallel_safe=False, external=tool.external)
                     for tool in self.current.values())

    def _dispatch(self, definition):
        def dispatch(arguments, call_id=None, context=None):
            self.refresh()
            tool = self.current.get(definition.name)
            if tool is None and self.declined:
                names = ", ".join(sorted(self.declined))
                raise ToolError(f"Connecting to MCP server {names} again was not approved, so the tool did not run.")
            if tool is None or tool.definition != definition:
                raise ToolError("The remote MCP tool changed after reopening under the current scope. Restart Wippen to reload it.")
            return tool.handler(arguments, call_id, context)

        return dispatch
