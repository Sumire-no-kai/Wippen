import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import anthropic
import httpx2

from wippen import cli


def stream(block, stop_reason, *, finished=True, path="scores.csv"):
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
                {"type": "input_json_delta", "partial_json": json.dumps({"path": path})}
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
    def run_cli(
        self, responses, *, file_exists=True, max_turns=2, token_budget=100_000,
        context_window=1_000_000, counted_tokens=250, count_status=200,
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
            return next(queue)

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
                code = cli.main([
                    "--provider", "anthropic", "--base-url", "http://tapedeck.test",
                    "--workdir", str(workdir), "--log-dir", str(root / "logs"),
                    "--max-turns", str(max_turns), "--token-budget", str(token_budget),
                    "--context-window", str(context_window), "Read the score.",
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
            self.assertEqual(len(counts), sum(event["event"] == "context.checked" for event in events))
            for counted, sent in zip(counts, requests):
                self.assertEqual(counted, {key: sent[key] for key in counted})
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
        self.assertEqual(stderr, "78.75\n")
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
            self.assertEqual(timing["total_ns"], sum(timing[key] for key in ("model_ns", "tool_ns", "harness_ns")))

    def test_missing_file_returns_paired_tool_error(self):
        result = self.run_cli([
            self.tool_request(), stream({"type": "text", "text": ""}, "end_turn"),
        ], file_exists=False)
        tool_result = result[2][1]["messages"][2]["content"][0]
        self.assertEqual(tool_result["tool_use_id"], "call_read")
        self.assertTrue(tool_result["is_error"])
        self.assertIn("does not exist", tool_result["content"])

    def test_incomplete_stream_never_executes_tool(self):
        code, output, requests, events, _ = self.run_cli([self.tool_request(finished=False)])
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "error", 1))
        self.assertFalse(any(event["event"].startswith("tool.") for event in events))

    def test_exhausted_budget_records_tool_as_skipped(self):
        code, output, requests, events, _ = self.run_cli([self.tool_request()], token_budget=35)
        self.assertEqual((code, output["stop_reason"], len(requests)), (0, "token_budget", 1))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))
        skipped, = [event["data"] for event in events if event["event"] == "tool.finished"]
        self.assertEqual(skipped["call_id"], "call_read")
        self.assertTrue(skipped["is_error"])

    def test_environment_file_and_external_symlink_are_rejected(self):
        for path, message in ((".env", "private"), ("outside-link", "outside the working directory")):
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
        code, output, requests, events, _ = self.run_cli([], context_window=4300, counted_tokens=250)
        self.assertEqual((code, output["stop_reason"], requests), (1, "context_limit", []))
        checked, = [event["data"] for event in events if event["event"] == "context.checked"]
        self.assertEqual((checked["input_tokens"], checked["allowed_input_tokens"]), (250, 204))
        self.assertFalse(any(event["event"] == "model.finished" for event in events))

    def test_failed_token_count_is_logged_without_a_generation_attempt(self):
        code, output, requests, events, _ = self.run_cli([], count_status=503)
        self.assertEqual((code, output["stop_reason"], requests), (1, "context_count_error", []))
        checked, = [event["data"] for event in events if event["event"] == "context.checked"]
        self.assertIn("HTTP 503", checked["error"])
        self.assertFalse(any(event["event"] == "model.finished" for event in events))
