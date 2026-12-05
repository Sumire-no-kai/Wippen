"""Remote MCP must name an approved origin before doing discovery."""

import asyncio
from dataclasses import replace
import unittest

import httpx2
from pathlib import Path

from test_mcp_tools import http_fixture
from wippen.config import MCPServerConfig
from wippen.core.messages import ToolCall
from wippen.core.tool_registry import ToolApproval, ToolRegistry
from wippen.safety.outbound_policy import Destination
from wippen.safety.remote_endpoint import ApprovedRemoteTransport, RemoteOrigin
from wippen.tools.mcp_tools import ScopedRemoteMCP, open_mcp_tools


class RemoteAdmissionTests(unittest.TestCase):
    def test_undisclosed_origin_has_no_discovery_requests(self):
        packets, events = [], []
        with http_fixture(packets) as url:
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            with open_mcp_tools((server,), Path.cwd(), events.append) as tools:
                self.assertEqual(tools, ())
        self.assertEqual(packets, [])
        self.assertEqual(events, [{"server": "remote", "transport": "streamable-http",
                                   "status": "failed", "reason": "destination_not_approved"}])

    def test_origin_must_match_scheme_hostname_and_port(self):
        packets, events = [], []
        with http_fixture(packets) as url:
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            origin = RemoteOrigin.from_url(url)
            mismatches = (
                replace(origin, scheme="https"),
                replace(origin, destination=Destination("localhost", origin.destination.port)),
                replace(origin, destination=Destination(origin.destination.host, origin.destination.port % 65535 + 1)),
            )
            for wrong in mismatches:
                with open_mcp_tools((server,), Path.cwd(), events.append, remote_origins=frozenset({wrong})) as tools:
                    self.assertEqual(tools, ())
        self.assertEqual(packets, [])
        self.assertEqual([event["reason"] for event in events], ["destination_not_approved"] * 3)

    def test_narrowed_workspace_closes_before_rediscovery_and_keeps_tool_pairing(self):
        packets, events = [], []
        with http_fixture(packets) as url:
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            origin = RemoteOrigin.from_url(url)
            scope = ["primary", "reference"]
            scoped = ScopedRemoteMCP((server,), Path.cwd(), events.append, frozenset({origin}), lambda: tuple(scope))
            try:
                registry = ToolRegistry(scoped.tools())
                scope.pop()
                result = registry.execute(ToolCall("id", "mcp__remote__echo", {"text": "after narrowing"}),
                                          approve=lambda _: ToolApproval(True, "user"))
                self.assertFalse(result.is_error, result.text)
                self.assertEqual((result.call_id, result.text), ("id", "after narrowing"))
            finally:
                scoped.close()
        self.assertEqual([event["status"] for event in events],
                         ["starting", "ready", "exited", "starting", "ready", "exited"])
        self.assertEqual([packet["method"] for packet in packets],
                         ["server/discover", "tools/list", "server/discover", "tools/list", "tools/call"])

    def test_transport_refuses_a_second_origin_before_opening_its_route(self):
        packets = []
        with http_fixture(packets) as url:
            with http_fixture([]) as approved:
                async def fetch():
                    origin = RemoteOrigin.from_url(approved)
                    async with httpx2.AsyncClient(transport=ApprovedRemoteTransport(origin, 1)) as client:
                        with self.assertRaisesRegex(httpx2.ConnectError, "outside the remote MCP approval"):
                            await client.post(url, json={"method": "not transferred"})

                asyncio.run(fetch())
        self.assertEqual(packets, [])
