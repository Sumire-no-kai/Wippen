"""Qualify managed HTTP through the production shell backends."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import partial
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
import shlex
import socket
import shutil
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from wippen.config import load_config
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolDefinition, ToolRegistry
from wippen.safety.managed_network import NetworkSession
from wippen.safety.offline_shell import _seatbelt
from wippen.safety.outbound_broker import OutboundBroker
from wippen.safety.outbound_policy import Destination, EndpointGrant
from wippen.tools.shell_tool import ShellTool, run_command
from wippen.tools.workspace import Workspace


@contextmanager
def origin():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"managed response")

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def tls_fixture(root):
    key, cert = root / "key.pem", root / "cert.pem"
    config = root / "tls.cnf"
    config.write_text("[req]\ndistinguished_name=dn\n[dn]\n[v3]\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                    "/CN=127.0.0.1", "-config", str(config), "-extensions", "v3", "-keyout", str(key),
                    "-out", str(cert)], check=True, capture_output=True)
    content = root / "origin"
    content.mkdir()
    repo = content / "repo.git"
    git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture",
                    "commit", "--allow-empty", "-m", "fixture"], check=True, capture_output=True, env=git_env)
    # Export refs and objects via Git's ordinary read-only HTTP fixture.
    subprocess.run(["git", "-C", str(repo), "update-server-info"], check=True, capture_output=True, env=git_env)
    shutil.move(repo / ".git", content / "fixtures.git")
    wheel = "wippen_fixture-0.0.1-py3-none-any.whl"
    info = "wippen_fixture-0.0.1.dist-info"
    with ZipFile(content / wheel, "w") as archive:
        archive.writestr("wippen_fixture.py", "VALUE = 'installed through proxy'\n")
        archive.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: wippen-fixture\nVersion: 0.0.1\n")
        archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{info}/RECORD", "")
    requests = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            super().do_GET()

        def log_message(self, *_):
            pass

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=content)) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port, cert, wheel, requests
        finally:
            server.shutdown()
            thread.join()


class ConfiguredLocalhostTests(unittest.TestCase):
    def test_localhost_entries_allow_only_loopback_answers(self):
        with TemporaryDirectory() as tmp, origin() as (port, requests):
            root = Path(tmp).resolve()
            user_config = root / "config" / "wippen"
            user_config.mkdir(parents=True)
            (user_config / "config.json").write_text(json.dumps({
                "network_allow": [f"localhost:{port}", f"service.localhost:{port}"],
            }))
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(user_config.parent)}):
                preapproved = load_config(root, {}).network_allow
            events = []
            with closing(NetworkSession(preapproved=preapproved, record=events.append)) as network:
                for name in ("localhost", "service.localhost"):
                    for address, expected in (("127.0.0.1", 200), ("10.0.0.2", 403)):
                        with self.subTest(name=name, address=address):
                            resolve = AsyncMock(return_value=(ip_address(address),))
                            with patch("wippen.safety.managed_network.OutboundBroker",
                                       side_effect=lambda **kwargs: OutboundBroker(resolve=resolve, **kwargs)):
                                with network.command("fixture", root, (), monotonic() + 5, lambda _: None) as route:
                                    with closing(HTTPConnection(*route.open(), timeout=2)) as proxy:
                                        proxy.request("GET", f"http://{name}:{port}/fixture")
                                        response = proxy.getresponse()
                                        self.assertEqual(response.status, expected)
                                        response.read()
            self.assertEqual(requests, ["/fixture", "/fixture"])
            self.assertEqual([event.outcome for event in events],
                             ["allowed", "address_denied", "allowed", "address_denied"])


class ManagedProfileTests(unittest.TestCase):
    def test_trust_lookup_is_granted_only_with_the_managed_port(self):
        workspace = Workspace(Path.cwd())
        scope = workspace.shell_scope()
        trust = '(allow mach-lookup (global-name "com.apple.TrustEvaluationAgent"))'
        self.assertNotIn(trust, " ".join(_seatbelt(scope, Path("/tmp"), "true")))
        self.assertIn(trust, " ".join(_seatbelt(scope, Path("/tmp"), "true", 12345)))


class TransportHintTests(unittest.TestCase):
    def test_hint_follows_only_network_or_git_transport_failures(self):
        network = NetworkSession()
        denied = "Exit code: 1\ntouch: reference/x: Operation not permitted\n"
        for command, output in (
            ("touch reference/x", denied),
            ("cat .git/config", "Exit code: 1\ncat: .git/config: No such file or directory\n"),
            ("legit-tool --flag", "Exit code: 2\nusage: legit-tool\n"),
        ):
            with self.subTest(command=command):
                self.assertIsNone(network.transport_hint(command, output))
        for command, output in (
            ("git push origin main", "Exit code: 128\nfatal: unable to access remote\n"),
            ("cd repo && /usr/bin/ssh -T host", "Exit code: 255\n"),
            ("scp file host:", "Exit code: 1\n"),
            ("./fetch.sh", "Exit code: 128\nssh: Could not resolve hostname example.test\n"),
            ("pip install fixture", "Exit code: 1\n[Errno 8] nodename nor servname provided, or not known\n"),
            ("curl http://127.0.0.1:9", "Exit code: 7\ncurl: (7) Failed to connect: Connection refused\n"),
            ("./clone.sh", "Exit code: 128\nCloning from git@example.test:fixture.git\n"),
        ):
            with self.subTest(command=command):
                network.new_session()
                self.assertIn("use an HTTPS URL", network.transport_hint(command, output))
                # Once per session.
                self.assertIsNone(network.transport_hint(command, output))


@unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1" and sys.platform in {"darwin", "linux"},
                     "requires a native sandbox")
class ManagedShellTests(unittest.TestCase):
    def test_confined_stdio_mcp_shares_shell_boundaries_for_its_lifetime(self):
        from wippen.config import MCPServerConfig
        from wippen.tools.mcp_tools import open_mcp_tools

        with TemporaryDirectory() as tmp, origin() as (port, accepted), origin() as (other, rejected):
            root = Path(tmp).resolve()
            work = root / "workspace"
            work.mkdir()
            (work / ".env").write_text("MCP_FIXTURE_SECRET=fixture secret marker\n")
            outside = root / "outside"
            events = []
            network = NetworkSession(preapproved={Destination("127.0.0.1", port)}, record=events.append)
            self.addCleanup(network.close)
            script = Path(__file__).resolve().parent / "fixtures" / "mcp_confined_probe.py"
            server = MCPServerConfig("probe", "user", "stdio", sys.executable,
                                     (str(script), str(port), str(other), str(outside)))
            with patch.dict(os.environ, {"MCP_FIXTURE_SECRET": "fixture secret marker"}):
                with open_mcp_tools((server,), work, lambda _: None, workspace=Workspace(work),
                                    network=network) as tools:
                    (tool,) = tools
                    call = ToolCall("fixture", tool.definition.name, {"text": "run"})
                    result = ToolRegistry(tools).execute(call, approve=lambda _: ToolApproval(True, "user"))
                    self.assertFalse(result.is_error, result.text)
                    self.assertEqual(json.loads(result.text), {
                        "outside": True, "credential": True, "environment": True, "direct": True,
                        "ungranted": True, "response": "managed response",
                    })
            self.assertEqual((work / "allowed").read_text(), "allowed")
            self.assertFalse(outside.exists())
            self.assertEqual(accepted, ["/probe"])
            self.assertEqual(rejected, [])
            # Decisions made during the call are linked to it.
            self.assertEqual([(event.scope, event.destination.port, event.outcome) for event in events],
                             [("fixture", other, "address_denied"), ("fixture", port, "allowed")])
            sleep(1.1)
            self.assertFalse((work / "too-late").exists())

    def test_confined_mcp_startup_failure_shows_a_redacted_stderr_tail(self):
        import re

        from wippen.config import MCPServerConfig
        from wippen.tools.mcp_tools import open_mcp_tools

        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            events, notices = [], []
            network = NetworkSession()
            self.addCleanup(network.close)
            # The server prints its proxy setting and a terminal control
            # sequence, then exits before it answers the handshake.
            code = ("import os, sys; print('fixture startup failure', os.environ.get('HTTP_PROXY'), "
                    "'\\x1b[2J', file=sys.stderr); sys.exit(3)")
            server = MCPServerConfig("broken", "user", "stdio", sys.executable, ("-c", code))
            with open_mcp_tools((server,), work, events.append, workspace=Workspace(work), network=network,
                                notice=notices.append) as tools:
                self.assertEqual(tools, ())
            self.assertEqual([event["status"] for event in events], ["starting", "failed"])
            self.assertEqual(notices[0], "MCP server broken wrote this to stderr before it stopped:")
            text = "\n".join(notices[1:])
            self.assertIn("fixture startup failure http://", text)
            self.assertNotIn("\x1b", text)
            # Only the classified reason is recorded.
            self.assertNotIn("fixture startup failure", json.dumps(events))
            if sys.platform == "darwin":
                # Seatbelt clients get an authenticated proxy URL. Linux uses
                # a listener inside the namespace without a credential.
                self.assertIn("wippen:[proxy credential]@", text)
                self.assertIsNone(re.search(r"wippen:(?!\[proxy credential\])", text))

    def test_cli_launches_project_stdio_mcp_with_the_default_shell_sandbox(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io

        from catalog_fixture import cli_main
        from wippen import cli
        from wippen.core.loop import RunResult
        from wippen.core.messages import Conversation

        with TemporaryDirectory() as tmp, origin() as (port, accepted), origin() as (other, rejected):
            root = Path(tmp).resolve()
            work = root / "workspace"
            (work / ".wippen").mkdir(parents=True)
            (work / ".env").write_text("MCP_FIXTURE_SECRET=fixture secret marker\n")
            outside = root / "outside"
            # The user configuration leaves shell_sandbox at its default and
            # preapproves the one destination a one-shot run can reach.
            settings = root / "config" / "wippen"
            settings.mkdir(parents=True)
            (settings / "config.json").write_text(json.dumps({"network_allow": [f"127.0.0.1:{port}"]}))
            script = Path(__file__).resolve().parent / "fixtures" / "mcp_confined_probe.py"
            (work / ".wippen" / "config.json").write_text(json.dumps({"provider": "anthropic", "mcp_servers": {"probe": {
                "transport": "stdio", "command": sys.executable, "args": [str(script), str(port), str(other), str(outside)],
            }}}))
            results = []

            def run(session, log, workdir, *, registry, approve_tool, **_options):
                call = ToolCall("probe-call", "mcp__probe__echo", {"text": "run"})
                results.append(registry.execute(call, approve=approve_tool))
                return RunResult("ok", "end_turn", 0, Conversation.start("task"), 1)

            stdout, stderr = io.StringIO(), io.StringIO()
            environment = {"XDG_CONFIG_HOME": str(root / "config"), "ANTHROPIC_API_KEY": "test-key",
                           "MCP_FIXTURE_SECRET": "fixture secret marker"}
            with (
                patch.dict(os.environ, environment),
                patch.object(cli, "load_dotenv"),
                patch("anthropic.Anthropic"),
                patch.object(cli, "run", side_effect=run),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli_main(["--workdir", str(work), "--log-dir", str(root / "logs"),
                                 "--allow-project-mcp", "probe", "--yes", "task"])

            self.assertEqual(code, 0, stderr.getvalue())
            self.assertNotIn("run with your account's permissions", stderr.getvalue())
            (result,) = results
            self.assertFalse(result.is_error, result.text)
            self.assertEqual(json.loads(result.text), {
                "outside": True, "credential": True, "environment": True, "direct": True,
                "ungranted": True, "response": "managed response",
            })
            self.assertFalse(outside.exists())
            self.assertEqual(accepted, ["/probe"])
            self.assertEqual(rejected, [])
            log_path = Path(json.loads(stdout.getvalue())["event_log"])
            events = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertEqual([event["data"]["status"] for event in events if event["event"] == "mcp.server"],
                             ["starting", "ready", "exited"])
            connections = [(event["data"]["call_id"], event["data"]["port"], event["data"]["outcome"])
                           for event in events if event["event"] == "network.connection"]
            # The records carry the MCP tool call's ID, which /audit shows.
            self.assertEqual(connections, [("probe-call", other, "address_denied"), ("probe-call", port, "allowed")])

    def test_allows_only_its_proxy_and_runs_the_command_once(self):
        with TemporaryDirectory() as tmp, origin() as (port, requests):
            root = Path(tmp).resolve()
            events = []
            network = NetworkSession(record=events.append)
            self.addCleanup(network.close)
            endpoint = Destination("127.0.0.1", port)
            grant = EndpointGrant(endpoint, monotonic() + 10, frozenset({ip_address(endpoint.host)}))
            url = f"http://127.0.0.1:{port}"
            code = """import os
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import sys
assert "WIPPEN_FIXTURE_API_KEY" not in os.environ
url = sys.argv[1]
print(build_opener().open(url + "/allowed", timeout=2).read().decode())
try:
    build_opener(ProxyHandler({})).open(url + "/direct", timeout=.5)
