import io
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import monotonic
from unittest.mock import patch

import httpx2
from openai import OpenAI

import test_chat_completions as chat_fixtures

from catalog_fixture import cli_main
from wippen import cli
from wippen.core.context import ContextLimits, InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.memory_items import MemoryStore, project_key
from wippen.providers.deadline import child_deadline, child_request_scope
from wippen.providers.pricing import price_call
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, ToolCall
from wippen.tools.subagents import SubagentTool
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import Tool, ToolContext, ToolDefinition, ToolRegistry
from wippen.tools.file_tools import read_file_tool


def reply(text="", calls=(), tokens=10, usage=None):
    stop = "tool_use" if calls else "end_turn"
    return ModelReply(AssistantMessage(text, calls), stop, stop, usage or {"total_tokens": tokens}, tokens)


class Session(ModelSession):
    tools = ()

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.conversations = []

    def prepare(self, conversation, *, allow_tools):
        self.conversations.append(conversation)
        step = next(self.steps)
        return PreparedTurn(10, lambda: InputCount(5), step if callable(step) else lambda *_: step)


def make_tool(root, child_factory, *, model="mock-model", provider="openai", **options):
    def read_tools():
        return (
            read_file_tool(root),
            Tool(ToolDefinition("search_files", "Search fixture", {"type": "object"}), lambda _: "scores.csv"),
            Tool(ToolDefinition("write_file", "Write fixture", {"type": "object"}, read_only=False), lambda _: "unexpected"),
            Tool(ToolDefinition("mcp_search", "MCP fixture", {"type": "object"}, source="mcp"), lambda _: "unexpected"),
        )

    return SubagentTool(
        child_factory, read_tools, workdir=root, log_dir=root / "logs",
        model=model, provider=provider, system="Read-only fixture",
        context_limits=ContextLimits(100), price=price_call, **options,
    )


def entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class SubagentTests(unittest.TestCase):
    def test_declaration_tracks_deadline_and_write_grant_without_mutating_other_sessions(self):
        with TemporaryDirectory() as tmp:
            def declaration(timeout, write=False):
                tool = make_tool(Path(tmp), None, select_access=True, timeout=timeout,
                                 write_tools=(lambda: ToolRegistry(())) if write else None)
                return ToolRegistry((tool,)).definitions[0].parameters["properties"]

            for timeout in (None, 0, float("inf")):
                props = declaration(timeout)
                self.assertNotIn("background", props)
                self.assertEqual(props["access"]["enum"], ["read"])
            writable = declaration(30, True)
            self.assertIn("background", writable)
            self.assertEqual(writable["access"]["enum"], ["read", "write"])
            self.assertNotIn("background", declaration(None, True))
            self.assertIn("background", declaration(30))

    def test_truncated_child_preserves_usage_and_link_without_returning_partial_output(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                yield Session(ModelReply(AssistantMessage("incomplete" * 2000), "max_tokens", "length",
                                         {"total_tokens": 55}, 55))

            tool = make_tool(root, factory, select_access=True)
            reports = []
            result = ToolRegistry((tool,)).execute(
                ToolCall("x", "run_subagent", {"task": "Inspect.", "access": "read"}),
                context=ToolContext("parent", 1, lambda: False, lambda *data: reports.append(data) or True),
            )
            self.assertTrue(result.is_error)
            child_id = reports[0][0]
            self.assertEqual(reports, [(child_id, None), (child_id, 55)])
            self.assertIn(child_id, result.text)
            self.assertIn("smaller step", result.text)
            self.assertNotIn("incomplete", result.text)
            log = entries(root / "logs" / f"{child_id}.jsonl")
            self.assertEqual(log[-1]["data"]["stop_reason"], "max_tokens")
            self.assertEqual(sum(e["event"] == "model.finished" for e in log), 1)

    def test_child_without_explicit_limits_passes_old_turn_and_token_ceiling(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = Session(
                *(reply(calls=(ToolCall(str(n), "search_files", {}),), tokens=3000) for n in range(5)),
                reply("All checks complete.", tokens=3000),
            )

            @contextmanager
            def factory(_):
                yield child

            tool = make_tool(root, factory)
            reports = []
            result = ToolRegistry((tool,)).execute(
                ToolCall("x", tool.definition.name, {"task": "Inspect all six steps."}),
                context=ToolContext("parent", 1, lambda: False, lambda *data: reports.append(data) or True),
            )
            self.assertEqual((result.text.splitlines()[0], result.is_error), ("All checks complete.", False))
            child_id, tokens = reports[-1]
            self.assertEqual(tokens, 18_000)
            data = entries(root / "logs" / f"{child_id}.jsonl")[0]["data"]
            self.assertEqual(tuple(data[key] for key in ("max_turns", "token_budget", "session_timeout_seconds")),
                             (None, None, None))

    def test_parallel_long_child_answers_are_archived_and_recalled(self):
        from wippen.core.saved_outputs import redact_text
        from wippen.tools.recall import Recall
        from wippen.tools.saved_output import ReadSavedOutput

        class MarkingRead:
            parallel_safe = True
            definition = ToolDefinition("read_file", "Read the fixture.", {"type": "object"})

            def invoke(self, call, context):
                context.report_untrusted("mcp")
                return "Fixture with a recorded provenance marker."

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shared_prefix = "x" * 10_002
            secret = "fixture-do-not-archive"
            answer = shared_prefix + f" Final diagnostic CHILD_ARCHIVE_279. {secret}"

            @contextmanager
            def factory(_):
                yield Session(reply(calls=(ToolCall("read", "read_file", {}),)), reply(answer))

            tool = SubagentTool(
                factory, lambda: (MarkingRead(),), workdir=root, log_dir=root / "logs",
                provider="openai", model="fixture", system="Fixture", context_limits=ContextLimits(8_192),
                answer_redactor=lambda text: redact_text(text, (secret,), "[API credential]"),
            )
            registry = ToolRegistry((tool, Recall(), ReadSavedOutput()), output_directory_allowed=lambda _: True)

            def calls(log, *requested):
                return execute_tool_batch(requested, registry, log, 1, available_tokens=None).results

            with EventLog(root / "logs") as log:
                log.append("session.started", task="Inspect the archive.")
                children = calls(log, *(ToolCall(f"child-{n}", tool.definition.name, {"task": "Inspect."}) for n in range(2)))
                self.assertTrue(log.untrusted)
                self.assertEqual(len({item.saved_output.id for item in children}), 2)
                for item in children:
                    self.assertFalse(item.is_error, item.text)
                    self.assertNotIn("CHILD_ARCHIVE_279", item.text)
                    identifier = item.saved_output.id
                    self.assertIn(identifier, item.text)
                    saved, = calls(log, ToolCall("read-result", "read_saved_output", {"id": identifier, "offset": 10_000}))
                    self.assertIn("CHILD_ARCHIVE_279. [API credential]", saved.text)
                    self.assertNotIn(secret, saved.text)
                recalled, = calls(log, ToolCall("recall", "recall", {"query": "CHILD_ARCHIVE_279"}))
                self.assertFalse(recalled.is_error, recalled.text)
                self.assertTrue(all(item.saved_output.id in recalled.text for item in children))

            with patch("wippen.core.saved_outputs.SESSION_LIMIT", 15_000), EventLog(root / "logs") as log:
                log.append("session.started", task="Check the shared quota.")
                results = calls(log, *(ToolCall(f"child-{n}", tool.definition.name, {"task": "Inspect."}) for n in range(2)))
                outputs = [item.saved_output for item in results if item.saved_output is not None]
                self.assertEqual(sum(output.size_bytes for output in outputs), 15_000)
                self.assertEqual(sum(output.capped for output in outputs), 1)

    def test_noninteractive_cli_routes_children_through_fresh_clients(self):
        usage = chat_fixtures.USAGE
        call = {
            "index": 0, "id": "delegate", "type": "function",
            "function": {"name": "run_subagent", "arguments": '{"task":"Inspect the fixture.","access":"read"}'},
        }
        step = chat_fixtures.chunk
        response = chat_fixtures.stream
        responses = iter((
            response(step({"tool_calls": [call]}), step(finish="tool_calls"), step(usage=usage)),
            response(step({"content": "Child result"}), step(finish="stop"), step(usage=usage)),
            None,  # The continuation call uses the child ID from the tool result.
            response(step({"content": "Child continued"}), step(finish="stop"), step(usage=usage)),
            response(step({"content": "Parent result"}), step(finish="stop"), step(usage=usage)),
        ))
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            prepared = next(responses)
            if prepared is not None:
                return prepared
            identifier = requests[-1]["messages"][-1]["content"].rsplit("Child session ID: ", 1)[-1].strip()
            memory.change("edit", item.id, "Updated for future chats.")
            follow = {**call, "id": "follow", "function": {"name": "run_subagent", "arguments": json.dumps({
                "task": "Continue the fixture.", "access": "read", "session_id": identifier,
            })}}
            return response(step({"tool_calls": [follow]}), step(finish="tool_calls"), step(usage=usage))

        def client(**options):
            return OpenAI(**options, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = root / "config" / "wippen"
            settings.mkdir(parents=True)
            (settings / "config.json").write_text(json.dumps({
                "child_max_turns": 2, "child_token_budget": 400, "child_timeout": 30,
            }))
            (settings / "rules.json").write_text(json.dumps({"items": [{
                "id": "fixture-rule", "kind": "instruction", "text": "Keep the child answer brief.",
                "added_at": "2026-12-07T00:00:00Z",
            }]}))
            memory = MemoryStore(settings)
            item = memory.propose("Use the blue report template.", "all", project_key(str(root)),
                                  "fixture-memory-source", sequence=1)
            memory.change("approve", item.id)
            stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"WIPPEN_CHAT_API_KEY": "fixture-key", "XDG_CONFIG_HOME": str(settings.parent)}, clear=True),
                patch.object(cli, "load_dotenv"), patch("openai.OpenAI", side_effect=client) as constructor,
                redirect_stdout(stdout), redirect_stderr(io.StringIO()),
            ):
                code = cli_main([
                    "--provider", "chat-completions", "--base-url", "http://test.invalid/v1",
                    "--model", "fixture-model", "--context-window", "16000", "--max-turns", "3",
                    "--workdir", tmp, "--log-dir", str(root / "logs"), "--child-max-turns", "1", "Parent task.",
                ])
            output = json.loads(stdout.getvalue())
            self.assertEqual((code, output["answer"], output["tokens"]), (0, "Parent result", 225))
            self.assertEqual(output["cost"]["unpriced_calls"], 5)
            self.assertEqual(constructor.call_count, 3)
            exposed = {item["function"]["name"] for item in requests[0]["tools"]}
            self.assertIn("run_subagent", exposed)
            self.assertNotIn("run_readonly_subagent", exposed)
            child_request = requests[1]
            self.assertIn("requested outcomes", requests[0]["messages"][0]["content"])
            self.assertIn("compare the measured value with the threshold", requests[0]["messages"][0]["content"])
            delegate = next(t["function"] for t in requests[0]["tools"] if t["function"]["name"] == "run_subagent")
            self.assertIn("background", delegate["parameters"]["properties"])
            self.assertIn("known paths", delegate["description"])
            self.assertIn("review", delegate["parameters"]["properties"])
            self.assertIn(json.dumps({"path": str(root.resolve()), "read_only": True}), child_request["messages"][0]["content"])
            self.assertEqual(child_request["model"], requests[0]["model"])
            self.assertIn("Keep the child answer brief.", child_request["messages"][0]["content"])
            self.assertIn(item.text, child_request["messages"][0]["content"])
            self.assertEqual(requests[3]["messages"][0], child_request["messages"][0])
            self.assertEqual(child_request["messages"][-2]["content"], "Inspect the fixture.")
            self.assertEqual([item["function"]["name"] for item in child_request["tools"]],
                             ["read_file", "search_files", "send_message"])
            self.assertIn("Parent session ID for send_message: " + output["session_id"], child_request["messages"][0]["content"])
            self.assertEqual(requests[-1]["messages"][-2]["content"].splitlines()[0], "Child continued")
            self.assertEqual(child_request["tool_choice"], "none")
            child_started, = [
                rows[0]["data"] for path in (root / "logs").glob("*.jsonl")
                if "parent_session_id" in (rows := entries(path))[0]["data"]
            ]
            self.assertEqual(tuple(child_started[key] for key in ("max_turns", "token_budget", "session_timeout_seconds")),
                             (1, 400, 30))
            self.assertEqual(child_started["memory_loaded"], [item.id])
            self.assertIn(item.text, child_started["memory_context"])

    def test_parallel_children_inherit_the_outer_session_deadline(self):
        outer_deadline = monotonic() + 30
        seen = []

        @contextmanager
        def factory(_definitions):
            seen.append(child_deadline.get())
            yield Session(reply("Done."))

        with TemporaryDirectory() as directory:
            root = Path(directory)
            tool = make_tool(root, factory, timeout=60, request_scope=child_request_scope)
            calls = tuple(ToolCall(key, tool.definition.name, {"task": key}) for key in ("first", "second"))
            with EventLog(root / "logs") as log, child_request_scope(outer_deadline):
                batch = execute_tool_batch(calls, ToolRegistry((tool,)), log, 1)

        self.assertEqual(seen, [outer_deadline, outer_deadline])
        self.assertEqual(len(batch.results), 2)
        self.assertFalse(any(result.is_error for result in batch.results))
        self.assertIsNone(child_deadline.get())

    def test_cli_child_deadline_interrupts_delayed_headers_and_a_slow_stream(self):
        step, response = chat_fixtures.chunk, chat_fixtures.stream
        usage = step(usage=chat_fixtures.USAGE)
        call = {"index": 0, "id": "delegate", "type": "function", "function": {
            "name": "run_subagent", "arguments": '{"task":"Slow child request.","access":"read"}',
        }}
        delegate = response(step({"tool_calls": [call]}), step(finish="tool_calls"), usage).content
        answer = response(step({"content": "Parent continued"}), step(finish="stop"), usage).content
        for stream_started in (False, True):
            with self.subTest(stream_started=stream_started), TemporaryDirectory() as tmp:
                release = Event()
                child_reached = Event()
                child_expired_fixture = Event()
                continuations = []

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *_args):
                        pass

                    def do_POST(self):
                        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
                        if any(message["content"] == "Slow child request." for message in messages):
                            child_reached.set()
                            try:
                                if stream_started:
                                    self.send_response(200)
                                    self.send_header("Content-Type", "text/event-stream")
                                    self.end_headers()
                                    for _ in range(40):
                                        if release.wait(0.1):
                                            return
                                        self.wfile.write(b": ping\n\n")
                                        self.wfile.flush()
                                elif release.wait(4):
                                    return
                            except (BrokenPipeError, ConnectionResetError):
                                return
                            child_expired_fixture.set()
                            return
                        tool_results = [message["content"] for message in messages if message["role"] == "tool"]
                        if tool_results:
                            continuations.extend(tool_results)
                        body = answer if tool_results else delegate
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                root = Path(tmp)
                output = io.StringIO()
                with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                    worker = Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    try:
                        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
                        env = {"WIPPEN_CHAT_API_KEY": "fixture-key", "XDG_CONFIG_HOME": str(root / "config")}
                        with patch.dict(os.environ, env, clear=True), patch.object(cli, "load_dotenv"), \
                             redirect_stdout(output), redirect_stderr(io.StringIO()):
                            code = cli_main([
                                "--provider", "chat-completions", "--base-url", endpoint, "--model", "fixture-model",
                                "--context-window", "16000", "--max-turns", "3", "--child-timeout", "1",
                                "--workdir", tmp, "--log-dir", str(root / "logs"), "Parent task.",
                            ])
                    finally:
                        release.set()
                        server.shutdown()
                        worker.join()
                self.assertEqual((code, json.loads(output.getvalue())["answer"]), (0, "Parent continued"))
                self.assertTrue(child_reached.is_set())
                self.assertFalse(child_expired_fixture.is_set())
                continued, = continuations
                self.assertIn("Child session timed out.", continued)
                self.assertIn("Child session ID:", continued)
                logs = [[json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                        for path in (root / "logs").glob("*.jsonl")]
                child, = [rows for rows in logs if "parent_session_id" in rows[0]["data"]]
                # The timed-out request is recorded and the child stops. No retry is sent.
                names = [row["event"] for row in child]
                self.assertEqual(names.count("model.started"), 1)
                self.assertNotIn("model.retry", names)
                self.assertEqual(child[-1]["data"]["stop_reason"], "cancelled")

    def test_a_deadline_bounded_timeout_ends_at_the_deadline(self):
        import httpcore2
        from wippen.providers.deadline import _DeadlineStream

        class EarlyTimeout:
            def __init__(self):
                self.limits = []

            def read(self, _max_bytes, timeout=None):
                self.limits.append(timeout)
                raise httpcore2.ReadTimeout("A coarse clock ended the wait early.")

        inner = EarlyTimeout()
        deadline = monotonic() + 0.2
        with self.assertRaises(httpcore2.ReadTimeout):
            _DeadlineStream(inner, deadline).read(1, timeout=60)
        # The session's deadline check, run right after the timeout, agrees.
        self.assertGreaterEqual(monotonic(), deadline)
        self.assertLessEqual(inner.limits[0], 0.2)
        # The operation's own, shorter timeout is reported at once.
        started = monotonic()
        with self.assertRaises(httpcore2.ReadTimeout):
            _DeadlineStream(inner, monotonic() + 30).read(1, timeout=0.01)
        self.assertEqual(inner.limits[1], 0.01)
        self.assertLess(monotonic() - started, 5)

    def test_cancellation_during_a_retryable_failure_records_no_retry(self):
        from wippen.core.messages import RetryableModelError

        expired = Event()

        def timed_out(_on_output, _on_text):
            expired.set()  # The deadline passes while the request waits.
            raise RetryableModelError("timeout", "The request timed out.")

        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            result = run(Session(timed_out), log, Path(tmp), conversation=Conversation.start("Task."),
                         context_limits=ContextLimits(100_000), max_turns=2, token_budget=None,
                         on_text=lambda _: None, registry=ToolRegistry(()), should_cancel=expired.is_set)
            rows = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        names = [row["event"] for row in rows]
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertEqual(names.count("model.started"), 1)
        self.assertNotIn("model.retry", names)
        failed, = [row["data"] for row in rows if row["event"] == "model.finished"]
        self.assertEqual((failed["normalized_stop_reason"], failed["error"]), ("error", "The request timed out."))

    def test_cli_offers_confined_child_shell_only_when_the_backend_is_available(self):
        step, response = chat_fixtures.chunk, chat_fixtures.stream
        child_call = {
            "index": 0, "id": "delegate", "type": "function",
            "function": {"name": "run_subagent", "arguments": '{"task":"Inspect the fixture.","access":"write"}'},
        }

        problems = ("Fixture sandbox unavailable",) if os.name == "nt" else ("Fixture sandbox unavailable", None)
        for problem in problems:
            with self.subTest(problem=problem), TemporaryDirectory() as tmp:
                root = Path(tmp)
                settings = root / "config" / "wippen"
                settings.mkdir(parents=True)
                (settings / "config.json").write_text('{"shell_sandbox": false}')
                usage = step(usage=chat_fixtures.USAGE)
                replies = iter((
                    response(step({"tool_calls": [child_call]}), step(finish="tool_calls"), usage),
                    response(step({"content": "Child result"}), step(finish="stop"), usage),
                    response(step({"content": "Parent result"}), step(finish="stop"), usage),
                ))
                requests = []

                def handler(request):
                    requests.append(json.loads(request.content))
                    return next(replies)

                def client(**options):
                    return OpenAI(**options, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))

                stderr = io.StringIO()
                environment = {"WIPPEN_CHAT_API_KEY": "fixture", "XDG_CONFIG_HOME": str(settings.parent)}
                with (
                    patch.dict(os.environ, environment, clear=True), patch.object(cli, "load_dotenv"),
                    patch("openai.OpenAI", side_effect=client),
                    patch("wippen.safety.offline_shell.sandbox_problem", return_value=problem) as probe,
                    redirect_stdout(io.StringIO()), redirect_stderr(stderr),
                ):
                    self.assertEqual(cli_main([
                        "--provider", "chat-completions", "--base-url", "http://test.invalid/v1",
                        "--model", "fixture", "--context-window", "16000", "--workdir", tmp,
                        "--log-dir", str(root / "logs"), "--child-depth", "1", "Parent task.",
                    ]), 0, stderr.getvalue())

                parent, child, _ = requests
                definitions = {item["function"]["name"]: item["function"] for item in child["tools"]}
                self.assertIn("run_command", {item["function"]["name"] for item in parent["tools"]})
                self.assertIn("write_file", definitions)
                if problem is None:
                    self.assertIn("confined and offline", definitions["run_command"]["description"])
                    self.assertNotIn("Child agents have no shell tool", stderr.getvalue())
                else:
                    self.assertNotIn("run_command", definitions)
                    if os.name != "nt":
                        self.assertEqual(stderr.getvalue().count("Child agents have no shell tool"), 1)
                probe.assert_called_once_with()

    @patch("wippen.core.events.datetime")
    def test_child_has_isolated_history_allowlisted_tools_links_and_parent_usage(self, clock):
        clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("scores.csv").write_text("78.75")
            usage = {"input_tokens": 8, "output_tokens": 2}
            child = Session(reply(calls=(
                ToolCall("read", "read_file", {"path": "scores.csv"}),
                ToolCall("search", "search_files", {}),
                ToolCall("write", "write_file", {}),
                ToolCall("recurse", "run_readonly_subagent", {"task": "try again"}),
            ), usage=usage), reply("Matches: 78.75", usage=usage))

            @contextmanager
            def factory(definitions):
                self.assertEqual([item.name for item in definitions], ["read_file", "search_files"])
                yield child

            tool = make_tool(root, factory, provider="anthropic", model="claude-haiku-5-5",
                             log_configuration={"configuration": {"endpoint_origin": "https://api.anthropic.com"}})
            call = ToolCall("delegate", tool.definition.name, {"task": "Inspect the score."})
            parent = Session(reply(calls=(call,), tokens=5), reply("Parent answer.", tokens=5))
            with EventLog(root / "logs") as parent_log:
                result = run(
                    parent, parent_log, root, conversation=Conversation.start("Parent task."), first_turn=1,
                    max_turns=3, token_budget=100, context_limits=ContextLimits(100), on_text=lambda _: None,
                    registry=ToolRegistry((tool,)),
                )
            parent_events = entries(parent_log.path)
            link = next(row["data"] for row in parent_events if row["event"] == "subagent.linked")
            child_events = entries(root / "logs" / f"{link['child_session_id']}.jsonl")

        self.assertEqual(result.tokens, 30)
        self.assertEqual(link["tokens"], 20)
        self.assertEqual((link["cost"]["priced_calls"], link["cost"]["unpriced_calls"]), (2, 0))
        self.assertGreater(Decimal(link["cost"]["known_usd"]), 0)
        self.assertEqual(link["cost"], child_events[-1]["data"]["cost"])
        self.assertEqual((link["call_id"], link["turn"]), ("delegate", 1))
        self.assertEqual(child_events[0]["data"]["parent_session_id"], parent_log.session_id)
        self.assertEqual(child_events[0]["data"]["parent_call_id"], "delegate")
        self.assertEqual([event["event"] for event in child_events].count("session.finished"), 1)
        self.assertEqual(child_events[-1]["event"], "session.finished")
        self.assertEqual(child.conversations[0].messages[0].text, "Inspect the score.")
        child_results = child.conversations[1].messages[-1].results
        self.assertEqual([item.is_error for item in child_results], [False, False, True, True])
        self.assertEqual(parent.conversations[1].messages[-1].results[0].text.splitlines()[0], "Matches: 78.75")

    def test_timeout_is_a_paired_error_and_links_the_child(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                yield Session()

            tool = make_tool(root, factory, timeout=0)
            reports = []
            result = ToolRegistry((tool,)).execute(
                ToolCall("x", tool.definition.name, {"task": "Look it up."}),
                context=ToolContext("parent", 1, lambda: False, lambda *data: reports.append(data) or True),
            )
            self.assertIn("timed out", result.text)
            self.assertTrue(result.is_error)
            child_id, tokens = reports[0]
            self.assertIsNone(tokens)
            self.assertEqual(entries(root / "logs" / f"{child_id}.jsonl")[-1]["data"]["stop_reason"], "cancelled")

    def test_serial_child_interrupt_stops_parent_and_retains_linkage(self):
        def interrupt(*_):
            raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                yield Session(interrupt)

            tool = make_tool(root, factory)
            # Children may run in parallel; this test is about the serial path.
            tool.parallel_safe = False
            call = ToolCall("delegate", tool.definition.name, {"task": "Inspect this."})
            second = ToolCall("skipped", tool.definition.name, {"task": "Never started."})
            with EventLog(root / "logs") as log:
                result = run(
                    Session(reply(calls=(call, second))), log, root,
                    conversation=Conversation.start("Parent task."), first_turn=1,
                    max_turns=3, token_budget=100, context_limits=ContextLimits(100), on_text=lambda _: None,
                    registry=ToolRegistry((tool,)),
                )
            log_entries = entries(log.path)
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertTrue(any(row["event"] == "subagent.linked" for row in log_entries))
        finished = [row["data"] for row in log_entries if row["event"] == "tool.finished"]
        self.assertEqual([row["status"] for row in finished], ["interrupted", "skipped"])
        self.assertEqual([(item.call_id, item.is_error) for item in result.conversation.messages[-1].results], [
            ("delegate", True), ("skipped", True),
        ])

    def test_child_concurrency_limit_does_not_start_an_extra_session(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            occupied = Barrier(3)
            release = Event()

            def block(*_):
                occupied.wait(timeout=5)
                release.wait(timeout=5)
                return reply("child answer")

            @contextmanager
            def factory(_):
                yield Session(block)

            tool = make_tool(root, factory, max_concurrent=2)
            registry = ToolRegistry((tool,))

            def invoke(index):
                return registry.execute(
                    ToolCall(str(index), tool.definition.name, {"task": "Read."}),
                    context=ToolContext("parent", 1, lambda: False, lambda *_: True),
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                active = (pool.submit(invoke, 1), pool.submit(invoke, 2))
                try:
                    occupied.wait(timeout=5)
                    refused = invoke(3)
                    self.assertTrue(refused.is_error)
                    self.assertIn("limit", refused.text)
                finally:
                    release.set()
                self.assertFalse(any(future.result().is_error for future in active))

    def run_budgeted_children(self, root, *, parallel):
        starts = []

        @contextmanager
        def factory(_):
            starts.append(1)
            yield Session(reply("child", tokens=10))

        tool = make_tool(root, factory)
        tool.parallel_safe = parallel
        calls = tuple(ToolCall(str(i), tool.definition.name, {"task": "Read."}) for i in range(4))
        with EventLog(root / "logs") as log:
            result = run(
                Session(reply(calls=calls, tokens=9)), log, root,
                conversation=Conversation.start("Parent task."), first_turn=1,
                max_turns=3, token_budget=10, context_limits=ContextLimits(100), on_text=lambda _: None,
                registry=ToolRegistry((tool,)),
            )
        return starts, result, entries(log.path)

    def test_parallel_children_cannot_spend_more_than_the_parent_budget(self):
        with TemporaryDirectory() as tmp:
            starts, result, parent = self.run_budgeted_children(Path(tmp), parallel=True)
        self.assertEqual(len(starts), 1)
        self.assertEqual((result.stop_reason, result.tokens), ("token_budget", 19))
        finished = [row["data"] for row in parent if row["event"] == "tool.finished"]
        self.assertEqual(sorted(row["is_error"] for row in finished), [False, True, True, True])
        for row in finished:
            if row["is_error"]:
                self.assertRegex(row["text"], "budget|limit")

    def test_two_unlimited_children_share_a_bounded_parent_budget(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            starts = []

            @contextmanager
            def factory(_):
                starts.append(1)
                yield Session(reply("child", tokens=10))

            tool = make_tool(root, factory)
            tool.parallel_safe = True
            calls = tuple(ToolCall(str(i), tool.definition.name, {"task": "Read."}) for i in range(2))
            with EventLog(root / "logs") as log:
                run(
                    Session(reply(calls=calls, tokens=9), reply("done", tokens=1)), log, root,
                    conversation=Conversation.start("Parent task."), first_turn=1,
                    max_turns=2, token_budget=100, context_limits=ContextLimits(100), on_text=lambda _: None,
                    registry=ToolRegistry((tool,)),
                )
            parent = entries(log.path)
        self.assertEqual(len(starts), 2)
        finished = [row["data"] for row in parent if row["event"] == "tool.finished"]
        self.assertEqual([row["is_error"] for row in finished], [False, False])

    def test_parent_budget_stops_sibling_calls_after_a_child_uses_the_allowance(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            starts = []

            @contextmanager
            def factory(_):
                starts.append(1)
                yield Session(reply("child", tokens=10))

            tool = make_tool(root, factory)
            # Run the siblings one at a time, so the spent budget stops the rest before they start.
            tool.parallel_safe = False
            calls = tuple(ToolCall(str(i), tool.definition.name, {"task": "Read."}) for i in range(4))
            with EventLog(root / "logs") as log:
                result = run(
                    Session(reply(calls=calls, tokens=9)), log, root,
                    conversation=Conversation.start("Parent task."), first_turn=1,
                    max_turns=3, token_budget=10, context_limits=ContextLimits(100), on_text=lambda _: None,
                    registry=ToolRegistry((tool,)),
                )
            parent = entries(log.path)
            link = next(row["data"] for row in parent if row["event"] == "subagent.linked")
            child = entries(root / "logs" / f"{link['child_session_id']}.jsonl")
        self.assertEqual(len(starts), 1)
        self.assertEqual((result.stop_reason, result.tokens), ("token_budget", 19))
        self.assertEqual(child[0]["data"]["token_budget"], 1)
        finished = [row["data"]["status"] for row in parent if row["event"] == "tool.finished"]
        self.assertEqual(finished, ["completed", "skipped", "skipped", "skipped"])

    @patch("wippen.core.events.datetime")
    def test_parallel_cancellation_keeps_child_cost_up_to_the_unfinished_call(self, clock):
        clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
        sending, release, finished = Event(), Event(), Event()

        def second_request(*_):
            sending.set()
            self.assertTrue(release.wait(5))
            return reply("Late reply.")

        def interrupt(_):
            self.assertTrue(sending.wait(5))
            raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def factory(_):
                try:
                    yield Session(reply(calls=(ToolCall("r", "search_files", {}),),
                                        usage={"input_tokens": 8, "output_tokens": 2}), second_request)
                finally:
                    finished.set()

            child = make_tool(root, factory, provider="anthropic", model="claude-haiku-5-5",
                              log_configuration={"configuration": {"endpoint_origin": "https://api.anthropic.com"}})
            sibling = Tool(ToolDefinition("sibling", "Other read", {"type": "object"}), interrupt)
            calls = (ToolCall("c", child.definition.name, {"task": "Inspect."}), ToolCall("s", "sibling", {}))
            with EventLog(root / "logs") as log:
                try:
                    batch = execute_tool_batch(calls, ToolRegistry((child, sibling)), log, 1)
                    self.assertTrue(batch.cancelled)
                    link, = [r["data"] for r in entries(log.path) if r["event"] == "subagent.linked"]
                    self.assertEqual((link["cost"]["priced_calls"], link["cost"]["unpriced_calls"]), (1, 1))
                    self.assertGreater(Decimal(link["cost"]["known_usd"]), 0)
                    self.assertIn(f"Child session ID: {link['child_session_id']}", batch.results[0].text)
                finally:
                    release.set()
                    self.assertTrue(finished.wait(5))

    def test_cancelled_parallel_start_cannot_write_an_unlinked_child_log(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            occupied = Barrier(3)
            released = Event()
            closed = Barrier(3)

            @contextmanager
            def factory(_):
                occupied.wait(timeout=5)
                released.wait(timeout=5)
                try:
                    yield Session()
                finally:
                    closed.wait(timeout=5)

            def interrupt(_):
                occupied.wait(timeout=5)
                raise KeyboardInterrupt

            tool = make_tool(root, factory)
            calls = tuple(ToolCall(str(i), tool.definition.name, {"task": "Read."}) for i in range(2))
            with EventLog(root / "logs") as log:
                try:
                    with patch("wippen.core.tool_batches.as_completed", side_effect=interrupt):
                        batch = execute_tool_batch(
                            calls, ToolRegistry((tool,)), log, 1, planner=lambda *_: ((0, 1),),
                        )
                finally:
                    released.set()
                closed.wait(timeout=5)
            self.assertTrue(batch.cancelled)
            paths = list((root / "logs").glob("*.jsonl"))
            self.assertEqual(paths, [log.path])
