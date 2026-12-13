"""Relay MCP messages inside a Harbor trial using the installed Wippen SDK."""

from contextlib import AsyncExitStack
import sys

import anyio
import httpx2
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server


async def relay(source, destination, scope):
    async for message in source:
        if isinstance(message, Exception):
            raise message
        await destination.send(message)
    scope.cancel()


async def main(transport, url):
    def client(**kwargs):
        return httpx2.AsyncClient(trust_env=False, follow_redirects=False, **kwargs)

    async with AsyncExitStack() as stack:
        requests, responses = await stack.enter_async_context(stdio_server())
        if transport == "sse":
            remote = sse_client(url, httpx_client_factory=client)
        elif transport == "streamable-http":
            http = await stack.enter_async_context(client(timeout=httpx2.Timeout(10, read=300)))
            remote = streamable_http_client(url, http_client=http)
        else:
            raise ValueError("Unsupported MCP transport.")
        incoming, outgoing = await stack.enter_async_context(remote)
        async with anyio.create_task_group() as pumps:
            pumps.start_soon(relay, requests, outgoing, pumps.cancel_scope)
            pumps.start_soon(relay, incoming, responses, pumps.cancel_scope)


if __name__ == "__main__":
    anyio.run(main, *sys.argv[1:])