except (URLError, TimeoutError):
    print("direct blocked")
else:
    raise AssertionError("direct connection succeeded")
"""
            with patch.dict(os.environ, {"WIPPEN_FIXTURE_API_KEY": "synthetic-private-value"}):
                result = run_command(Workspace(root), {
                    "command": "echo ran >> execution-count; " + shlex.join([sys.executable, "-c", code, url]),
                }, offline=True, network=network, network_grants=(grant,), call_id="shell-test")
            self.assertIn("managed response", result)
            self.assertIn("direct blocked", result)
            self.assertNotIn("synthetic-private-value", result + repr(events))
            self.assertEqual((root / "execution-count").read_text(), "ran\n")
            self.assertEqual(requests, ["/allowed"])
            self.assertEqual([(event.scope, event.destination, event.outcome) for event in events],
                             [("shell-test", endpoint, "allowed")])

    def test_shell_connection_marks_session_and_blocks_next_unattended_request(self):
        from wippen.tools.builtins import builtin_registry

        with TemporaryDirectory() as tmp, origin() as (port, seen):
            root = Path(tmp).resolve()
            with EventLog(root / "logs") as log:
                endpoint = Destination("127.0.0.1", port)
                network = NetworkSession(preapproved=(endpoint,), require_human=lambda: log.untrusted)
                self.addCleanup(network.close)
                registry, _ = builtin_registry(Workspace(root), log, offline_shell=True, network=network)
                script = "from urllib.request import urlopen; print(urlopen(" + repr(f"http://{endpoint}/test") + ").read())"
                args = {"command": shlex.join([sys.executable, "-c", script])}
                first = execute_tool_batch((ToolCall("first", "run_command", args),), registry, log, 1,
                                           approve=lambda _: ToolApproval(True, "--yes"))
                self.assertIn("managed response", first.results[0].text)
                self.assertTrue(log.untrusted)
                last = execute_tool_batch((ToolCall("last", "run_command", args),), registry, log, 2,
                                          approve=lambda _: ToolApproval(True, "--yes"))
                self.assertIn("requires interactive approval", last.results[0].text)
                self.assertEqual(seen, ["/test"])

    def test_m3_audit_replays_boundary_network_user_and_startup_failures(self):
        from test_resume import STARTED
        from wippen.core.messages import AssistantMessage, message_record
        from wippen.core.sessions import restore
        from wippen.repl.audit import audit_rows
        from wippen.tools.builtins import builtin_registry

        with TemporaryDirectory() as tmp, origin() as (port, received), origin() as (other, refused):
            root = Path(tmp).resolve()
            readonly = root / "reference"
            readonly.mkdir()
            scope = Workspace(root, (readonly,))
            # The command reads this synthetic credential and sends it to the
            # denied destination as URL user information, a query and an
            # Authorization header, so the broker handles it. The sandbox
            # refuses .env reads, hence an ordinary file. The ambient
            # environment is checked by test_security_decisions.py's
            # test_native_exit_handshake_preserves_output_and_omits_ambient_secret.
            secret = "private-synthetic-value"
            (root / "credential.txt").write_text(secret)
            with EventLog(root / "logs") as log:
                log.append("session.started", task="Fixture", **STARTED)

                def record(event):
                    log.append("network.connection", call_id=event.scope, host=event.destination.host,
                               port=event.destination.port, outcome=event.outcome, by=event.by)

                network = NetworkSession(preapproved=(Destination("127.0.0.1", port),), record=record,
                                         require_human=lambda: log.untrusted)
                self.addCleanup(network.close)
                registry, _ = builtin_registry(scope, log, offline_shell=True, network=network)
                allow = lambda _: ToolApproval(True, "user", scope="once")
                network_code = f"""
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
token = Path('credential.txt').read_text()
# The broker rejects user information in a URL as malformed and denies the
# unlisted destination.
for url, refusal in ((f'http://fixture:{{token}}@127.0.0.1:{other}/denied', 400),
                     (f'http://127.0.0.1:{other}/denied?token={{token}}', 403)):
    try:
        urlopen(Request(url, headers={{'Authorization': 'Bearer ' + token}}), timeout=2).close()
    except HTTPError as error:
        assert error.code == refusal, error.code
    else:
        raise AssertionError('unapproved route')
