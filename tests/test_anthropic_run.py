import errno
import io
import json
import os
import socket
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest.mock import patch

import anthropic
import httpx2
from PIL import Image

from catalog_fixture import cli_main
from stream_fixture import cut
from wippen import cli
from wippen.core.attachments import ImageBlock, TextBlock
from wippen.core.tool_registry import ToolDefinition
from wippen.providers.anthropic_messages import CLEAR_BETA, COMPACTION_BETA, AnthropicSession
from wippen.core.messages import (
    AssistantMessage, Conversation, NativeContent, ToolCall, ToolMessage, ToolResult, text_projection,
)


def stream(block, stop_reason, *, finished=True, path="scores.csv", partial_json=None):
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_test", "type": "message", "role": "assistant", "model": cli.DEFAULT_MODEL,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 25, "output_tokens": 0, "cache_read_input_tokens": 4},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {
            "type": "content_block_delta", "index": 0,
            "delta": (
                {"type": "input_json_delta", "partial_json": (
                    json.dumps({"path": path}) if partial_json is None else partial_json
                )}
                if block["type"] == "tool_use" else {"type": "text_delta", "text": "78.75"}
            ),
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 6},
        },
    ]
    if finished:
        events.append({"type": "message_stop"})
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
    )


class AnthropicRunTests(unittest.TestCase):
    def test_one_shot_stops_after_three_identical_tool_failures(self):
        replies = [stream({"type": "tool_use", "id": f"read-{number}", "name": "read_file", "input": {}},
                          "tool_use", path="missing.txt") for number in range(1, 4)]
        code, output, requests, events, _ = self.run_cli(replies, max_turns=4)
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "repeated_tool_failure", 3))
        failures = [row["data"] for row in events if row["event"] == "tool.finished"]
        self.assertEqual([row["is_error"] for row in failures], [True] * 3)
        decision, = [row["data"] for row in events if row["event"] == "tool.repeat_failure"]
        self.assertEqual((decision["failures"], decision["decision"], decision["source"]), (3, "stop", "unattended"))
        self.assertGreater(output["tokens"], 0)

    def test_transient_errors_reuse_the_exact_request_and_record_each_retry(self):
        failures = [
            httpx2.Response(429, headers={"Retry-After": "3"}, json={"error": {"message": "Throttled"}}),
            httpx2.Response(503, json={"error": {"message": "Unavailable"}}),
        ]
        success = stream({"type": "text", "text": ""}, "end_turn")
        elapsed = 0.0

        def wait(seconds):
            nonlocal elapsed
            elapsed += seconds

        with (
            patch("wippen.core.retries.sleep", side_effect=wait) as sleep,
            patch("wippen.core.retries.monotonic", side_effect=lambda: elapsed),
            patch("wippen.core.retries.uniform", side_effect=Random(275).uniform),
        ):
            code, output, requests, events, _ = self.run_cli([*failures, success])
        self.assertEqual((code, output["answer"]), (0, "78.75"))
        self.assertEqual(requests, [requests[0]] * 3)
        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertTrue(3.0 < waits[0] <= 3.75)
        self.assertTrue(2.0 < waits[1] <= 2.5)
        retries = [row["data"] for row in events if row["event"] == "model.retry"]
        self.assertEqual([(r["attempt"], r["error_class"]) for r in retries], [(2, "rate_limit"), (3, "server_error")])
        for retry, seconds in zip(retries, waits):
            self.assertAlmostEqual(retry["delay_seconds"], seconds)
        for name in ("model.started", "model.finished"):
            self.assertEqual([row["data"]["attempt"] for row in events if row["event"] == name], [1, 2, 3])

    def test_four_retries_is_the_limit_and_partial_output_is_never_retried(self):
        failures = [httpx2.Response(503, json={"error": {"message": "Unavailable"}}) for _ in range(5)]
        with patch("wippen.core.retries.sleep") as sleep:
            code, _, requests, _, _ = self.run_cli(failures)
        self.assertEqual((code, len(requests), sleep.call_count), (1, 5, 4))
        incomplete = stream({"type": "text", "text": ""}, "end_turn", finished=False)
        with patch("wippen.core.retries.sleep") as sleep:
            code, _, requests, _, _ = self.run_cli([incomplete])
        self.assertEqual((code, len(requests), sleep.call_count), (1, 1, 0))

    def test_interrupted_thinking_or_call_recovers_once_but_shown_text_does_not(self):
        call = stream({"type": "tool_use", "id": "read-1", "name": "read_file", "input": {}}, "tool_use", finished=False)
        text = stream({"type": "text", "text": ""}, "end_turn", finished=False)
        overloaded = 'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Busy"}}\n\n'

        def failed(response):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=response.text + overloaded)

        opened = stream({"type": "thinking", "thinking": "", "signature": ""}, "end_turn").text
        # The fixture's delta is text, so keep only the start of the block.
        thinking = httpx2.Response(200, text=opened.partition("event: content_block_delta")[0])
        for label, interrupted, budget, expected in (
            ("ended call", call, None, 2), ("dropped call", cut(call), None, 2), ("overloaded call", failed(call), None, 2),
            ("dropped thinking", cut(thinking), None, 2), ("dropped call, token limit", cut(call), 100_000, 1),
            ("dropped text", cut(text), None, 1), ("overloaded text", failed(text), None, 1),
        ):
            with self.subTest(label), patch("wippen.core.retries.sleep"):
                _, output, requests, events, _ = self.run_cli(
                    [interrupted, stream({"type": "text", "text": ""}, "end_turn")], token_budget=budget)
                self.assertEqual((output["stop_reason"], len(requests)), ("end_turn" if expected == 2 else "error", expected))
                self.assertEqual(requests, [requests[0]] * expected)
                self.assertFalse(any(row["event"] == "tool.started" for row in events))

    def test_transport_cause_distinguishes_refusal_dns_and_read_timeout_without_request_data(self):
        private = "https://fixture:private-password@example.test/ private-header private-body"
        refused = httpx2.ConnectError(private)
        refused.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, private)
        dns = httpx2.ConnectError(private)
        dns.__cause__ = socket.gaierror(socket.EAI_NONAME, private)
        timed_out = httpx2.ReadTimeout(private)
        success = stream({"type": "text", "text": ""}, "end_turn")

        with patch("wippen.core.retries.sleep"):
            code, output, requests, events, stderr = self.run_cli([refused, dns, timed_out, success])
        self.assertEqual((code, output["stop_reason"], len(requests)), (0, "end_turn", 4))
        expected = [
            {"exception": "ConnectError", "os_error": errno.errorcode[errno.ECONNREFUSED]},
            {"exception": "ConnectError", "os_error": "EAI_NONAME"},
            {"exception": "ReadTimeout"},
        ]
        attempts = [row["data"] for row in events if row["event"] == "model.finished"]
        retries = [row["data"] for row in events if row["event"] == "model.retry"]
        self.assertEqual([row.get("transport_cause") for row in attempts], expected + [None])
        self.assertEqual([row.get("transport_cause") for row in retries], expected)
        for secret in ("private-password", "example.test", "private-header", "private-body"):
            self.assertNotIn(secret, json.dumps(events) + stderr)

    def test_exhausted_transport_retries_keep_terminal_cause(self):
        failures = [httpx2.ReadTimeout("fixture request body")] * 5
        with patch("wippen.core.retries.sleep"):
            code, output, requests, events, stderr = self.run_cli(failures)
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "error", 5))
        attempts = [row["data"] for row in events if row["event"] == "model.finished"]
        self.assertEqual(attempts[-1].get("transport_cause"), {"exception": "ReadTimeout"})
        self.assertNotIn("fixture request body", json.dumps(events) + stderr)

    def test_connection_error_stderr_uses_one_final_period(self):
        failures = [httpx2.ReadTimeout("fixture")] * 5
        with patch("wippen.core.retries.sleep"):
            code, _, _, _, stderr = self.run_cli(failures)
        self.assertEqual(code, 1)
        self.assertIn("The provider connection timed out. See ", stderr)
        self.assertNotIn("timed out..", stderr)

    def test_long_retry_after_fails_immediately_and_http_rejection_costs_zero(self):
        rejection = httpx2.Response(429, headers={"Retry-After": "121"}, json={"error": {"message": "retry later"}})
        with patch("wippen.core.retries.sleep") as wait:
            code, output, requests, events, _ = self.run_cli([rejection])
        self.assertEqual((code, len(requests), output["cost"]["total_usd"]), (1, 1, "0"))
        wait.assert_not_called()
        failed, = [event["data"] for event in events if event["event"] == "model.finished"]
        self.assertEqual(failed["billing"], "http_rejected")

    def test_overloaded_stream_retries_before_output_with_unknown_charge(self):
        body = 'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"omitted"}}\n\n'
        failed = httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        success = stream({"type": "text", "text": "ok"}, "end_turn")
        with patch("wippen.core.retries.sleep") as wait:
            code, output, requests, events, _ = self.run_cli([failed, success])
        self.assertEqual((code, len(requests), output["answer"]), (0, 2, "ok78.75"))
        self.assertEqual(requests[0], requests[1])
        wait.assert_called_once()
        self.assertTrue(1.0 <= wait.call_args.args[0] <= 1.25)
        first = next(event["data"] for event in events if event["event"] == "model.finished")
        self.assertEqual(first["billing"], "unknown")

    def test_unknown_provider_stop_is_a_one_shot_error(self):
        code, output, _, events, stderr = self.run_cli([stream({"type": "text", "text": ""}, "future_stop")])
        self.assertEqual((code, output["stop_reason"]), (1, "error"))
        self.assertIn("future_stop", stderr)
        finished, = [row["data"] for row in events if row["event"] == "model.finished"]
        self.assertEqual((finished["stop_reason"], finished["normalized_stop_reason"]), ("future_stop", "error"))

    def test_context_overflow_is_distinct_from_a_generic_invalid_request(self):
        for detail, expected in (("prompt is too long: 1200 tokens", "context_limit"), ("invalid field", "error")):
            with self.subTest(detail=detail):
                failure = httpx2.Response(400, json={
                    "type": "error", "error": {"type": "invalid_request_error", "message": detail},
                })
                code, output, _, events, _ = self.run_cli([failure])
                self.assertEqual((code, output["stop_reason"]), (1, expected))
                error = next(row["data"]["error"] for row in events if row["event"] == "model.finished")
                self.assertIn("HTTP 400", error)
                self.assertNotIn(detail, error)

    def run_cli(
        self, responses, *, file_exists=True, max_turns=2, token_budget=100_000,
        context_window=1_000_000, counted_tokens=250, count_status=200, flags=(), task="Read the score.",
    ):
        requests = []
        counts = []
        queue = iter(responses)

        def reply(request):
            if request.url.path == "/v1/messages/count_tokens":
                counts.append(json.loads(request.content))
                if count_status != 200:
                    return httpx2.Response(count_status, json={"error": {"message": "Test count failure"}})
                return httpx2.Response(200, json={"input_tokens": counted_tokens})
            self.assertEqual(str(request.url), "http://tapedeck.test/v1/messages")
            requests.append(json.loads(request.content))
            response = next(queue)
            if isinstance(response, Exception):
                raise response
            return response

        with TemporaryDirectory() as directory:
            root = Path(directory)
            workdir = root / "workspace"
            workdir.mkdir()
            if file_exists:
                (workdir / "scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8")
            (workdir / "AGENTS.md").write_text("Focus on scores.csv.", encoding="utf-8")
            (workdir / ".env").write_text("PRIVATE=not-for-the-model", encoding="utf-8")
            (root / "outside.txt").write_text("outside-private", encoding="utf-8")
            (workdir / "outside-link").symlink_to(root / "outside.txt")
            client = anthropic.Anthropic(
                api_key="test-key", base_url="http://tapedeck.test", max_retries=0,
                http_client=httpx2.Client(transport=httpx2.MockTransport(reply)),
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch("anthropic.Anthropic", return_value=client) as constructor,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli_main([
                    "--provider", "anthropic", "--base-url", "http://tapedeck.test",
                    "--workdir", str(workdir), "--log-dir", str(root / "logs"),
                    "--max-turns", str(max_turns),
                    *(() if token_budget is None else ("--token-budget", str(token_budget))),
                    "--context-window", str(context_window), *flags, task,
                ])
            constructor.assert_called_once_with(
                base_url="http://tapedeck.test", max_retries=0, timeout=60,
            )
            output = json.loads(stdout.getvalue())
            self.assertEqual(len(stdout.getvalue().splitlines()), 1)
            log = Path(output["event_log"]).read_text(encoding="utf-8")
            self.assertNotIn("test-key", log)
            self.assertNotIn("not-for-the-model", log)
            self.assertNotIn("outside-private", log)
            events = [json.loads(line) for line in log.splitlines()]
            self.assertEqual([event["sequence"] for event in events], list(range(1, len(events) + 1)))
            for counted in counts:
                if requests:
                    self.assertTrue(any(counted == {key: sent[key] for key in counted} for sent in requests))
        return code, output, requests, events, stderr.getvalue()

    @staticmethod
    def tool_request(*, finished=True, path="scores.csv"):
        block = {"type": "tool_use", "id": "call_read", "name": "read_file", "input": {}}
        return stream(block, "tool_use", finished=finished, path=path)

    def test_one_read_and_final_turn_preserve_request_prefix(self):
        code, output, requests, events, stderr = self.run_cli([
            self.tool_request(), stream({"type": "text", "text": ""}, "end_turn"),
        ])
        self.assertEqual((code, output["answer"], output["stop_reason"], output["tokens"]), (0, "78.75", "max_turns", 70))
        self.assertTrue(stderr.endswith("78.75\n"), stderr)
        first, last = requests
        self.assertIn("Focus on scores.csv.", last["system"])
        self.assertEqual(first["system"], last["system"])
        self.assertEqual(first["tools"], last["tools"])
        self.assertEqual(first["messages"], last["messages"][:1])
        self.assertEqual(last["messages"][2]["content"][0]["tool_use_id"], "call_read")
        self.assertIn("a,78.75", last["messages"][2]["content"][0]["content"])
        self.assertEqual(last["messages"][3]["role"], "system")
        self.assertEqual(last["tool_choice"], {"type": "none"})
        model_calls = [event["data"] for event in events if event["event"] == "model.finished"]
        self.assertEqual([call["stop_reason"] for call in model_calls], ["tool_use", "end_turn"])
        self.assertEqual(model_calls[0]["usage"]["cache_read_input_tokens"], 4)
        for event in (event for event in events if event["event"] == "turn.finished"):
            timing = event["data"]
            self.assertEqual(timing["total_ns"], sum(
                timing[key] for key in ("model_ns", "tool_ns", "context_ns", "harness_ns")
            ))
            self.assertEqual(timing["context_ns"], timing["count_ns"])
            self.assertEqual(timing["count_ns"], 0)

    def test_missing_file_returns_paired_tool_error(self):
        result = self.run_cli([
            self.tool_request(), stream({"type": "text", "text": ""}, "end_turn"),
        ], file_exists=False)
        tool_result = result[2][1]["messages"][2]["content"][0]
        self.assertEqual(tool_result["tool_use_id"], "call_read")
        self.assertTrue(tool_result["is_error"])
        self.assertIn("does not exist", tool_result["content"])

    def test_added_directory_exposes_files_and_requires_opt_in_for_instructions(self):
        with TemporaryDirectory() as extra:
            root = Path(extra).resolve()
            data = root / "result.txt"
            data.write_text("content from the additional directory", encoding="utf-8")
            (root / "AGENTS.md").write_text("Instructions unique to this fixture.", encoding="utf-8")
            for opt_in in (False, True):
                with self.subTest(opt_in=opt_in):
                    flags = ["--add-dir", str(root)]
                    if opt_in:
                        flags.append("--load-dir-config")
                    code, _, requests, events, _ = self.run_cli([
                        self.tool_request(path=str(data)), stream({"type": "text", "text": ""}, "end_turn"),
                    ], flags=flags)
                    self.assertEqual(code, 0)
                    first, final = requests
                    self.assertEqual(first["system"], final["system"])
                    self.assertEqual(first["tools"], final["tools"])
                    self.assertIn(json.dumps(str(root), ensure_ascii=False), first["system"])
                    self.assertEqual("Instructions unique to this fixture." in first["system"], opt_in)
                    self.assertEqual(final["messages"][2]["content"][0]["content"], data.read_text())
                    self.assertEqual(events[0]["data"]["workspace_roots"][1], {
                        "path": str(root), "load_config": opt_in, "read_only": True,
                    })

    def test_incomplete_stream_never_executes_tool(self):
        code, output, requests, events, _ = self.run_cli([self.tool_request(finished=False)])
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "error", 1))
        self.assertFalse(any(event["event"].startswith("tool.") for event in events))

    def test_noninteractive_references_record_the_expanded_user_message(self):
        code, output, requests, events, _ = self.run_cli([
            stream({"type": "text", "text": ""}, "end_turn"),
        ], task="Summarize @scores.csv#2-2.")
        self.assertEqual((code, output["answer"]), (0, "78.75"))
        submitted = requests[0]["messages"][0]["content"]
        self.assertEqual(events[0]["data"]["task"], submitted)
        self.assertIn('Referenced file "scores.csv" (lines 2-2):\na,78.75', submitted)
        self.assertNotIn("name,score", submitted)

    def test_empty_tool_argument_delta_preserves_empty_object(self):
        block = {"type": "tool_use", "id": "call_read", "name": "read_file", "input": {}}
        code, output, requests, events, _ = self.run_cli([
            stream(block, "tool_use", partial_json=""), stream({"type": "text", "text": ""}, "end_turn"),
        ])
        self.assertEqual((code, output["stop_reason"]), (0, "max_turns"))
        result = requests[1]["messages"][2]["content"][0]
        self.assertEqual(result["tool_use_id"], "call_read")
        self.assertIn("requires a string path", result["content"])

    def test_invalid_tool_arguments_or_empty_id_never_dispatches(self):
        for call_id, arguments in (("call_read", '{"path":'), ("call_read", "null"), ("", "{}")):
            with self.subTest(call_id=call_id, arguments=arguments):
                block = {"type": "tool_use", "id": call_id, "name": "read_file", "input": {}}
                code, output, _, events, _ = self.run_cli([stream(block, "tool_use", partial_json=arguments)])
                self.assertEqual((code, output["stop_reason"]), (1, "error"))
                self.assertFalse(any(event["event"] == "tool.started" for event in events))

    def test_protected_clearing_excludes_only_tools_the_request_declares(self):
        counted = []

        def handle(request):
            counted.append(json.loads(request.content))
            return httpx2.Response(200, json={"input_tokens": 100})

        def call(name, call_id):
            block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
            return AssistantMessage("", (ToolCall(call_id, name, {}),), NativeContent("anthropic", (block,)))

        with Image.new("RGB", (2, 2)) as picture, io.BytesIO() as stream:
            picture.save(stream, format="PNG")
            blocks = (TextBlock("A chart."), ImageBlock(stream.getvalue(), "image/png"))
        lookup = ToolDefinition("mcp__catalog__lookup", "Look up a record.", {"type": "object"}, source="mcp")
        todos = ToolDefinition("update_todos", "Replace the todo list.", {"type": "object"})
        with anthropic.Anthropic(
            api_key="test-key", base_url="https://api.anthropic.com", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
        ) as client:
            # No protected tool is declared and no result holds media.
            session = AnthropicSession(client, cli.DEFAULT_MODEL, "Stable", clear_old_at=100,
                                       protect_clear_tools=True, tools=(lookup,))
            loaded = Conversation.start("The task").append(call("load_tool", "load")).append(
                ToolMessage((ToolResult("load", "Loaded."),), (lookup,)),
            )
            session.prepare(loaded, allow_tools=True).count_input()
            # The todo tool is declared at startup and the media-producing
            # tool only through its inline definition.
            session = AnthropicSession(client, cli.DEFAULT_MODEL, "Stable", clear_old_at=100,
                                       protect_clear_tools=True, tools=(todos, lookup))
            conversation = loaded.append(call("update_todos", "todo")).append(ToolMessage((ToolResult("todo", "Saved."),)))
            conversation = conversation.append(call(lookup.name, "chart")).append(ToolMessage((
                ToolResult("chart", text_projection(blocks), content_blocks=blocks),
            )))
            session.prepare(conversation, allow_tools=True).count_input()

        without, protected = (data["context_management"]["edits"][0] for data in counted)
        self.assertNotIn("exclude_tools", without)
        self.assertEqual(protected["exclude_tools"], [lookup.name, "update_todos"])

    def test_signed_compaction_replays_recent_batch_and_keeps_clearing_enabled(self):
        requests = []
        signed = {"type": "compaction", "content": "Previous round summary.", "signature": "opaque"}
        usage = {
            "input_tokens": 0, "output_tokens": 0,
            "iterations": [{"type": "compaction", "input_tokens": 80, "output_tokens": 20}],
        }

        def handle(request):
            data = json.loads(request.content)
            betas = set(request.headers.get("anthropic-beta", "").split(","))
            requests.append((data, betas))
            if request.url.path.endswith("/count_tokens"):
                return httpx2.Response(200, json={
                    "input_tokens": 160, "context_management": {"original_input_tokens": 340},
                })
            if data.get("compaction"):
                return httpx2.Response(200, json={
                    "id": "msg_compacted", "model": cli.DEFAULT_MODEL, "role": "assistant",
                    "type": "message", "content": [signed], "stop_reason": "compaction", "usage": usage,
                })
            return self.tool_request()

        with anthropic.Anthropic(
            api_key="test-key", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
        ) as client:
            session = AnthropicSession(client, cli.DEFAULT_MODEL, "Stable",
                                       output_tokens=800, clear_old_at=100, prompt_cache=True)
            conversation = Conversation.start("The task")
            first = session.prepare(conversation, allow_tools=True).send(lambda: None, self.fail)
            conversation = conversation.append(first.message).append(ToolMessage((ToolResult("call_read", "latest result"),)))
            prepared = session.prepare(conversation, allow_tools=True)
            self.assertEqual(prepared.count_input().compaction_tokens, 340)
            compacted = prepared.compact()
            self.assertEqual((compacted.tokens, compacted.retained_tool_batch), (100, True))
            self.assertEqual(compacted.prepared.count_input().tokens, 160)
            session.prepare(compacted.conversation, allow_tools=True).count_input()
            resumed = compacted.prepared.send(lambda: None, self.fail)
            later = compacted.conversation.append(resumed.message).append(ToolMessage((ToolResult("call_read", "a later result"),)))
            session.prepare(later, allow_tools=False).count_input()

        initial, before, summary, recount, reconstructed, continued, later = requests
        self.assertEqual(reconstructed, recount)
        summary_request, summary_betas = summary
        self.assertEqual(summary_betas, {COMPACTION_BETA})
        self.assertEqual(summary_request["max_tokens"], 800)
        self.assertEqual(summary_request["messages"], initial[0]["messages"])
        self.assertNotIn("context_management", summary_request)
        self.assertEqual(recount[0]["messages"][:3], [
            {"role": "assistant", "content": [signed]}, *before[0]["messages"][-2:],
        ])
        for data, betas in (recount, continued, later):
            self.assertEqual(betas - {"token-counting-2024-11-01"}, {COMPACTION_BETA, CLEAR_BETA})
            self.assertEqual(data["cache_control"], {"type": "ephemeral"})
            self.assertEqual(data["context_management"], before[0]["context_management"])

    def test_exhausted_budget_records_tool_as_skipped(self):
        code, output, requests, events, _ = self.run_cli([self.tool_request()], token_budget=35)
        self.assertEqual((code, output["stop_reason"], len(requests)), (0, "token_budget", 1))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))
        skipped, = [event["data"] for event in events if event["event"] == "tool.finished"]
        self.assertEqual(skipped["call_id"], "call_read")
        self.assertTrue(skipped["is_error"])

    def test_environment_file_and_external_symlink_are_rejected(self):
        alias_error = "reparse point" if os.name == "nt" else "outside the working directory"
        for path, message in ((".env", "private"), ("outside-link", alias_error)):
            with self.subTest(path=path):
                result = self.run_cli([
                    self.tool_request(path=path), stream({"type": "text", "text": ""}, "end_turn"),
                ])
                tool_result = result[2][1]["messages"][2]["content"][0]
                self.assertTrue(tool_result["is_error"])
                self.assertIn(message, tool_result["content"])

    def test_zero_budget_makes_no_model_request(self):
        code, output, requests, _, _ = self.run_cli([], token_budget=0)
        self.assertEqual((code, output["stop_reason"], len(requests)), (0, "token_budget", 0))

    def test_oversize_input_reserves_output_and_never_calls_generation(self):
        code, output, requests, events, _ = self.run_cli([], context_window=4300, counted_tokens=3500, flags=("--compact-at", "1"))
        self.assertEqual((code, output["stop_reason"], requests), (1, "context_limit", []))
        checked, = [event["data"] for event in events if event["event"] == "context.checked"]
        self.assertEqual((checked["input_tokens"], checked["allowed_input_tokens"]), (3500, 3276))
        self.assertFalse(any(event["event"] == "model.finished" for event in events))

    def test_failed_token_count_is_logged_without_a_generation_attempt(self):
        with patch("wippen.core.retries.sleep") as wait:
            code, output, requests, events, _ = self.run_cli([], count_status=503, flags=("--compact-at", "1"))
        self.assertEqual(wait.call_count, 4)
        self.assertEqual((code, output["stop_reason"], requests), (1, "context_count_error", []))
        checked, = [event["data"] for event in events if event["event"] == "context.checked"]
        self.assertIn("HTTP 503", checked["error"])
        self.assertFalse(any(event["event"] == "model.finished" for event in events))
