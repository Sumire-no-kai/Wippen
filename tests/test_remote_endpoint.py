"""Remote MCP must name an approved origin before doing discovery."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from ipaddress import ip_address
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from pathlib import Path

from catalog_fixture import cli_main
from test_mcp_tools import http_fixture
from wippen import cli
from wippen.config import MCPServerConfig
from wippen.core.messages import ToolCall
from wippen.core.sessions import restore
from wippen.repl.session import Repl
from wippen.core.tool_registry import ToolApproval, ToolRegistry
from wippen.safety.outbound_broker import OutboundBroker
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

    def test_prompt_grant_is_reset_on_session_switch(self):
        packets, events, prompts = [], [], []
        with http_fixture(packets) as url:
            server = MCPServerConfig("remote", "project", "streamable-http", url=url)

            def choose(selected, origin):
                prompts.append((selected.name, selected.source, origin))
                return len(prompts) != 1

            scoped = ScopedRemoteMCP((server,), Path.cwd(), events.append, frozenset(), lambda: (),
                                     approve_remote=choose)
            self.addCleanup(scoped.close)
            self.assertEqual(scoped.tools(), ())
            self.assertEqual(packets, [])
            scoped.new_session()
            self.assertEqual(len(scoped.tools()), 1)
            self.assertEqual(len(packets), 2)
            scoped.new_session()
            self.assertEqual(len(scoped.tools()), 1)
            self.assertEqual(len(packets), 4)
            self.assertEqual(prompts, [("remote", "project", RemoteOrigin.from_url(url))] * 3)

    def test_cli_interactive_resume_asks_again_before_discovery(self):
        packets, prompts = [], []
        with TemporaryDirectory() as folder, http_fixture(packets) as url:
            base = Path(folder)
            configuration = base / "config" / "wippen"
            configuration.mkdir(parents=True)
            (configuration / "config.json").write_text(json.dumps({
                "mcp_servers": {"web": {"transport": "streamable-http", "url": url}},
            }))
            work = base / "work"
            work.mkdir()

            def choose(_title, details, _yes, _no):
                prompts.append((details, len(packets)))
                return True

            def run(repl, resume=None):
                self.assertEqual(packets, [])
                repl._open_session()
                previous = repl.log.path
                self.assertIn("mcp__web__echo", {item.name for item in repl._registry.definitions})
                repl.new_session()
                repl._close_session()
                resumed = restore(previous, repl.settings.started)
                repl._open_session(resumed)
                repl._close_session()
                return 0

            environment = {"XDG_CONFIG_HOME": str(configuration.parent), "WIPPEN_CHAT_API_KEY": "fixture"}
            with patch.dict(os.environ, environment, clear=True), patch.object(cli, "load_dotenv"), \
                 patch.object(Repl, "run", run), patch("wippen.repl.provider_dialog.confirm", side_effect=choose), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cli_main([
                    "--provider", "chat-completions", "--base-url", "http://fixture.test/v1",
                    "--model", "fixture", "--context-window", "16000",
                    "--workdir", str(work), "--log-dir", str(base / "logs"),
                ]), 0)
        self.assertEqual([count for _, count in prompts], [0, 2, 4])
        self.assertTrue(all("web (user configuration)" in details and str(RemoteOrigin.from_url(url)) in details
                            for details, _ in prompts))
        self.assertEqual(len(packets), 6)

    def test_localhost_grant_allows_loopback_and_reports_rejected_private_answers(self):
        packets, events = [], []
        with http_fixture(packets) as fixture_url:
            url = fixture_url.replace("127.0.0.1", "fixture.localhost")
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            approved = frozenset({RemoteOrigin.from_url(url)})
            for ip, expected in (("127.0.0.1", "ready"), ("10.0.0.2", "failed")):
                answer = AsyncMock(return_value=(ip_address(ip),))
                with patch("wippen.safety.remote_endpoint.OutboundBroker",
                           side_effect=lambda **kw: OutboundBroker(resolve=answer, **kw)):
                    with open_mcp_tools((server,), Path.cwd(), events.append, remote_origins=approved) as tools:
                        self.assertEqual(len(tools), expected == "ready", events)
                self.assertTrue(any(event["status"] == expected for event in events))
            self.assertEqual(events[-1]["reason"], "address_denied")
            self.assertEqual(len(packets), 2)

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