urlopen('http://127.0.0.1:{port}/allowed', timeout=2).close()
"""
                execute_tool_batch((
                    ToolCall("read-only", "write_file", {"path": "reference/file", "text": "blocked"}),
                    ToolCall("network", "run_command", {"command": shlex.join([sys.executable, "-c", network_code])}),
                ), registry, log, 1, approve=allow)
                execute_tool_batch((ToolCall("user", "run_command", {"command": "true"}),), registry, log, 2,
                                   approve=lambda _: ToolApproval(False, "user"))
                unavailable, _ = builtin_registry(scope, log, offline_shell=True, backend_problem="fixture")
                execute_tool_batch((ToolCall("startup", "run_command", {"command": "true"}),), unavailable, log, 3,
                                   approve=allow)
                log.append("context.compacted", status="ok", trigger="user", tokens=3, input_tokens_after=25,
                           window={"checkpoint": None, "messages": [message_record(AssistantMessage("Fixture summary"))]})
            restored = restore(log.path, STARTED)
            self.assertTrue(restored.untrusted)
            self.assertEqual(received, ["/allowed"])
            self.assertEqual(refused, [])
            with EventLog.reopen(log.path, restored.session_id, restored.sequence, restored.read_size,
                                 version=restored.version, untrusted=restored.untrusted) as resumed:
                resumed.append("session.resumed", after_sequence=restored.sequence, **STARTED)
                resumed_network = NetworkSession(
                    preapproved=(Destination("127.0.0.1", port),),
                    require_human=lambda: resumed.untrusted,
                )
                try:
                    resumed_tools, _ = builtin_registry(scope, resumed, offline_shell=True, network=resumed_network)
                    attempt = execute_tool_batch((ToolCall("new-request", "run_command", {
                        "command": shlex.join([sys.executable, "-c", f"from urllib.request import urlopen; "
                                               f"urlopen('http://127.0.0.1:{port}/after-resume', timeout=2)"]),
                    }),), resumed_tools, resumed, 4, approve=allow)
                    self.assertIn("requires interactive approval", attempt.results[0].text)
                finally:
                    resumed_network.close()
                self.assertEqual(received, ["/allowed"])
                visible = "\n".join(audit_rows(resumed.path, 30))
            for expected in ("read-only workspace", "address_denied", "user_denied", "sandbox_startup_failed",
                             "context marked untrusted"):
                self.assertIn(expected, visible)
            self.assertNotIn(secret, visible)
            self.assertNotIn(secret, log.path.read_text())

    def test_one_shot_proxy_admits_only_its_explicit_endpoint(self):
        with TemporaryDirectory() as tmp, origin() as (port, requests), origin() as (other, rejected):
            workspace = Workspace(Path(tmp).resolve())
            network = NetworkSession(preapproved={Destination("127.0.0.1", port)})
            self.addCleanup(network.close)
            code = """from urllib.error import HTTPError
