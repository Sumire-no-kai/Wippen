"""Restart the CLI after a real stdio MCP service commits without a usable reply."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from traceback import print_exc
from unittest.mock import patch

import anthropic
import httpx2
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from catalog_fixture import cli_main
from test_repl_features import sse
from wippen import cli
from wippen.repl.interaction import Approval, ApprovalChoice
from wippen.repl.session import Repl
from wippen.tools import mcp_tools


OPERATION = "fixture-operation"
CREATE, LOOKUP = "mcp__tickets__create", "mcp__tickets__lookup"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_tickets.py"


def bounded_calls(stop, evidence):
    """Give a short deadline only to calls the fixture withholds and the test expects to time out.

    Startup, discovery and answered calls keep Wippen's default deadlines, and
    a create during which the test kills Wippen gets a long one. A loaded
    machine then cannot turn an answered call or a pending kill into a timeout.
    """
    original = mcp_tools._invoke

    async def invoke(client, name, arguments, timeout, *rest):
        expected = stop == "timeout" if name == "create" else evidence == "timeout"
        return await original(client, name, arguments, 2.0 if expected else 60.0, *rest)

    return invoke


def run_cli(root, stop, evidence, session=None):
    """One process with scripted model replies and the actual CLI, journal and MCP transport."""
    turn = 0

    def reply(request):
        nonlocal turn
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 100})
        turn += 1
        if session is None:
            if turn == 1:
                return sse("tool_use", tool=("load-create", "load_tool", {"name": CREATE}))
            if turn == 2:
                return sse("tool_use", tool=("create", CREATE, {"operation_id": OPERATION}))
            return sse("end_turn", text="The write was not confirmed.")
        messages = json.loads(request.content)["messages"]
        blocks = [block for message in messages for block in message["content"] if isinstance(block, dict)]
        results = {block["tool_use_id"]: block for block in blocks if block["type"] == "tool_result"}
        if turn == 1:
            return sse("tool_use", tool=("load-lookup", "load_tool", {"name": LOOKUP}))
        if turn == 2:
            original, = [block for block in blocks if block["type"] == "tool_use" and block["name"] == CREATE]
            failure = results[original["id"]]
            assert failure["is_error"], failure
            evidence = json.dumps(failure["content"]).lower()
            assert "outcome is unknown" in evidence or "may or may not have run" in evidence, failure
            return sse("tool_use", tool=("lookup", LOOKUP, original["input"]))
        lookup = results["lookup"]
        content = lookup["content"]
        text = content if isinstance(content, str) else "\n".join(part.get("text", "") for part in content)
        found = text if not lookup.get("is_error") and text.startswith("TICKET-") else None
        return sse("end_turn", text=found or "Ticket outcome unknown.")

    def response(request):
        try:
            return reply(request)
        except Exception:
            print_exc()
            return httpx2.Response(400, json={"error": {"message": "Unexpected request in the offline fixture."}})

    client = anthropic.Anthropic(api_key="fixture-key", max_retries=0,
                                 http_client=httpx2.Client(transport=httpx2.MockTransport(response)))
    environment = {
        "ANTHROPIC_API_KEY": "fixture-key", "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "state"), "XDG_CACHE_HOME": str(root / "cache"),
    }

    with create_pipe_input() as keyboard:
        class FixtureRepl(Repl):
            def __init__(self, settings):
                super().__init__(settings, input=keyboard, output=DummyOutput())

            def approve(self, request, *, human_only=False):
                assert request.tool in (CREATE, LOOKUP), request
                return Approval(ApprovalChoice.ALLOW_ONCE)

        keyboard.send_text(("Recover the existing ticket." if session else "Create the ticket.") + "\r/quit\r")
        options = ["--provider", "anthropic", "--model", "claude-haiku-5-5", "--workdir", str(root),
                   "--log-dir", str(root / "logs")]
        if session:
            options.extend(("--resume", session))
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("wippen.repl.session.Repl", FixtureRepl),
            patch("anthropic.Anthropic", return_value=client),
            patch.object(mcp_tools, "_invoke", bounded_calls(stop, evidence)),
        ):
            return cli_main(options)


class TicketRecoveryTests(unittest.TestCase):
    def test_lookup_after_process_stop_recorded_timeout_or_disconnect(self):
        cases = [(stop, evidence) for stop in ("process", "timeout")
                 for evidence in ("found", "inconclusive", "timeout")]
        # The lookup does not depend on how the first run ended, so one
        # evidence case covers a service that disconnects after committing.
        cases.append(("disconnect", "found"))
        for stop, evidence in cases:
            with self.subTest(stop=stop, evidence=evidence), TemporaryDirectory() as directory:
                self.check_recovery(Path(directory), stop, evidence)

    def check_recovery(self, root, stop, evidence):
        config = root / "config" / "wippen" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"shell_sandbox": False, "memory": {"read": "off", "write": "off"},
                                     "mcp_servers": {"tickets": {
                                         "transport": "stdio", "command": sys.executable,
                                         "args": [str(FIXTURE), str(root), evidence,
                                                  "exit" if stop == "disconnect" else "withhold"],
                                     }}}), encoding="utf-8")
        command = [sys.executable, str(Path(__file__).resolve()), str(root), stop, evidence]
        environment = os.environ | {"PYTHONPATH": str(FIXTURE.parents[2])}
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=environment) as first:
            try:
                if stop == "process":
                    # Kill only the Wippen child, after the service's atomic commit.
                    # Committing takes several seconds even on an idle machine.
                    deadline = monotonic() + 60
                    while not (root / "tickets.json").exists() and first.poll() is None and monotonic() < deadline:
                        sleep(0.01)
                    if not (root / "tickets.json").exists():
                        if first.poll() is None:
                            first.kill()
                        stdout, stderr = first.communicate()
                        self.fail("service did not commit\n" + stdout + stderr)
                    first.kill()
                stdout, stderr = first.communicate(timeout=60)
            finally:
                if first.poll() is None:
                    first.kill()
                    first.communicate()
            if stop != "process":
                self.assertEqual(first.returncode, 0, stdout + stderr)

        log, = (root / "logs").glob("*.jsonl")
        def records():
            return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        before = records()
        self.assertEqual([row["data"]["call_id"] for row in before if row["event"] == "tool.started"],
                         ["load-create", "create"])
        finished = [row["data"] for row in before if row["event"] == "tool.finished" and row["data"]["call_id"] == "create"]
        if stop == "process":
            self.assertEqual(finished, [])
        else:
            result, = finished
            self.assertTrue(result["is_error"])
            self.assertIn({"timeout": "timed out.", "disconnect": "disconnected."}[stop], result["text"])
            self.assertIn("The outcome is unknown.", result["text"])

        resumed = subprocess.run([*command, log.stem], capture_output=True, text=True, timeout=60, env=environment)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(list((root / "logs").glob("*.jsonl")), [log])
        after = records()
        self.assertIn("session.resumed", [row["event"] for row in after[len(before):]])
        expected = "TICKET-1" if evidence == "found" else "Ticket outcome unknown."
        self.assertEqual(after[-1]["data"]["answer"], expected, resumed.stdout + resumed.stderr)
        self.assertEqual(json.loads((root / "tickets.json").read_text()), {OPERATION: "TICKET-1"})
        attempts = (root / "attempts.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in attempts], [["create", OPERATION], ["lookup", OPERATION]])


if __name__ == "__main__":
    sys.exit(run_cli(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) == 5 else None))
