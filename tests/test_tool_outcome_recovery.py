"""Recover after a real stdio MCP service commits a write without a usable reply."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from traceback import print_exc
from unittest.mock import Mock, patch

import anthropic
import httpx2
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from catalog_fixture import cli_main
from test_repl_features import sse
from wippen import cli
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import (
    UNKNOWN_OUTCOME_REPEAT, MandatoryApproval, ToolApproval, ToolDefinition, ToolError, ToolRegistry,
)
from wippen.repl.interaction import Approval, ApprovalChoice
from wippen.repl.session import Repl
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools import mcp_tools


OPERATION = "fixture-operation"
CREATE, LOOKUP = "mcp__tickets__create", "mcp__tickets__lookup"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_tickets.py"


def bounded_calls(short):
    """Give a short deadline only to calls the fixture withholds and the test expects to time out.

    `short` names those tools. Startup, discovery and answered calls keep
    Wippen's default deadlines, and a create during which the test kills
    Wippen gets a long one. A loaded machine then cannot turn an answered
    call or a pending kill into a timeout.
    """
    original = mcp_tools._invoke

    async def invoke(client, name, arguments, timeout, *rest):
        return await original(client, name, arguments, 2.0 if name in short else 60.0, *rest)

    return invoke


def tool_blocks(body):
    """The tool calls and the results by call ID in one model request."""
    blocks = [block for message in body["messages"] for block in message["content"] if isinstance(block, dict)]
    return ([block for block in blocks if block["type"] == "tool_use"],
            {block["tool_use_id"]: block for block in blocks if block["type"] == "tool_result"})


def scripted_cli(root, reply, options, *, keys=None, short=(), approve=None):
    """Run the actual CLI, journal and MCP transport with scripted model replies.

    `reply` gets each request body. `keys` drives the REPL; without them,
    `options` end with a one-shot task. `approve(request, human_only)`
    answers the REPL's approval prompts and by default allows once.
    """
    def response(request):
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 100})
        try:
            return reply(json.loads(request.content))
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
                return approve(request, human_only) if approve else Approval(ApprovalChoice.ALLOW_ONCE)

        if keys is not None:
            keyboard.send_text(keys)
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("wippen.repl.session.Repl", FixtureRepl),
            patch("anthropic.Anthropic", return_value=client),
            patch.object(mcp_tools, "_invoke", bounded_calls(short)),
        ):
            return cli_main(["--provider", "anthropic", "--model", "claude-haiku-5-5", "--workdir", str(root),
                             "--log-dir", str(root / "logs"), *options])


def run_lookup(root, stop, evidence, session=None):
    """Create a ticket, or after a resume look it up. The test runs this in a child process it can kill."""
    turn = 0

    def reply(body):
        nonlocal turn
        turn += 1
        if session is None:
            if turn == 1:
                return sse("tool_use", tool=("load-create", "load_tool", {"name": CREATE}))
            if turn == 2:
                return sse("tool_use", tool=("create", CREATE, {"operation_id": OPERATION}))
            return sse("end_turn", text="The write was not confirmed.")
        calls, results = tool_blocks(body)
        if turn == 1:
            return sse("tool_use", tool=("load-lookup", "load_tool", {"name": LOOKUP}))
        if turn == 2:
            original, = [call for call in calls if call["name"] == CREATE]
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

    keys = ("Recover the existing ticket." if session else "Create the ticket.") + "\r/quit\r"
    short = {name for name, withheld in (("create", stop == "timeout"), ("lookup", evidence == "timeout")) if withheld}
    return scripted_cli(root, reply, ["--resume", session] if session else [], keys=keys, short=short)


def repeat_create(turns):
    """A model that loads the create tool and then calls it `turns` times with the same arguments."""
    turn = 0

    def reply(body):
        nonlocal turn
        turn += 1
        if turn == 1:
            return sse("tool_use", tool=(f"load-{len(body['messages'])}", "load_tool", {"name": CREATE}))
        if turn <= 1 + turns:
            return sse("tool_use", tool=(f"create-{len(body['messages'])}", CREATE, {"operation_id": OPERATION}))
        return sse("end_turn", text="Stopped.")

    return reply


def configure(root, evidence, after_create="withhold"):
    config = root / "config" / "wippen" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"shell_sandbox": False, "memory": {"read": "off", "write": "off"},
                                 "mcp_servers": {"tickets": {
                                     "transport": "stdio", "command": sys.executable,
                                     "args": [str(FIXTURE), str(root), evidence, after_create],
                                 }}}), encoding="utf-8")


def records(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def attempts(root):
    return [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]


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

    def first_run(self, root, stop, evidence):
        """Run the first CLI process until the create stops as `stop` says, and return its log."""
        configure(root, evidence, "exit" if stop == "disconnect" else "withhold")
        command = [sys.executable, str(Path(__file__).resolve()), str(root), stop, evidence]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=self.environment) as first:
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
        return command, log

    @property
    def environment(self):
        return os.environ | {"PYTHONPATH": str(FIXTURE.parents[2])}

    def check_recovery(self, root, stop, evidence):
        command, log = self.first_run(root, stop, evidence)
        before = records(log)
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
            self.assertEqual(result["outcome"], "unknown")

        resumed = subprocess.run([*command, log.stem], capture_output=True, text=True, timeout=60, env=self.environment)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(list((root / "logs").glob("*.jsonl")), [log])
        after = records(log)
        self.assertIn("session.resumed", [row["event"] for row in after[len(before):]])
        expected = "TICKET-1" if evidence == "found" else "Ticket outcome unknown."
        self.assertEqual(after[-1]["data"]["answer"], expected, resumed.stdout + resumed.stderr)
        self.assertEqual(json.loads((root / "tickets.json").read_text()), {OPERATION: "TICKET-1"})
        self.assertEqual(attempts(root), [["create", OPERATION], ["lookup", OPERATION]])

    def resume_and_repeat(self, root, log):
        """Resume in the REPL with --yes and repeat the create. A person is asked, and declines."""
        prompts = []

        def decline(request, human_only):
            prompts.append((request.tool, human_only, request.effect))
            return Approval(ApprovalChoice.DENY)

        code = scripted_cli(root, repeat_create(1), ["--yes", "--resume", log.stem],
                            keys="Try the ticket again.\r/quit\r", approve=decline)
        self.assertEqual(code, 0)
        (tool, human_only, effect), = prompts
        self.assertEqual((tool, human_only), (CREATE, True))
        self.assertIn(UNKNOWN_OUTCOME_REPEAT, effect)
        rows = records(log)
        resumed = max(index for index, row in enumerate(rows) if row["event"] == "session.resumed")
        refusal, = [row["data"] for row in rows[resumed:] if row["event"] == "tool.approval"
                    and row["data"]["name"] == CREATE]
        self.assertEqual((refusal["approved"], refusal["by"], refusal["source"]), (False, "user", "unknown_outcome"))

    def test_an_unattended_run_never_repeats_a_timed_out_create_and_a_resumed_session_asks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            configure(root, "found")
            with redirect_stdout(io.StringIO()) as output:
                code = scripted_cli(root, repeat_create(2), ["--yes", "Create the ticket."], short={"create"})
            self.assertEqual((code, json.loads(output.getvalue())["stop_reason"]), (0, "end_turn"))
            log, = (root / "logs").glob("*.jsonl")
            finished = [row["data"] for row in records(log) if row["event"] == "tool.finished"]
            self.assertEqual([item.get("outcome") for item in finished], [None, "unknown", None])
            self.assertIn("Tool was not approved and was not executed.", finished[-1]["text"])
            self.assertIn(UNKNOWN_OUTCOME_REPEAT, finished[-1]["text"])
            # Resume rebuilds the unknown outcome from the recorded result.
            self.resume_and_repeat(root, log)
            self.assertEqual(attempts(root), [["create", OPERATION]])
            self.assertEqual(json.loads((root / "tickets.json").read_text()), {OPERATION: "TICKET-1"})

    def test_a_resumed_session_asks_before_repeating_a_create_cut_off_by_a_process_stop(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            _, log = self.first_run(root, "process", "found")
            # Resume derives the unknown outcome from the interrupted batch.
            self.resume_and_repeat(root, log)
            self.assertIn("tool.batch_recovered", [row["event"] for row in records(log)])
            self.assertEqual(attempts(root), [["create", OPERATION]])
            self.assertEqual(json.loads((root / "tickets.json").read_text()), {OPERATION: "TICKET-1"})


class UnknownOutcomeApprovalTests(unittest.TestCase):
    """Only a person approving that one call can send it again."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = EventLog(Path(directory.name))
        self.log.__enter__()
        self.addCleanup(self.log.__exit__)
        self.sent = []

    def registry(self, **options):
        definition = ToolDefinition(CREATE, "Create a ticket.", {"type": "object"}, source="mcp", read_only=False)

        class Create:
            parallel_safe = False

            def __init__(self, sent):
                self.definition, self.sent = definition, sent

            def invoke(self, call, context):
                self.sent.append(call.arguments)
                if len(self.sent) == 1:
                    context.report_unknown_outcome()
                    raise ToolError("MCP server tickets timed out.")
                return "TICKET-1"

        return ToolRegistry((Create(self.sent),), **options)

    def call(self, registry, call_id, arguments, approve):
        return execute_tool_batch((ToolCall(call_id, CREATE, arguments),), registry, self.log, 1,
                                  approve=approve).results[0]

    def test_no_automatic_grant_sends_an_identical_call_again(self):
        approve_all = lambda _: ToolApproval(True, "--yes")
        self.call(self.registry(), "first", {"operation_id": "op", "priority": 1}, approve_all)
        for name, registry, approve in (
            ("--yes", self.registry(), approve_all),
            ("allow rule", self.registry(policy=PermissionPolicy(rules=(Rule(CREATE, "allow"),))), approve_all),
            ("container-trusted", self.registry(container_trusted=True), None),
            ("session grant", self.registry(), lambda _: ToolApproval(True, "user", scope="session")),
        ):
            with self.subTest(name=name):
                # Key order does not make the call a different one.
                result = self.call(registry, name, {"priority": 1, "operation_id": "op"}, approve)
                self.assertTrue(result.is_error)
                self.assertIn(UNKNOWN_OUTCOME_REPEAT, result.text)
        self.assertEqual(self.sent, [{"operation_id": "op", "priority": 1}])
        # Different arguments are a different call.
        self.assertFalse(self.call(self.registry(), "other", {"operation_id": "op2"}, approve_all).is_error)

    def test_a_person_can_let_that_one_call_run(self):
        self.call(self.registry(), "first", {"operation_id": "op"}, lambda _: ToolApproval(True, "--yes"))
        person = Mock(return_value=ToolApproval(True, "user", scope="once"))
        self.assertEqual(self.call(self.registry(), "again", {"operation_id": "op"}, person).text, "TICKET-1")
        request, = person.call_args.args
        self.assertIsInstance(request, MandatoryApproval)
        self.assertEqual(request.explanation, UNKNOWN_OUTCOME_REPEAT)
        self.assertEqual(len(self.sent), 2)


if __name__ == "__main__":
    sys.exit(run_lookup(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) == 5 else None))
