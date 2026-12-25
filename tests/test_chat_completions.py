import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx2
from openai import OpenAI

from catalog_fixture import cli_main
from stream_fixture import cut
from wippen import cli
from wippen.tools.builtins import SessionTodos
from wippen.core.messages import FINAL_TURN
from wippen.providers.presets import CHAT_PRESETS
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry


USAGE = {"prompt_tokens": 40, "completion_tokens": 5, "total_tokens": 45}


def chunk(delta=None, *, finish=None, usage=None):
    """Build one Chat Completions stream event in the provider's wire format."""
    choices = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage is not None:
        choices = []
    return {"id": "cmpl-test", "object": "chat.completion.chunk", "created": 0,
            "model": "fixture-model", "choices": choices, "usage": usage}


def stream(*events):
    """Return the complete SSE body, including the finish marker."""
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")


def tool_stream(*, argument_tail='res.csv"}', finish="tool_calls", include_usage=True, tool_name="read_file"):
    """Emit a reasoning delta and one tool call whose arguments span two chunks."""
    first_call = {
        "index": 0, "id": "read-1", "type": "function",
        "function": {"name": tool_name, "arguments": '{"path":"sco'},
    }
    last_call = {"index": 0, "function": {"arguments": argument_tail}}
    parts = [
        chunk({"role": "assistant", "reasoning_content": "Retain provider reasoning."}),
        chunk({"tool_calls": [first_call]}),
        chunk({"tool_calls": [last_call]}),
    ]
    if finish is not None:
        parts.append(chunk(finish=finish))
    if include_usage:
        parts.append(chunk(usage=USAGE))
    return stream(*parts)


