"""Remote MCP must name an approved origin before doing discovery."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
import shutil
import ssl
from ipaddress import ip_address
from queue import Queue
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from pathlib import Path

from catalog_fixture import cli_main
from fixtures.mcp_server import response as fixture_response
from test_mcp_tools import http_fixture
from test_managed_shell import tls_fixture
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
    def test_discovery_follows_redirects_only_within_the_approved_origin(self):
        for same_origin in (True, False):
            other_packets = []
            with self.subTest(same_origin=same_origin), http_fixture(other_packets) as other_url:
                packets, events = [], []
                target = "/tools" if same_origin else other_url
                with http_fixture(packets, redirects={"/mcp": target}) as url:
                    server = MCPServerConfig("remote", "user", "streamable-http", url=url)
                    origins = frozenset({RemoteOrigin.from_url(url)})
                    with open_mcp_tools((server,), Path.cwd(), events.append, remote_origins=origins) as tools:
                        self.assertEqual(bool(tools), same_origin)
                expected = "ready" if same_origin else "failed"
                self.assertIn(expected, [event["status"] for event in events])
                self.assertTrue(packets)
                self.assertEqual(other_packets, [])

    def test_rejects_response_over_budget_and_keeps_the_tool_usable(self):
        packets, events = [], []
        with http_fixture(packets) as url:
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            origins = frozenset({RemoteOrigin.from_url(url)})
            with open_mcp_tools((server,), Path.cwd(), events.append, remote_origins=origins) as tools:
                registry = ToolRegistry(tools)

                def echo(text):
                    return registry.execute(ToolCall("echo", "mcp__remote__echo", {"text": text}),
                                            approve=lambda _: ToolApproval(True, "user"))

                with patch("wippen.safety.remote_endpoint._RESPONSE_LIMIT", 256):
                    result = echo("sample " * 40)
                    self.assertTrue(result.is_error)
                    self.assertIn("Try a narrower request", result.text)
                    self.assertEqual(events[-1]["reason"], "response_too_large")
                    self.assertEqual(echo("short").text, "short")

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

    def test_restored_roots_are_used_for_the_only_resume_discovery(self):
        for entry_point in ("/resume", "--resume", "--continue"):
            with self.subTest(entry_point=entry_point), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                work, reference = base / "work", base / "reference"
                work.mkdir()
                reference.mkdir()
                configuration = base / "config" / "wippen"
                configuration.mkdir(parents=True)
                packets, visible, initializations = [], [], []
                current_roots, saved_ids = [], []
                expected, fresh = "Tool under restored roots.", "Tool under startup roots."

                def reply(packet):
                    result = fixture_response(packet)
                    if packet["method"] == "server/discover":
                        initializations.append(tuple(current_roots))
                    elif packet["method"] == "tools/list":
                        result["result"]["tools"][0]["description"] = expected if reference in current_roots else fresh
                    return result

                def choose(_title, _details, _yes, _no):
                    visible.append("approval")
                    return True

                original_refresh = ScopedRemoteMCP.refresh

                def refresh(scoped):
                    current_roots[:] = [root.path for root in scoped.scope()]
                    return original_refresh(scoped)

                def capture(repl, resume=None):
                    repl._open_session()
                    # Only sessions with user input are eligible for the picker.
                    repl.log.append("user.message", turn=1, text="Fixture question.")
                    saved_ids.append(repl.log.session_id)
                    repl._close_session()
                    return 0

                def verify(repl, resume=None):
                    def show_notice(message):
                        if message.startswith("restored workspace directory"):
                            visible.append("directory")

                    with patch.object(repl.display, "notice", side_effect=show_notice):
                        if entry_point == "/resume":
                            repl._open_session()
                        else:
                            self.assertEqual(resume, saved_ids[0] if entry_point == "--resume" else "latest")
                        visible.clear()
                        initializations.clear()
                        if entry_point == "/resume":
                            repl.resume(saved_ids[0])
                        else:
                            restored = repl._restore_at_start(resume)
                            self.assertIsNotNone(restored)
                            repl._open_session(restored)
                        try:
                            self.assertEqual(initializations, [(work, reference)])
                            self.assertEqual(visible, ["approval", "directory"])
                            self.assertEqual([tool.description for tool in repl._registry.definitions
                                              if tool.name == "mcp__web__echo"], [expected])
                            self.assertEqual([tool["function"]["description"] for tool in repl._model.tools
                                              if tool["function"]["name"] == "mcp__web__echo"], [expected])
                            result = repl._registry.execute(
                                ToolCall("echo", "mcp__web__echo", {"text": "from restored roots"}),
                                approve=lambda _: ToolApproval(True, "user"),
                            )
                            self.assertEqual(result.text, "from restored roots")
                            self.assertEqual(initializations, [(work, reference)])
                            visible.clear()
                            repl.new_session()
                            self.assertEqual(initializations, [(work, reference), (work,)])
                            self.assertEqual(visible, ["approval"])
                            self.assertEqual([tool.description for tool in repl._registry.definitions
                                              if tool.name == "mcp__web__echo"], [fresh])
                        finally:
                            repl._close_session()
                    return 0

                with http_fixture(packets, respond=reply) as url:
                    (configuration / "config.json").write_text(json.dumps({
                        "mcp_servers": {"web": {"transport": "streamable-http", "url": url}},
                    }))
                    environment = {"XDG_CONFIG_HOME": str(configuration.parent), "WIPPEN_CHAT_API_KEY": "fixture"}
                    flags = ["--provider", "chat-completions", "--base-url", "http://fixture.test/v1",
                             "--model", "fixture", "--context-window", "16000",
                             "--workdir", str(work), "--log-dir", str(base / "logs")]
                    stderr = io.StringIO()
                    with (
                        patch.dict(os.environ, environment, clear=True), patch.object(cli, "load_dotenv"),
                        patch.object(ScopedRemoteMCP, "refresh", refresh),
                        patch("wippen.repl.provider_dialog.confirm", side_effect=choose),
                        redirect_stdout(io.StringIO()), redirect_stderr(stderr),
                    ):
                        with patch.object(Repl, "run", capture):
                            self.assertEqual(cli_main([*flags, "--add-dir", str(reference)]), 0, stderr.getvalue())
                        extras = {"--resume": ["--resume", saved_ids[0]], "--continue": ["--continue"], "/resume": []}
                        with patch.object(Repl, "run", verify):
                            self.assertEqual(cli_main([*flags, *extras[entry_point]]), 0, stderr.getvalue())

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

    def test_connections_reuse_an_upstream_socket_until_the_server_scope_changes(self):
        packets, connections, events = [], [], []
        closed = Queue()
        with http_fixture(packets, connections=connections, closed=closed) as url:
            server = MCPServerConfig("remote", "user", "streamable-http", url=url)
            scopes = ["primary", "reference"]
            origin = RemoteOrigin.from_url(url)
            scoped = ScopedRemoteMCP((server,), Path.cwd(), events.append, frozenset({origin}), lambda: tuple(scopes))
            try:
                registry = ToolRegistry(scoped.tools())
                call = ToolCall("echo", "mcp__remote__echo", {"text": "fixture"})
                approval = lambda _: ToolApproval(True, "user")
                self.assertEqual(registry.execute(call, approve=approval).text, "fixture")
                self.assertEqual(len(connections), 1)

                scoped.new_session()
                self.assertEqual(closed.get(timeout=2), connections[0])
                registry = ToolRegistry(scoped.tools())
                self.assertEqual(registry.execute(call, approve=approval).text, "fixture")
                self.assertEqual(len(connections), 2)

                scopes.pop()
                self.assertEqual(registry.execute(call, approve=approval).text, "fixture")
                self.assertEqual(len(connections), 3)
                self.assertEqual(closed.get(timeout=2), connections[1])
            finally:
                scoped.close()
            self.assertEqual(closed.get(timeout=2), connections[2])
        self.assertEqual([event["status"] for event in events],
                         ["starting", "ready", "exited"] * 3)

    def test_get_event_stream_outlives_the_old_request_deadline(self):
        async def receive_stream():
            release = asyncio.Event()
            done = asyncio.Event()
            first, second = b"data: first\n\n", b"data: second\n\n"

            async def origin_handler(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                        + f"Content-Length: {len(first + second)}\r\n\r\n".encode() + first
                    )
                    await writer.drain()
                    await release.wait()
                    writer.write(second)
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()
                    done.set()

            async with await asyncio.start_server(origin_handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                url = f"http://127.0.0.1:{port}/mcp"
                timeout = .2
                try:
                    async with httpx2.AsyncClient(
                        transport=ApprovedRemoteTransport(RemoteOrigin.from_url(url), timeout),
                        timeout=timeout, trust_env=False, follow_redirects=False,
                    ) as client:
                        async with client.stream("GET", url) as response:
                            stream = response.aiter_raw()
                            self.assertEqual(await anext(stream), first)
                            await asyncio.sleep(2 * timeout)
                            release.set()
                            self.assertEqual(await anext(stream), second)
                finally:
                    release.set()
                    await asyncio.wait_for(done.wait(), timeout=2)

        asyncio.run(receive_stream())

    @unittest.skipUnless(shutil.which("openssl") and shutil.which("git"), "requires the local TLS fixture tools")
    def test_https_route_still_verifies_the_original_origin_certificate(self):
        async def fetch(url):
            async with httpx2.AsyncClient(
                transport=ApprovedRemoteTransport(RemoteOrigin.from_url(url), 2),
                trust_env=False, follow_redirects=False,
            ) as client:
                return await client.get(url)

        with TemporaryDirectory() as tmp, tls_fixture(Path(tmp)) as (port, cert, wheel, requests):
            url = f"https://127.0.0.1:{port}/{wheel}"
            with self.assertRaises(httpx2.TransportError):
                asyncio.run(fetch(url))
            trusted = ssl.create_default_context(cafile=str(cert))
            with patch("httpx2.create_ssl_context", return_value=trusted):
                self.assertEqual(asyncio.run(fetch(url)).status_code, 200)
                with self.assertRaises(httpx2.TransportError):
                    asyncio.run(fetch(url.replace("127.0.0.1", "localhost")))
            self.assertEqual(requests, [f"/{wheel}"])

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
