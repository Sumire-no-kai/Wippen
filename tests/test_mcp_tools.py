import io
import json
import logging
import os
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from fixtures.mcp_server import VERSION, response
from catalog_fixture import cli_main
from wippen import cli
from wippen.config import MCPServerConfig
from wippen.core.loop import RunResult
from wippen.tools.mcp_tools import open_mcp_tools
from wippen.core.messages import Conversation, ToolCall
from wippen.core.tool_registry import ToolApproval, ToolRegistry

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_server.py"


def stdio(name="local", mode="normal"):
    return MCPServerConfig(name, "user", "stdio", command=sys.executable, args=(str(FIXTURE), mode))


@contextmanager
def http_fixture(requests):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            packet = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(packet)
            reply = response(packet)
            if reply is None:
                self.send_response(202)
                self.end_headers()
                return
            body = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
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

    def test_streamable_http_discovers_once_and_calls_only_with_approval(self):
        events = []
        requests = []
        with http_fixture(requests) as url:
            server = MCPServerConfig("web", "user", "streamable-http", url=url)
            with open_mcp_tools([server], Path.cwd(), events.append) as tools:
                registry = ToolRegistry(tools)
                call = ToolCall("one", "mcp__web__echo", {"text": "loopback"})
                registry.execute(call)
                self.assertEqual([item["method"] for item in requests], ["server/discover", "tools/list"])
                result = registry.execute(call, approve=approve)
                self.assertEqual((result.text, result.is_error), ("loopback", False))
        self.assertEqual([item["method"] for item in requests], ["server/discover", "tools/list", "tools/call"])
        self.assertEqual([event["status"] for event in events], ["starting", "ready", "exited"])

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