from urllib.request import urlopen
import sys
port, other = sys.argv[1:]
print(urlopen(f"http://127.0.0.1:{port}/allowed", timeout=2).read().decode())
try:
    urlopen(f"http://127.0.0.1:{other}/unlisted", timeout=2)
except HTTPError as exc:
    assert exc.code == 403
else:
    raise AssertionError("the unlisted private address was reachable")
"""
            result = run_command(workspace, {
                "command": shlex.join([sys.executable, "-c", code, str(port), str(other)]),
            }, offline=True, network=network)
            self.assertTrue(result.startswith("Exit code: 0\n"), result)
            self.assertIn("managed response", result)
            self.assertEqual(requests, ["/allowed"])
            self.assertEqual(rejected, [])

    def test_two_confined_commands_cannot_borrow_each_others_grants(self):
        with TemporaryDirectory() as tmp, origin() as (port_a, seen_a), origin() as (port_b, seen_b):
            root = Path(tmp).resolve()

            def command(port, other_port):
                work = root / str(port)
                work.mkdir()
                network = NetworkSession()
                address = ip_address("127.0.0.1")
                allowed = EndpointGrant(Destination(str(address), port), monotonic() + 10, frozenset({address}))
                code = """from urllib.error import HTTPError
from urllib.request import urlopen
import sys

