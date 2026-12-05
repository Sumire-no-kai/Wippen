import io
import json
import logging
import os
import sys
import unittest
from base64 import b64decode
from dataclasses import replace
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import anthropic
import httpx2
from openai import OpenAI

from catalog_fixture import cli_main
from fixtures.mcp_server import IMAGE_DATA, VERSION, response
from test_chat_completions import USAGE, chunk, stream
from test_repl_features import sse
from wippen import cli
from wippen.config import MCPServerConfig
from wippen.core.attachments import ImageBlock, TextBlock
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.loop import RunResult, run
from wippen.tools.mcp_tools import open_mcp_tools
from wippen.safety.remote_endpoint import RemoteOrigin
from wippen.core.messages import Conversation, ToolCall
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolApproval, ToolRegistry
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.providers.chat_completions import ChatCompletionsSession
from wippen.providers.media import MESSAGES_INPUTS
from wippen.tools.attachments import image_size

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_server.py"


def stdio(name="local", mode="normal"):
    return MCPServerConfig(name, "user", "stdio", command=sys.executable, args=(str(FIXTURE), mode))


@contextmanager
def http_fixture(requests, *, connections=None, closed=None, respond=response, redirects=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1" if connections is not None else "HTTP/1.0"

        def log_message(self, *args):
            pass

        def do_POST(self):
            packet = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(packet)
            if redirects and self.path in redirects:
                self.send_response(307)
                self.send_header("Location", redirects[self.path])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            reply = respond(packet)
            if reply is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Server(ThreadingHTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            if connections is not None:
                connections.append(address)
            return connection, address

        def shutdown_request(self, request):
            address = request.getpeername() if closed is not None else None
            super().shutdown_request(request)
            if closed is not None:
                closed.put(address)

    with Server(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp"
        finally:
            server.shutdown()
            worker.join()


def approve(_call):
    return ToolApproval(True, "--yes")


class MCPToolsTests(unittest.TestCase):
    def test_cli_starts_only_authorized_project_servers_and_logs_discovered_tools(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "config" / "wippen"
            settings.mkdir(parents=True)
            (settings / "config.json").write_text('{"shell_sandbox":false}', encoding="utf-8")
            config_dir = root / ".wippen"
            config_dir.mkdir()
            (config_dir / "config.json").write_text(json.dumps({
                "provider": "anthropic",
                "mcp_servers": {"local": {
                    "transport": "stdio", "command": sys.executable, "args": [str(FIXTURE)],
                }},
            }))
            for authorized in (False, True):
                with self.subTest(authorized=authorized):
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    seen = []

                    def run(session, log, workdir, *, registry, approve_tool, **_options):
                        seen.extend(tool.name for tool in registry.definitions)
                        if authorized:
                            call = ToolCall("one", "mcp__local__echo", {"text": "granted"})
                            outcome = registry.execute(call, approve=approve_tool)
                            self.assertEqual((outcome.text, outcome.is_error), ("granted", False))
                        return RunResult("ok", "end_turn", 0, Conversation.start("task"), 1)

                    options = ["--allow-project-mcp", "local", "--yes"] if authorized else ["--yes"]
                    with (
                        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "config"), "ANTHROPIC_API_KEY": "test-key"}, clear=True),
                        patch.object(cli, "load_dotenv"),
                        patch("anthropic.Anthropic"),
                        patch.object(cli, "run", side_effect=run),
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        code = cli_main(["--workdir", directory, "--log-dir", str(root / "logs"), *options, "task"])

                    self.assertEqual(code, 0)
                    self.assertEqual("Local stdio MCP servers run with your account's permissions." in stderr.getvalue(),
                                     authorized)
                    log_path = Path(json.loads(stdout.getvalue())["event_log"])
                    events = [json.loads(line) for line in log_path.read_text().splitlines()]
                    self.assertEqual(events[0]["event"], "session.started")
                    self.assertEqual(
                        [entry["name"] for entry in events[0]["data"]["tools"]], seen,
                    )
                    statuses = [event["data"]["status"] for event in events if event["event"] == "mcp.server"]
                    self.assertEqual(statuses, ["starting", "ready", "exited"] if authorized else [])
                    self.assertIn("read_file", seen)
                    self.assertEqual([name for name in seen if name.startswith("mcp__")],
                                     ["mcp__local__echo"] if authorized else [])
                    self.assertEqual(events[-1]["event"], "session.finished")
                    self.assertEqual(sum(event["event"] == "session.finished" for event in events), 1)

    def test_stdio_discovery_and_text_use_session_approval(self):
        events = []
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture-secret"}):
            with open_mcp_tools([stdio()], Path.cwd(), events.append) as tools:
                registry = ToolRegistry(tools)
                (definition,) = registry.definitions
                self.assertEqual((definition.name, definition.source, definition.read_only), ("mcp__local__echo", "mcp", False))
                call = ToolCall("one", definition.name, {"text": "hello"})
                denied = registry.execute(call)
                self.assertTrue(denied.is_error)
                self.assertIn("not approved", denied.text)
                allowed = registry.execute(call, approve=approve)
                self.assertEqual((allowed.call_id, allowed.text, allowed.is_error), ("one", "hello", False))
        self.assertEqual([event["status"] for event in events], ["starting", "ready", "exited"])
        self.assertEqual(events[1]["protocol_version"], VERSION)

    def test_marked_remote_mcp_discovery_rechecks_explicit_origin(self):
        requests = []
        with http_fixture(requests) as url:
            server = MCPServerConfig("web", "user", "streamable-http", url=url)
            origin = RemoteOrigin.from_url(url)
            with open_mcp_tools((server,), Path.cwd(), lambda _: None, remote_origins=frozenset({origin}),
                                require_remote_approval=True) as tools:
                self.assertEqual(tools, ())
            self.assertEqual(requests, [])
            decisions = []
            with open_mcp_tools(
                (server,), Path.cwd(), lambda _: None, remote_origins=frozenset({origin}),
                require_remote_approval=True, approve_remote=lambda _server, target: decisions.append(target) or True,
            ) as tools:
                self.assertTrue(tools)
            self.assertEqual(decisions, [origin])
            self.assertEqual([request["method"] for request in requests], ["server/discover", "tools/list"])

    def test_streamable_http_discovers_once_and_calls_only_with_approval(self):
        events = []
        requests = []
        with http_fixture(requests) as url:
            server = MCPServerConfig("web", "user", "streamable-http", url=url)
            origin = RemoteOrigin.from_url(url)
            with open_mcp_tools([server], Path.cwd(), events.append, remote_origins=frozenset({origin})) as tools:
                registry = ToolRegistry(tools)
                call = ToolCall("one", "mcp__web__echo", {"text": "loopback"})
                registry.execute(call)
                self.assertEqual([item["method"] for item in requests], ["server/discover", "tools/list"])
                result = registry.execute(call, approve=approve)
                self.assertEqual((result.text, result.is_error), ("loopback", False))
        self.assertEqual([item["method"] for item in requests], ["server/discover", "tools/list", "tools/call"])
        self.assertEqual([event["status"] for event in events], ["starting", "ready", "exited"])

    def test_stdio_image_reaches_vision_wire_and_archive_or_falls_back_to_text(self):
        tool_name, call_id = "mcp__local__echo", "image-call"
        arguments = {"text": "Before the image."}
        for provider in ("anthropic", "chat-completions"):
            with self.subTest(provider=provider), TemporaryDirectory() as directory:
                work = Path(directory)
                requests = []
                if provider == "anthropic":
                    responses = iter((sse("tool_use", tool=(call_id, tool_name, arguments)), sse("end_turn", text="done")))
                    client_type, session_type = anthropic.Anthropic, AnthropicSession
                else:
                    call = {"index": 0, "id": call_id, "type": "function",
                            "function": {"name": tool_name, "arguments": json.dumps(arguments)}}
                    responses = iter((
                        stream(chunk({"tool_calls": [call]}), chunk(finish="tool_calls"), chunk(usage=USAGE)),
                        stream(chunk({"content": "done"}, finish="stop"), chunk(usage=USAGE)),
                    ))
                    client_type, session_type = OpenAI, ChatCompletionsSession

                def reply(request):
                    if request.url.path.endswith("/count_tokens"):
                        return httpx2.Response(200, json={"input_tokens": 100})
                    requests.append(json.loads(request.content))
                    return next(responses)

                client = client_type(base_url="https://test.invalid/v1", api_key="fixture", max_retries=0,
                                     http_client=httpx2.Client(transport=httpx2.MockTransport(reply)))
                with client, open_mcp_tools([stdio(mode="image")], work, lambda _: None) as tools:
                    registry = ToolRegistry(tools)
                    session = session_type(client, "fixture", "Test", tools=registry.definitions)
                    if provider == "anthropic":
                        session.input_capabilities = replace(MESSAGES_INPUTS, image_edge_limits=((1, 1),))
                    started = {"provider": provider, "model": "fixture", "system": "Test", "tools": list(session.tools),
                               "workdir": str(work)}
                    with EventLog(work / "logs") as log:
                        log.append("session.started", task="Test the image", **started)
                        result = run(
                            session, log, work, conversation=Conversation.start("Test the image"),
                            context_limits=ContextLimits(16_000), max_turns=3, token_budget=None, on_text=lambda _: None,
                            registry=registry, approve_tool=approve,
                        )
                        log.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)

                self.assertEqual(result.answer, "done")
                self.assertEqual(len(requests), 2)
                self.assertEqual(restore(log.path, started).conversation, result.conversation)
                raw = log.path.read_text()
                self.assertNotIn(IMAGE_DATA, raw)
                finished = next(row for row in map(json.loads, raw.splitlines()) if row["event"] == "tool.finished")
                self.assertEqual(finished["data"]["call_id"], call_id)
                outgoing = requests[1]["messages"][-1]["content"]
                if provider == "anthropic":
                    tool = outgoing[0]
                    self.assertEqual(tool["tool_use_id"], call_id)
                    self.assertEqual([part["type"] for part in tool["content"]], ["text", "image", "text"])
                    compressed = b64decode(tool["content"][1]["source"]["data"])
                    self.assertNotEqual(compressed, b64decode(IMAGE_DATA))
                    self.assertEqual(image_size(ImageBlock(compressed, "image/png")), (1, 1))
                    self.assertEqual(finished["version"], 4)
                    archived, = tuple((log.path.parent / (log.path.stem + ".attachments") / "sha256").iterdir())
                    self.assertEqual(archived.read_bytes(), compressed)
                else:
                    self.assertTrue(json.loads(outgoing)["is_error"])
                    self.assertIn("Attachment omitted: image/png", outgoing)
                    self.assertEqual(finished["version"], 4)
                    self.assertFalse((log.path.parent / (log.path.stem + ".attachments")).exists())

    def test_stdio_reports_invalid_images_and_preserves_valid_images_on_tool_errors(self):
        for mode, detail in (("image-invalid", "invalid base64"), ("image-mismatch", "declared media type"),
                             ("image-error", "Before the image.")):
            with self.subTest(mode=mode), open_mcp_tools([stdio(mode=mode)], Path.cwd(), lambda _: None) as tools:
                result = ToolRegistry(tools).execute(
                    ToolCall("one", "mcp__local__echo", {"text": "Before the image."}), approve=approve,
                )
                self.assertEqual((result.call_id, result.is_error), ("one", True))
                self.assertIn(detail, result.text)
                self.assertIn("After the image.", result.text)
                if mode == "image-error":
                    self.assertEqual(result.content_blocks,
                                     (TextBlock("Before the image."), ImageBlock(b64decode(IMAGE_DATA), "image/png"),
                                      TextBlock("\nAfter the image.")))
                else:
                    self.assertEqual(result.content_blocks, ())

    def test_startup_failure_does_not_discard_other_servers(self):
        events = []
        missing = MCPServerConfig("missing", "user", "stdio", command="/nonexistent/wippen-mcp-fixture")
        with open_mcp_tools([missing, stdio()], Path.cwd(), events.append) as tools:
            result = ToolRegistry(tools).execute(ToolCall("one", "mcp__local__echo", {"text": "ok"}), approve=approve)
            self.assertFalse(result.is_error)
        self.assertEqual([(item["server"], item["status"]) for item in events], [
            ("missing", "starting"), ("missing", "failed"),
            ("local", "starting"), ("local", "ready"), ("local", "exited"),
        ])

    def test_invalid_transport_messages_do_not_echo_server_content(self):
        events = []
        diagnostic = io.StringIO()
        logger = logging.getLogger("mcp.client.stdio")
        handler = logging.StreamHandler(diagnostic)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        with open_mcp_tools([stdio("invalid", "malformed")], Path.cwd(), events.append) as tools:
            self.assertEqual(tools, ())
        self.assertEqual([event["status"] for event in events], ["starting", "failed"])
        self.assertNotIn("private-malformed-mcp-test-marker", diagnostic.getvalue())
        logger.warning("fixture after Wippen transport closed")
        self.assertIn("fixture after Wippen transport closed", diagnostic.getvalue())

    def test_stdio_exit_without_an_in_flight_request_is_logged(self):
        events = []
        eof = Event()
        with patch("wippen.tools.mcp_tools.Event", return_value=eof):
            with open_mcp_tools([stdio("idle", "crash-idle")], Path.cwd(), events.append) as tools:
                self.assertEqual(len(tools), 1)
                self.assertTrue(eof.wait(2), "transport did not observe the peer's exit")
        self.assertEqual([event["status"] for event in events], ["starting", "ready", "exit_failed"])
        self.assertEqual(events[-1]["reason"], "connection_closed")

    def test_crash_and_timeout_return_errors_while_good_server_keeps_working(self):
        events = []
        servers = [stdio("crash", "crash"), stdio("slow", "timeout"), stdio()]
        with open_mcp_tools(servers, Path.cwd(), events.append, timeout=0.7) as tools:
            registry = ToolRegistry(tools)
            for name, reason in (("crash", "disconnected"), ("slow", "timed out")):
                with self.subTest(server=name):
                    result = registry.execute(ToolCall(name, f"mcp__{name}__echo", {"text": name}), approve=approve)
                    self.assertEqual((result.call_id, result.is_error), (name, True))
                    self.assertIn(reason, result.text)
            result = registry.execute(ToolCall("good", "mcp__local__echo", {"text": "ok"}), approve=approve)
            self.assertEqual((result.text, result.is_error), ("ok", False))
        failures = [event for event in events if event["status"] == "request_failed"]
        self.assertEqual([item["reason"] for item in failures], ["connection_closed", "timeout"])