class ChatCompletionsTests(unittest.TestCase):
    def test_text_sessions_do_not_import_pillow(self):
        # Pillow measures images only; importing the adapter must not load it.
        code = "import sys, wippen.providers.chat_completions; print('PIL' in sys.modules)"
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(run.stdout.strip(), "False")

    def run_cli(self, *responses, preset=None, extra_args=()):
        requests = []
        queue = iter(responses)

        def handle(request):
            self.assertTrue(request.url.path.endswith("/chat/completions"))
            requests.append(json.loads(request.content))
            return next(queue)

        if preset:
            options = CHAT_PRESETS[preset]
            mode, key_env, base_url = ["--preset", preset], options.key_env, options.base_url
        else:
            base_url = "http://tapedeck.test/v1"
            mode = ["--provider", "chat-completions", "--base-url", base_url]
            key_env = "WIPPEN_CHAT_API_KEY"
        stdout, stderr = io.StringIO(), io.StringIO()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.joinpath("scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8", newline="\n")
            client = OpenAI(
                api_key="test-key", base_url=base_url, max_retries=0,
                http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
            )
            with (
                patch.dict(os.environ, {key_env: "test-key", "OPENAI_API_KEY": "unrelated-key"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch("openai.OpenAI", return_value=client) as constructor,
                redirect_stdout(stdout), redirect_stderr(stderr),
            ):
                code = cli_main([
                    *mode, "--model", "fixture-model", "--context-window", "16000", "--max-turns", "2",
                    "--workdir", directory, "--log-dir", str(root / "logs"), *extra_args, "Read scores.csv.",
                ])
            constructor.assert_called_once_with(base_url=base_url, max_retries=0, timeout=60, api_key="test-key")
            output = json.loads(stdout.getvalue())
            raw_log = Path(output["event_log"]).read_text(encoding="utf-8")
            self.assertNotIn("test-key", raw_log)
            self.assertNotIn("unrelated-key", raw_log)
            events = [json.loads(line) for line in raw_log.splitlines()]
        return code, output, events, requests, stderr.getvalue()

    def test_scores_csv_v1_preserves_native_prefix_and_records_actual_usage(self):
        answer = stream(chunk({"content": "78.75"}), chunk(finish="stop"), chunk(usage=USAGE))
        code, output, events, requests, displayed = self.run_cli(tool_stream(), answer)
        self.assertEqual((code, output["answer"], output["stop_reason"], output["tokens"]), (0, "78.75", "max_turns", 90))
        self.assertEqual(output["cost"], events[-1]["data"]["cost"])
        self.assertIsNone(output["cost"]["total_usd"])
        self.assertTrue(displayed.endswith("78.75\n"), displayed)
        self.assertTrue(all(event["version"] == 1 for event in events))
        self.assertEqual([event["sequence"] for event in events], list(range(1, len(events) + 1)))
        self.assertEqual([event["event"] for event in events], [
            "session.started", "turn.started", "context.checked", "model.started", "model.finished",
            "tool.started", "tool.finished", "turn.finished", "turn.started", "context.checked",
            "model.started", "model.finished", "turn.finished", "session.finished",
        ])
        first, last = requests
        self.assertEqual(first["tools"], last["tools"])
        self.assertEqual(first["stream_options"], {"include_usage": True})
        self.assertEqual(last["tool_choice"], "none")
        assistant = events[4]["data"]["message"]
        self.assertEqual(assistant["calls"][0]["arguments"], {"path": "scores.csv"})
        self.assertEqual(assistant["native"]["items"][0]["reasoning_content"], "Retain provider reasoning.")
        self.assertEqual(last["messages"], [
            *first["messages"], *assistant["native"]["items"],
            {"role": "tool", "tool_call_id": "read-1", "content": "name,score\na,78.75\n"},
            {"role": "user", "content": FINAL_TURN},
        ])
        self.assertEqual((events[4]["data"]["stop_reason"], events[4]["data"]["usage"]), ("tool_calls", USAGE))
        self.assertEqual(events[2]["data"]["source"], "estimate")
        self.assertGreater(events[2]["data"]["input_tokens"], 0)
        self.assertEqual(events[7]["data"]["count_ns"], 0)

    def test_usage_on_the_finishing_chunk_counts_for_a_tool_turn(self):
        # DeepSeek reports usage on the last content chunk instead of a separate usage-only chunk.
        call = {
            "index": 0, "id": "read-1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"scores.csv"}'},
        }
        tool_turn = stream(chunk({"tool_calls": [call]}), {**chunk(finish="tool_calls"), "usage": USAGE})
        answer = stream({**chunk({"content": "78.75"}, finish="stop"), "usage": USAGE})
        code, output, events, requests, _ = self.run_cli(tool_turn, answer)
        self.assertEqual((code, output["answer"], output["tokens"], len(requests)), (0, "78.75", 90, 2))
        tool = next(event["data"] for event in events if event["event"] == "tool.finished")
        self.assertEqual((tool["status"], tool["call_id"]), ("completed", "read-1"))

    def test_preset_endpoints_use_their_own_credentials(self):
        for preset in CHAT_PRESETS:
            with self.subTest(preset=preset):
                answer = stream(chunk({"content": "78.75"}, finish="stop"), chunk(usage=USAGE))
                code, _, events, requests, _ = self.run_cli(answer, preset=preset)
                self.assertEqual(code, 0)
                self.assertEqual(events[0]["data"]["preset"], preset)
                self.assertEqual(requests[0]["stream_options"], {"include_usage": True})

    def test_incomplete_stream_never_dispatches(self):
        with patch("wippen.core.retries.sleep"):
            code, output, events, requests, _ = self.run_cli(*(tool_stream(finish=None) for _ in range(2)))
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "error", 2))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))

    def test_interrupted_reasoning_or_call_recovers_once_but_shown_text_does_not(self):
        done = stream(chunk({"content": "Done."}, finish="stop"), chunk(usage=USAGE))
        call = tool_stream(finish=None, include_usage=False)
        for label, interrupted, expected in (
            ("ended call", call, 2), ("dropped call", cut(call), 2),
            ("dropped reasoning", cut(stream(chunk({"reasoning_content": "Plan."}))), 2),
            ("dropped text", cut(stream(chunk({"reasoning_content": "Plan."}), chunk({"content": "Do"}))), 1),
            ("dropped refusal", cut(stream(chunk({"refusal": "No"}))), 1),
        ):
            with self.subTest(label), patch("wippen.core.retries.sleep"):
                _, output, events, requests, _ = self.run_cli(interrupted, done)
                self.assertEqual((output["stop_reason"], len(requests)), ("end_turn" if expected == 2 else "error", expected))
                self.assertEqual(requests, [requests[0]] * expected)
                self.assertFalse(any(event["event"] == "tool.started" for event in events))

    def test_malformed_tool_arguments_return_a_paired_error_and_valid_siblings_run(self):
        calls = [
            {"index": 0, "id": "broken", "type": "function",
             "function": {"name": "write_file", "arguments": '{"path":'}},
            {"index": 1, "id": "sibling", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"scores.csv"}'}},
        ]
        answer = stream(chunk({"content": "78.75"}, finish="stop"), chunk(usage=USAGE))
        code, output, events, requests, _ = self.run_cli(
            stream(chunk({"tool_calls": calls}), chunk(finish="tool_calls"), chunk(usage=USAGE)),
            tool_stream(), answer, extra_args=("--yes", "--max-turns", "3"),
        )
        self.assertEqual((code, output["answer"], len(requests)), (0, "78.75", 3))
        assistant, broken, sibling = requests[1]["messages"][-3:]
        self.assertEqual(assistant["tool_calls"][0]["function"]["arguments"], '{"path":')
        self.assertEqual(broken["tool_call_id"], "broken")
        self.assertEqual(json.loads(broken["content"]), {
            "is_error": True, "message": "Tool arguments must be a JSON object.",
        })
        self.assertEqual((sibling["tool_call_id"], sibling["content"]), ("sibling", "name,score\na,78.75\n"))
        self.assertFalse(any(row["event"] == "tool.approval" for row in events))
        self.assertIsNone(next(row["data"]["arguments"] for row in events if row["event"] == "tool.started"))
        finished = [row["data"] for row in events if row["event"] == "tool.finished"]
        self.assertEqual([(row["call_id"], row["is_error"]) for row in finished],
                         [("broken", True), ("sibling", False), ("read-1", False)])
        self.assertEqual(requests[2]["messages"][:len(requests[1]["messages"])], requests[1]["messages"])

    def test_stream_interrupt_retains_visible_text_and_attempt_without_dispatch(self):
        class InterruptedBody(httpx2.SyncByteStream):
            def __iter__(self):
                yield f'data: {json.dumps(chunk({"content": "Reading the file."}))}\n\n'.encode()
                raise KeyboardInterrupt

        response = httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, stream=InterruptedBody(),
        )
        code, output, events, _, _ = self.run_cli(response)
        self.assertEqual((code, output["stop_reason"]), (130, "cancelled"))
        started, finished = [event["data"] for event in events if event["event"].startswith("model.")]
        self.assertEqual(started["turn"], finished["turn"])
        self.assertEqual(finished["partial_text"], "Reading the file.")
        self.assertIsNone(finished["message"])
        self.assertFalse(any(event["event"] == "tool.started" for event in events))

    def test_missing_usage_stops_before_tool_dispatch(self):
        code, output, events, requests, _ = self.run_cli(tool_stream(include_usage=False))
        self.assertEqual((code, output["stop_reason"], len(requests)), (1, "usage_unavailable", 1))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))
        skipped = next(event["data"] for event in events if event["event"] == "tool.finished")
        self.assertEqual((skipped["status"], skipped["call_id"]), ("skipped", "read-1"))

    def test_provider_context_rejection_is_observable_without_pretending_a_count(self):
        response = httpx2.Response(400, json={"error": {"code": "context_length_exceeded", "message": "too large"}})
        code, output, events, _, _ = self.run_cli(response)
        self.assertEqual((code, output["stop_reason"]), (1, "context_limit"))
        self.assertEqual(events[4]["data"]["normalized_stop_reason"], "context_limit")
        self.assertIsNone(events[4]["data"]["usage"])

    def test_final_turn_skips_tool_calls_if_provider_ignores_tool_choice(self):
        code, output, events, requests, _ = self.run_cli(tool_stream(), extra_args=("--max-turns", "1"))
        self.assertEqual((code, output["stop_reason"], len(requests)), (0, "max_turns", 1))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))
        self.assertEqual(requests[0]["tool_choice"], "none")

    def test_noninteractive_side_effect_needs_yes_and_logs_the_decision(self):
        for granted in (False, True):
            with self.subTest(granted=granted):
                side_effects = []
                tool = Tool(
                    ToolDefinition("write_fixture", "A side effect in the test", {"type": "object"}, read_only=False),
                    lambda arguments: side_effects.append(arguments["path"]) or "saved",
                )
                answer = stream(chunk({"content": "done"}), chunk(finish="stop"), chunk(usage=USAGE))
                with patch.object(
                    cli, "builtin_registry",
                    side_effect=lambda _, log, *, extra_tools=(), **settings: (ToolRegistry((tool, *extra_tools)), SessionTodos(log)),
                ):
                    code, _, events, requests, _ = self.run_cli(
                        tool_stream(tool_name="write_fixture"), answer,
                        extra_args=("--yes",) if granted else (),
                    )
                self.assertEqual(code, 0)
                self.assertEqual(side_effects, ["scores.csv"] if granted else [])
                approval = next(row for row in events if row["event"] == "tool.approval")
                finished = next(row for row in events if row["event"] == "tool.finished")
                self.assertLess(approval["sequence"], finished["sequence"])
                self.assertEqual(approval["data"], {
                    "turn": 1, "call_id": "read-1", "approved": granted, "by": "--yes" if granted else "policy",
                    "name": "write_fixture", "source": "mode_default",
                })
                self.assertEqual(finished["data"]["is_error"], not granted)
                self.assertEqual(requests[1]["messages"][-2]["tool_call_id"], "read-1")

    def test_tool_declarations_are_sorted_and_results_keep_call_order(self):
        calls = [
            {"index": 0, "id": "first", "type": "function", "function": {"name": "z", "arguments": "{}"}},
            {"index": 1, "id": "second", "type": "function", "function": {"name": "a", "arguments": "{}"}},
        ]
        registry = ToolRegistry(tuple(
            Tool(ToolDefinition(name, "A fixture", {"type": "object"}), lambda _, selected=name: selected)
            for name in ("z", "a")
        ))
        called = stream(chunk({"tool_calls": calls}), chunk(finish="tool_calls"), chunk(usage=USAGE))
        answer = stream(chunk({"content": "done"}), chunk(finish="stop"), chunk(usage=USAGE))
        with patch.object(cli, "builtin_registry", side_effect=lambda _, log, *, extra_tools=(), **settings: (registry, SessionTodos(log))):
            code, _, _, requests, _ = self.run_cli(called, answer)
        self.assertEqual(code, 0)
        self.assertEqual([tool["function"]["name"] for tool in requests[0]["tools"]], ["a", "z"])
        self.assertEqual(requests[0]["tools"], requests[1]["tools"])
        results = [message for message in requests[1]["messages"] if message["role"] == "tool"]
        self.assertEqual([(result["tool_call_id"], result["content"]) for result in results], [
            ("first", "z"), ("second", "a"),
        ])

    def test_builtin_search_read_edit_and_test_chain(self):
        def invoke(name, arguments):
            call = {"index": 0, "id": name, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)}}
            return stream(chunk({"tool_calls": [call]}), chunk(finish="tool_calls"), chunk(usage=USAGE))

        if os.name == "nt":
            command = "if ([IO.File]::ReadAllText('scores.csv').Contains('80.00')) { [Console]::Write('test passed') } else { exit 1 }"
        else:
            command = "grep -Fq '80.00' scores.csv && echo 'test passed'"
        todo = [{"text": "Verify the score", "status": "completed"}]
        code, output, events, requests, _ = self.run_cli(
            invoke("search_files", {"mode": "glob", "pattern": "*.csv"}),
            invoke("read_file", {"path": "scores.csv", "start_line": 2, "end_line": 2}),
            invoke("edit_file", {"path": "scores.csv", "old_text": "78.75", "new_text": "80.00"}),
            invoke("run_command", {"command": command}),
            invoke("update_todos", {"items": todo}),
            stream(chunk({"content": "done"}), chunk(finish="stop"), chunk(usage=USAGE)),
            extra_args=("--yes", "--max-turns", "6"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(output["todos"], todo)
        finished = [event["data"] for event in events if event["event"] == "tool.finished"]
        self.assertEqual([item["call_id"] for item in finished], [
            "search_files", "read_file", "edit_file", "run_command", "update_todos",
        ])
        self.assertTrue(all(not row["is_error"] for row in finished))
        self.assertIn("scores.csv", finished[0]["text"])
        self.assertEqual(finished[1]["text"], "a,78.75\n")
        self.assertIn("test passed", finished[3]["text"])
        self.assertEqual(next(event["data"] for event in events if event["event"] == "todo.updated"), {"items": todo})
        self.assertTrue(all(request["tools"] == requests[0]["tools"] for request in requests))