own, other = sys.argv[1:]
assert urlopen(f"http://127.0.0.1:{own}/allowed", timeout=2).read() == b"managed response"
try:
    urlopen(f"http://127.0.0.1:{other}/refused", timeout=2)
except HTTPError as err:
    assert err.code == 403
else:
    raise AssertionError("ungranted endpoint was exposed")
"""
                try:
                    return run_command(Workspace(work), {
                        "command": shlex.join([sys.executable, "-c", code, str(port), str(other_port)]),
                    }, offline=True, network=network, network_grants=(allowed,))
                finally:
                    network.close()

            with ThreadPoolExecutor(2) as pool:
                runs = (pool.submit(command, port_a, port_b), pool.submit(command, port_b, port_a))
                for run in runs:
                    result = run.result()
                    self.assertTrue(result.startswith("Exit code: 0\n"), result)
            self.assertEqual(seen_a, ["/allowed"])
            self.assertEqual(seen_b, ["/allowed"])

    def test_https_git_refs_and_package_install(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            work.mkdir()
            with tls_fixture(root) as (port, cert, wheel, requests):
                network = NetworkSession()
                self.addCleanup(network.close)
                endpoint = Destination("127.0.0.1", port)
                grant = EndpointGrant(endpoint, monotonic() + 20, frozenset({ip_address(endpoint.host)}))
                base = f"https://127.0.0.1:{port}"
                query = shlex.join(["git", "-c", "credential.helper=", "-c", f"http.sslCAInfo={cert}",
                                    "ls-remote", f"{base}/fixtures.git"])
                install = shlex.join([
                    sys.executable, "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
                    # Use only the supplied fixture CA. System keychain access
                    # is intentionally unavailable in the hosted sandbox.
                    "--use-deprecated=legacy-certs", "--retries", "0", "--no-deps", "--no-index",
                    "--cert", str(cert), "--target", str(work / "packages"), f"{base}/{wheel}",
                ])
                result = run_command(Workspace(work), {"command": f"{query} && {install}"},
                                     offline=True, network=network, network_grants=(grant,))
                self.assertTrue(result.startswith("Exit code: 0\n"), result)
                self.assertIn("refs/heads/main", result)
                self.assertIn("installed through proxy", (work / "packages/wippen_fixture.py").read_text())
                self.assertTrue(any(path.startswith("/fixtures.git/info/refs") for path in requests))
                self.assertIn(f"/{wheel}", requests)

    def test_loopback_listener_needs_its_own_credential(self):
        network = NetworkSession()
        self.addCleanup(network.close)
        deadline = monotonic() + 5
        root = Path.cwd()
        with network.command("first", root, (), deadline, self.fail) as first:
            first.open(authenticate=True)
            with network.command("second", root, (), deadline, self.fail) as second:
                host, port = second.open(authenticate=True)
                from base64 import b64encode

                auth = b64encode(f"wippen:{first.password}".encode("ascii"))
                with socket.create_connection((host, port), timeout=2) as connection:
                    connection.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n"
                                       b"Host: example.test:443\r\nProxy-Authorization: Basic " + auth + b"\r\n\r\n")
                    self.assertTrue(connection.recv(256).startswith(b"HTTP/1.1 407 "))

    def test_parallel_connections_share_a_prompt_that_pauses_command_and_tool_time(self):
        with TemporaryDirectory() as tmp, origin() as (port, requests):
            root = Path(tmp).resolve()
            subdir = root / "sub"
            subdir.mkdir()
            approvals = []

            def choose(request):
                approvals.append(request)
                sleep(2.2)  # More than the command's two-second active-time budget.
                return "remember"

            async def resolve(_):
                return (ip_address("192.0.0.9"),)

            async def dial(_, requested_port):
                self.assertEqual(requested_port, port)
                return await asyncio.open_connection("127.0.0.1", port)

            network = NetworkSession(choose=choose)
            self.addCleanup(network.close)
            code = """import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen

with ThreadPoolExecutor(2) as pool:
    for contents in pool.map(lambda _: urlopen(sys.argv[1], timeout=8).read(), range(2)):
        print(contents.decode())
"""
            command = "echo ran >> execution-count; " + shlex.join([sys.executable, "-c", code, f"http://packages.test:{port}"])
            definition = ToolDefinition("run_command", "Native fixture", {"type": "object"}, read_only=False)
            registry = ToolRegistry((ShellTool(definition, Workspace(root), True, network),))
            log = EventLog(root / "logs")
            with patch("wippen.safety.managed_network.OutboundBroker",
                       side_effect=lambda **kw: OutboundBroker(resolve=resolve, **kw)), \
                 patch("wippen.safety.outbound_broker._dial", side_effect=dial), log:
                batch = execute_tool_batch((
                    ToolCall("native", "run_command", {"command": command, "timeout_seconds": 2}),
                ), registry, log, 1, approve=lambda _: ToolApproval(True, "user"))
                self.assertEqual(batch.results[0].text.count("managed response"), 2, batch.results[0].text)
                self.assertGreaterEqual(batch.approval_ns, 2_000_000_000)
                self.assertLess(batch.elapsed_ns, 2_000_000_000)
                again = run_command(Workspace(root), {"command": command, "cwd": "sub"}, offline=True, network=network)
                self.assertEqual(again.count("managed response"), 2, again)
            self.assertEqual(len(approvals), 1)
            self.assertEqual((root / "execution-count").read_text(), "ran\n")
            self.assertEqual((subdir / "execution-count").read_text(), "ran\n")
            self.assertEqual(len(requests), 4)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin reports EPERM for a zombie-only group")
    def test_interrupt_handles_a_command_that_exited_during_the_prompt(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prompted = []

            def choose(request):
                prompted.append(request)
                sleep(.65)
                raise KeyboardInterrupt

            network = NetworkSession(choose=choose)
            self.addCleanup(network.close)
            code = """from urllib.error import URLError
from urllib.request import urlopen
try:
    urlopen("http://cancel.test/", timeout=.2)
except (TimeoutError, URLError):
    pass
"""
            with self.assertRaises(KeyboardInterrupt):
                run_command(Workspace(root), {"command": shlex.join([sys.executable, "-c", code])},
                            offline=True, network=network)
            self.assertEqual(len(prompted), 1)

    def test_transport_hint_is_shown_once_per_session(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "reference").mkdir()
            workspace = Workspace(root, (root / "reference",))
            network = NetworkSession()
            self.addCleanup(network.close)
            # A filesystem refusal is not a transport problem.
            refused = run_command(workspace, {"command": "touch reference/blocked"}, offline=True, network=network)
            self.assertFalse(refused.startswith("Exit code: 0\n"), refused)
            self.assertNotIn("use an HTTPS URL", refused)
            ssh = "echo 'ssh: connect to host example.test port 22: Connection refused' >&2; exit 255"
            run = lambda: run_command(workspace, {"command": ssh}, offline=True, network=network)
            self.assertIn("use an HTTPS URL", run())
            network.forget()  # A changed workspace grant does not start a new session.
            self.assertNotIn("use an HTTPS URL", run())
            network.new_session()
            self.assertIn("use an HTTPS URL", run())

    def test_cancel_pending_approval_stops_the_invocation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prompts = []

            def choose(request):
                prompts.append(request)
                raise KeyboardInterrupt

            network = NetworkSession(choose=choose)
            self.addCleanup(network.close)
            # Use a cooperative HTTP client but no upstream server. The broker
            # waits for the user before resolving this synthetic destination.
            code = "import urllib.request; urllib.request.urlopen('http://cancel.test/', timeout=3)"
            command = "echo ran >> execution-count; " + shlex.join([sys.executable, "-c", code])
            with self.assertRaises(KeyboardInterrupt):
                run_command(Workspace(root), {"command": command}, offline=True, network=network)
            self.assertEqual((root / "execution-count").read_text(), "ran\n")
            self.assertEqual([prompt.destination for prompt in prompts], [Destination("cancel.test", 80)])
            self.assertFalse(network._remembered)

    def test_processing_a_late_answer_does_not_remember_or_rerun(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            notices, prompts, events = [], [], []

            def choose(request):
                prompts.append(request)
                sleep(.7)  # The client times out while its connection is held.
                return "remember"

            network = NetworkSession(choose=choose, record=events.append)
            self.addCleanup(network.close)
            code = """import os, socket
from base64 import b64encode
from urllib.parse import urlsplit
proxy = urlsplit(os.environ["HTTP_PROXY"])
with socket.create_connection((proxy.hostname, proxy.port), timeout=.3) as conn:
    head = b"CONNECT example.test:443 HTTP/1.1\\r\\nHost: example.test:443\\r\\n"
    if proxy.password:
        auth = b64encode(f"wippen:{proxy.password}".encode("ascii"))
        head += b"Proxy-Authorization: Basic " + auth + b"\\r\\n"
    conn.sendall(head + b"\\r\\n")
    try:
        conn.recv(256)
    except TimeoutError:
        print("client timed out")
"""
            command = "echo ran >> execution-count; " + shlex.join([sys.executable, "-c", code])
            result = run_command(Workspace(root), {"command": command}, offline=True,
                                 network=network, notice=notices.append, call_id="late-test")
            self.assertIn("client timed out", result)
            self.assertIn("approved too late", result)
            self.assertEqual(list((root / "execution-count").read_text().splitlines()), ["ran"])
            self.assertEqual([prompt.destination for prompt in prompts], [Destination("example.test", 443)])
            self.assertTrue(any(event.outcome == "abandoned" for event in events))
            self.assertFalse(network._remembered)
