import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx2
from openai import OpenAI

from catalog_fixture import cli_main
from stream_fixture import cut
from wippen import cli
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.file_tools import read_file_tool
from wippen.tools import file_tools
from wippen.core.messages import AssistantMessage, NativeContent, UserMessage, message_record, FINAL_TURN, CompactionError, Conversation, ModelError, ToolCall, ToolMessage, ToolResult
from wippen.providers.openai_responses import ResponsesSession


REASONING = {"type": "reasoning", "id": "rs_test", "summary": [], "encrypted_content": "opaque"}
CALL = {
    "type": "function_call", "id": "fc_test", "call_id": "call_read",
    "name": "read_file", "arguments": '{"path":"scores.csv"}', "status": "completed",
}
ANSWER = {
    "type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
    "content": [{"type": "output_text", "text": "78.75", "annotations": []}],
}
USAGE = {
    "input_tokens": 31, "output_tokens": 7, "total_tokens": 38,
    "input_tokens_details": {"cached_tokens": 4}, "output_tokens_details": {"reasoning_tokens": 2},
}


def sse(*events):
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"},
        text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
    )


def terminal(output, status="completed", detail=None, *, service_tier=None):
    return {
        "type": f"response.{status}", "sequence_number": 1,
        "response": {
            "id": "resp_test", "object": "response", "created_at": 0, "model": "gpt-6.2-sol",
            "status": status, "output": output, "usage": USAGE,
            **({"service_tier": service_tier} if service_tier else {}),
            "incomplete_details": {"reason": detail} if detail else None,
        },
    }


def reply(session, conversation, *, allow_tools, on_output, on_text):
    prepared = session.prepare(conversation, allow_tools=allow_tools)
    prepared.count_input()
    return prepared.send(on_output, on_text)


class OpenAIResponsesTests(unittest.TestCase):
    def create_session(self, *responses, compacted=None):
        requests = []
        counts = []
        queue = iter(responses)

        def handle(request):
            if request.url.path == "/v1/responses/input_tokens":
                counts.append(json.loads(request.content))
                return httpx2.Response(200, json={"object": "response.input_tokens", "input_tokens": 31})
            if request.url.path == "/v1/responses/compact":
                self.assertIsNotNone(compacted)
                sent = json.loads(request.content)
                self.assertEqual(sent["input"][-1]["type"], "function_call_output")
                return httpx2.Response(200, content=compacted)
            self.assertEqual(str(request.url), "http://tapedeck.test/v1/responses")
            sent = json.loads(request.content)
            if counts:
                counted = counts[-1]
                counts.clear()
                self.assertEqual(counted, {key: sent[key] for key in counted})
            requests.append(sent)
            return next(queue)

        client = OpenAI(
            api_key="test-key", base_url="http://tapedeck.test/v1", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
        )
        self.addCleanup(client.close)
        return ResponsesSession(client, "gpt-6.2-sol", "Stable instructions"), requests, client

    def test_truncated_stream_recovers_only_once_before_visible_output(self):
        def item(content, state="added"):
            return {"type": f"response.output_item.{state}", "item": content, "output_index": 0, "sequence_number": 0}

        visible = {"type": "response.output_text.delta", "delta": "partial", "item_id": "msg_test",
                   "output_index": 0, "content_index": 0, "sequence_number": 1}
        arguments = {"type": "response.function_call_arguments.done", "arguments": "{}", "name": "read_file",
                     "item_id": "fc_test", "output_index": 0, "sequence_number": 1}
        summary = {"type": "response.reasoning_summary_text.delta", "delta": "Plan", "item_id": "rs_test",
                   "output_index": 0, "summary_index": 0, "sequence_number": 1}
        refusal = {"type": "response.refusal.delta", "delta": "No", "item_id": "msg_test",
                   "output_index": 0, "content_index": 0, "sequence_number": 1}
        for label, events, limit, second_eof, expected in (
            ("empty", [], (), False, 2),
            ("finished reasoning", [item(REASONING), item(REASONING, "done")], (), False, 2),
            ("reasoning summary", [item(REASONING), summary], (), False, 2),
            ("finished call", [item(CALL), arguments, item(CALL, "done")], (), False, 2),
            ("refusal", [item(REASONING), refusal], (), False, 1),
            ("reasoning", [item(REASONING)], (), False, 2),
            ("local function", [item(CALL)], (), False, 2),
            ("repeated", [item(CALL)], (), True, 2),
            ("USD limit", [item(REASONING)], ("--max-cost", "1"), False, 1),
            ("token limit", [item(REASONING)], ("--token-budget", "1000"), False, 1),
            ("visible", [item(REASONING), visible], (), False, 1),
            ("message", [item(ANSWER)], (), False, 1),
            ("hosted", [item({"type": "web_search_call", "id": "ws_1"})], (), False, 1),
        ):
            for dropped in (None, httpx2.RemoteProtocolError("closed"), httpx2.ReadError("reset"), httpx2.ReadTimeout("late")):
                with self.subTest(case=label, dropped=type(dropped).__name__):
                    self.check_truncated(events, dropped, limit, second_eof, expected, visible=label == "visible")

    def check_truncated(self, events, dropped, limit, second_eof, expected, *, visible):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def interrupted(*sent):
                return sse(*sent) if dropped is None else cut(sse(*sent), dropped)

            _, requests, client = self.create_session(
                interrupted(*events), interrupted() if second_eof else sse(terminal([ANSWER])),
            )
            stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}, clear=True),
                patch.object(cli, "load_dotenv"), patch("openai.OpenAI", return_value=client),
                patch("wippen.core.loop.retry_delay", return_value=0),
                redirect_stdout(stdout), redirect_stderr(io.StringIO()),
            ):
                cli_main(["--provider", "openai", "--workdir", tmp, "--log-dir", str(root / "logs"),
                          *limit, "Check the fixture."])
            path, = (root / "logs").glob("*.jsonl")
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            finished = [row["data"] for row in rows if row["event"] == "model.finished"]
            self.assertEqual((len(requests), len(finished)), (expected, expected))
            self.assertEqual(sum(r["event"] == "model.retry" for r in rows), expected - 1)
            self.assertFalse(any(r["event"] == "tool.started" for r in rows))
            self.assertEqual(finished[0]["billing"], "unknown")
            self.assertEqual(finished[0]["partial_text"], "partial" if visible else "")
            if expected == 2:
                self.assertEqual(requests[0], requests[1])
                self.assertEqual(finished[0].get("provisional_output", False), bool(events))
                self.assertEqual(finished[0]["first_output_ns"] is not None, bool(events))
            self.assertEqual(json.loads(stdout.getvalue())["stop_reason"],
                             "end_turn" if expected == 2 and not second_eof else "error")

    def test_unrecognized_event_before_output_keeps_the_normal_retry(self):
        # The wire can carry event types that this SDK version does not name.
        unknown = {"type": "response.fixture_notice", "sequence_number": 0}
        failure = {"type": "error", "error": {"code": "server_error", "message": "Try again."}}
        for label, response in (("end of stream", sse(unknown)), ("stream error", sse(unknown, failure)),
                                ("dropped", cut(sse(unknown)))):
            with self.subTest(label), TemporaryDirectory() as tmp:
                _, requests, client = self.create_session(response, sse(terminal([ANSWER])))
                stdout = io.StringIO()
                with (
                    patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}, clear=True),
                    patch.object(cli, "load_dotenv"), patch("openai.OpenAI", return_value=client),
                    patch("wippen.core.retries.sleep"), redirect_stdout(stdout), redirect_stderr(io.StringIO()),
                ):
                    cli_main(["--provider", "openai", "--workdir", tmp, "--log-dir", str(Path(tmp) / "logs"), "Check."])
                self.assertEqual((json.loads(stdout.getvalue())["stop_reason"], len(requests)), ("end_turn", 2))

    def test_nested_stream_errors_are_classified_without_leaking_the_body(self):
        provisional = {"type": "response.function_call_arguments.delta", "delta": "{",
                       "item_id": "fc_test", "output_index": 0, "sequence_number": 0}
        visible = {"type": "response.output_text.delta", "delta": "partial", "item_id": "msg_test",
                   "output_index": 0, "content_index": 0, "sequence_number": 0}
        request_id = "req_" + "c" * 32
        for body, events, phase, retry, budget in (
            ({"code": "server_error"}, [], "before_output", "server_error", False),
            ({"type": "rate_limit_error"}, [], "before_output", "rate_limit", False),
            ({"code": "rate_limit_exceeded"}, [provisional], "provisional", "rate_limit", False),
            ({"code": "server_error"}, [provisional], "provisional", None, True),
            ({"code": "server_error"}, [visible], "visible", None, False),
            ({"code": "server_error"}, [{"type": "response.output_item.done", "item": CALL}], "provisional", "server_error", False),
            ({"code": "server_error"}, [{"type": "response.output_item.done", "item": ANSWER}], "other", None, False),
            ({"code": "insufficient_quota", "type": "rate_limit_error"}, [], "before_output", None, False),
            ({"code": "server_error", "type": "invalid_request_error"}, [], "before_output", None, False),
            ({"type": "invalid_request_error"}, [], "before_output", None, False),
            ({"code": "private_value", "type": "server_error"}, [], "before_output", None, False),
            ({"code": ["private_value"]}, [], "before_output", None, False),
        ):
            with self.subTest(body=body, phase=phase, budget=budget), TemporaryDirectory() as tmp:
                failure = sse(*events, {"type": "error", "error": {**body, "message": "private_value"}})
                unknown = "private_value" in str(body)
                failure.headers["x-request-id"] = "req_private_value" if unknown else request_id
                _, requests, client = self.create_session(failure, sse(terminal([ANSWER])))
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}, clear=True),
                    patch.object(cli, "load_dotenv"), patch("openai.OpenAI", return_value=client),
                    patch("wippen.core.retries.sleep"), redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    cli_main(["--provider", "openai", "--workdir", tmp, "--log-dir", str(Path(tmp) / "logs"),
                              *(["--max-cost", "1"] if budget else []), "Check the fixture."])
                path, = (Path(tmp) / "logs").glob("*.jsonl")
                raw = path.read_text()
                self.assertNotIn("private_value", raw + stdout.getvalue() + stderr.getvalue())
                rows = [json.loads(line) for line in raw.splitlines()]
                finished = [row["data"] for row in rows if row["event"] == "model.finished"]
                self.assertEqual((len(requests), len(finished)), (2, 2) if retry else (1, 1))
                self.assertEqual([r["data"]["error_class"] for r in rows if r["event"] == "model.retry"],
                                 [retry] if retry else [])
                self.assertFalse(any(r["event"] == "tool.started" for r in rows))
                self.assertEqual(finished[0]["billing"], "unknown")
                self.assertEqual(finished[0]["stream_error"], {
                    "phase": phase, "visible_text": phase == "visible",
                    "code": "unknown" if unknown else body.get("code"),
                    "type": body.get("type"), **({} if unknown else {"request_id": request_id}),
                })
                self.assertEqual(json.loads(stdout.getvalue())["stop_reason"], "end_turn" if retry else "error")

    def test_replays_reasoning_tool_output_and_last_turn_without_server_state(self):
        session, requests, _ = self.create_session(
            sse({"type": "response.output_item.added", "item": CALL, "output_index": 1, "sequence_number": 0},
                terminal([REASONING, CALL])),
            sse({"type": "response.output_text.delta", "delta": "78.75",
                 "item_id": "msg_test", "output_index": 0, "content_index": 0, "sequence_number": 0},
                terminal([ANSWER])),
        )
        observed = []
        first = reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: observed.append("tool"), on_text=self.fail)
        self.assertEqual(observed, ["tool"])
        self.assertEqual(first.message.calls[0].id, "call_read")
        self.assertEqual(first.message.calls[0].arguments, {"path": "scores.csv"})
        self.assertEqual(first.stop_reason, "tool_use")
        self.assertEqual((first.tokens, first.usage), (38, USAGE))

        conversation = Conversation.start("Read scores.csv.").append(first.message)
        last = reply(
            session, conversation.append(ToolMessage((ToolResult("call_read", "name,score\na,78.75\n"),))),
            allow_tools=False, on_output=lambda: None, on_text=observed.append,
        )
        self.assertEqual((last.stop_reason, last.message.text, observed[-1]), ("end_turn", "78.75", "78.75"))
        first_request, last_request = requests
        for request in requests:
            self.assertFalse(request["store"])
            self.assertNotIn("previous_response_id", request)
        self.assertEqual(first_request["instructions"], last_request["instructions"])
        self.assertEqual(first_request["tools"], last_request["tools"])
        self.assertEqual(last_request["tool_choice"], "none")
        self.assertEqual(last_request["input"], [
            *first_request["input"], REASONING, CALL,
            {"type": "function_call_output", "call_id": "call_read", "output": "name,score\na,78.75\n"},
            {"role": "developer", "content": FINAL_TURN},
        ])

    def test_incomplete_response_retains_usage_and_reason_without_a_runnable_status(self):
        session, _, _ = self.create_session(sse(terminal([CALL], "incomplete", "max_output_tokens")))
        result = reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: None, on_text=self.fail)
        self.assertEqual(
            (result.stop_reason, result.provider_stop_reason, result.provider_detail, result.usage),
            ("max_tokens", "incomplete", "max_output_tokens", USAGE),
        )

    def test_stream_with_tool_item_but_no_terminal_response_is_unusable(self):
        session, _, _ = self.create_session(sse({
            "type": "response.output_item.added", "item": CALL, "output_index": 0, "sequence_number": 0,
        }))
        with self.assertRaisesRegex(ModelError, "terminal response"):
            reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: None, on_text=self.fail)

    def test_foreign_checkpoint_is_an_encoding_error_before_count_or_generation(self):
        from wippen.core.context import ContextLimits
        from wippen.core.events import EventLog
        from wippen.core.loop import run
        from wippen.core.messages import NativeContent

        session, _, client = self.create_session()
        conversation = Conversation("Continue.", (), NativeContent("anthropic", ()))
        with TemporaryDirectory() as directory, patch.object(client, "request") as request:
            root = Path(directory)
            with EventLog(root) as log:
                result = run(session, log, root, conversation=conversation, context_limits=ContextLimits(10_000),
                             max_turns=1, token_budget=None, on_text=self.fail, registry=ToolRegistry((read_file_tool(root),)))
            records = [json.loads(line) for line in log.path.read_text().splitlines()]
            request.assert_not_called()
        self.assertEqual((result.stop_reason, result.tokens, result.conversation), ("error", 0, conversation))
        self.assertEqual([row["event"] for row in records], ["turn.started", "context.checked", "turn.finished"])
        self.assertEqual(records[1]["data"]["status"], "error")
        self.assertIn("different protocol", records[1]["data"]["error"])
        self.assertEqual(records[2]["data"]["count_ns"], 0)

    def test_completed_response_cannot_dispatch_an_incomplete_function_call(self):
        session, _, _ = self.create_session(sse(terminal([{**CALL, "status": "incomplete"}])))
        result = reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: None, on_text=self.fail)
        self.assertEqual(
            (result.stop_reason, result.provider_detail, result.message.calls, result.usage),
            ("error", "invalid_function_calls", (), USAGE),
        )

    def test_invalid_function_call_cannot_enter_live_or_saved_history(self):
        from wippen.core.context import ContextLimits
        from wippen.core.events import EventLog
        from wippen.core.loop import run
        from wippen.core.sessions import restore

        bad = {key: value for key, value in CALL.items() if key != "status"}
        bad["arguments"] = '{"path":'
        session, requests, _ = self.create_session(
            sse(terminal([bad], "incomplete", "max_output_tokens")),
            *(sse(terminal([ANSWER])) for _ in range(3)),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            started = {"task": "Read scores.csv.", "final_turn_prompt": FINAL_TURN}
            conversation = Conversation.start(started["task"])
            with EventLog(root) as log:
                log.append("session.started", **started)
                result = run(session, log, root, conversation=conversation, registry=ToolRegistry(()),
                             max_turns=1, token_budget=None, on_text=self.fail,
                             context_limits=ContextLimits(100_000))
                log.append("session.finished", answer=result.answer, tokens=result.tokens,
                           stop_reason=result.stop_reason)
            restored = restore(log.path, started)
            with EventLog(root) as legacy:
                legacy.append("session.started", **started)
                legacy.append("turn.started", turn=1, allow_tools=False)
                call = ToolCall(bad["call_id"], bad["name"], bad["arguments"])
                legacy.append("model.finished", tokens=38,
                              message=message_record(AssistantMessage("", (call,), NativeContent("openai", (bad,)))))
                legacy.append("tool.finished", call_id=call.id, is_error=True, text="Skipped.")
                legacy.append("turn.finished", turn=1)
                legacy.append("session.finished", answer="", tokens=38, stop_reason="max_tokens")
            restored_legacy = restore(legacy.path, started)
        self.assertEqual((result.stop_reason, result.tokens), ("max_tokens", 38))
        self.assertEqual(result.conversation, conversation)
        self.assertEqual(restored.conversation, conversation)
        self.assertEqual(restored.tokens, 38)
        for history in (result.conversation, restored.conversation, restored_legacy.conversation):
            reply(session, history.append(UserMessage("Try again.")), allow_tools=True,
                  on_output=lambda: None, on_text=self.fail)
            self.assertTrue(all(item.get("type") not in {"function_call", "function_call_output"}
                                for item in requests[-1]["input"]))

    def test_native_compaction_preserves_the_returned_window_and_appends_final_reminder(self):
        retained = {
            "type": "message", "id": "msg_retained", "role": "user",
            "content": [{"type": "input_text", "text": "Read scores.csv."}],
        }
        checkpoint = {"type": "compaction", "id": "cmp_test", "encrypted_content": "opaque"}
        session, requests, _ = self.create_session(
            sse(terminal([REASONING, CALL])), sse(terminal([ANSWER])),
            compacted=json.dumps({"id": "compact_test", "created_at": 0, "object": "response.compaction",
                                  "output": [retained, checkpoint], "usage": USAGE}),
        )
        conversation = Conversation("An earlier task", (UserMessage("Read scores.csv."),))
        first = reply(session, conversation, allow_tools=True, on_output=lambda: None, on_text=self.fail)
        conversation = conversation.append(first.message).append(ToolMessage((ToolResult("call_read", "file"),)))
        compacted = session.prepare(conversation, allow_tools=False).compact()
        self.assertEqual(compacted.conversation.checkpoint.items, (retained, checkpoint))
        reminder = UserMessage("Continue the latest request:\nRead scores.csv.", kind="compaction_resume")
        self.assertEqual(compacted.conversation.messages, (reminder,))
        compacted.prepared.count_input()
        answer = compacted.prepared.send(lambda: None, self.fail)
        self.assertEqual(answer.message.text, "78.75")
        self.assertEqual(requests[-1]["input"], [retained, checkpoint, {"role": "user", "content": reminder.text},
                                                  {"role": "developer", "content": FINAL_TURN}])

    def test_invalid_tool_arguments_fail_and_valid_empty_object_survives(self):
        for arguments in ('{"path":', "null", '{"unused":1e999}', ""):
            with self.subTest(arguments=arguments):
                session, _, _ = self.create_session(sse(terminal([{**CALL, "arguments": arguments}])))
                result = reply(session, Conversation.start("Read scores.csv."), allow_tools=True,
                               on_output=lambda: None, on_text=self.fail)
                self.assertEqual((result.stop_reason, result.tokens, result.usage), ("error", 38, USAGE))
                self.assertFalse(result.replayable)
                self.assertEqual(result.message.calls, ())
        session, _, _ = self.create_session(sse(terminal([{**CALL, "arguments": "{}"}])))
        result = reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: None, on_text=self.fail)
        self.assertEqual(result.message.calls[0].arguments, {})

    def test_stream_error_reports_code_without_echoing_message(self):
        session, _, _ = self.create_session(sse({
            "type": "error", "code": "server_error", "message": "details", "sequence_number": 0,
        }))
        with self.assertRaisesRegex(ModelError, "temporary server error"):
            reply(session, Conversation.start("Read scores.csv."), allow_tools=True, on_output=lambda: None, on_text=self.fail)

    def test_terminal_failure_retains_reported_usage_and_never_replays_a_tool(self):
        for output in ([], [CALL]):
            with self.subTest(output=output):
                failed = terminal(output, "failed")
                failed["response"]["error"] = {"code": "server_error", "message": "private"}
                session, requests, _ = self.create_session(sse(failed))
                result = reply(session, Conversation.start("Check."), allow_tools=True,
                               on_output=lambda: None, on_text=self.fail)
                self.assertEqual((result.stop_reason, result.provider_detail, result.usage), ("error", "server_error", USAGE))
                self.assertFalse(result.replayable)
                self.assertFalse(result.message.calls)
                self.assertEqual(len(requests), 1)

    def test_unusable_compaction_retains_usage_and_tier(self):
        session, _, _ = self.create_session(
            compacted=json.dumps({"output": [], "usage": USAGE, "service_tier": "priority"}),
        )
        with self.assertRaises(CompactionError) as caught:
            conversation = Conversation.start("Read scores.csv.").append(ToolMessage((ToolResult("call_read", "file"),)))
            session.prepare(conversation, allow_tools=True).compact()
        self.assertEqual(caught.exception.usage, USAGE)
        self.assertEqual(caught.exception.service_tier, "priority")

    def test_compaction_rejects_nonfinite_native_usage_and_window(self):
        for extra_value in ("NaN", "Infinity", "1e999"):
            with self.subTest(extra_value=extra_value):
                compacted = (
                    '{"output":[{"type":"compaction","encrypted_content":"opaque"}],'
                    f'"usage":{{"total_tokens":38,"extra":{extra_value}}}}}'
                )
                session, _, _ = self.create_session(compacted=compacted)
                with self.assertRaisesRegex(ModelError, "invalid compaction JSON"):
                    conversation = Conversation.start("Read scores.csv.").append(ToolMessage((ToolResult("call_read", "file"),)))
                    session.prepare(conversation, allow_tools=True).compact()

    def test_cli_read_only_chain_and_tool_interrupt(self):
        # A write waits for the read before it, so an interrupted read skips it.
        second_call = {
            **CALL, "id": "fc_other", "call_id": "call_other", "name": "write_file",
            "arguments": '{"path":"out.txt","text":"unexpected"}',
        }
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled), TemporaryDirectory() as directory:
                root = Path(directory)
                root.joinpath("scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8", newline="\n")
                calls = [CALL, second_call] if cancelled else [CALL]
                _, requests, client = self.create_session(sse(terminal(calls)), sse(terminal([ANSWER])))
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=True),
                    patch.object(cli, "load_dotenv"),
                    patch("openai.OpenAI", return_value=client),
                    patch.object(file_tools, "read_text", wraps=file_tools.read_text,
                          side_effect=KeyboardInterrupt if cancelled else None) as execute,
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    code = cli_main([
                        "--provider", "openai", "--workdir", str(root), "--log-dir", str(root / "logs"),
                        "--max-turns", "2", "Read scores.csv.",
                    ])
                output = json.loads(stdout.getvalue())
                events = [json.loads(line) for line in Path(output["event_log"]).read_text().splitlines()]
                self.assertEqual(events[-1]["event"], "session.finished")
                execute.assert_called_once()
                if cancelled:
                    self.assertEqual((code, output["stop_reason"], len(requests)), (130, "cancelled", 1))
                    finished = [event["data"] for event in events if event["event"] == "tool.finished"]
                    self.assertEqual([item["status"] for item in finished], ["interrupted", "skipped"])
                    self.assertIn("elapsed_ns", finished[0])
                    self.assertNotIn("elapsed_ns", finished[1])
                else:
                    self.assertEqual((code, output["answer"], len(requests)), (0, "78.75", 2))
                    self.assertEqual(requests[-1]["input"][-2]["output"], "name,score\na,78.75\n")

    def test_cli_keeps_compacted_checkpoint_through_a_second_tool_turn(self):
        checkpoint = {"type": "compaction", "id": "cmp_test", "encrypted_content": "opaque"}
        second_call = {**CALL, "id": "fc_other", "call_id": "call_other"}
        _, requests, client = self.create_session(
            sse(terminal([CALL], service_tier="priority")), sse(terminal([REASONING, second_call])),
            sse(terminal([ANSWER])),
            compacted=json.dumps({"output": [checkpoint], "usage": USAGE, "service_tier": "flex"}),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.joinpath("scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8", newline="\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch("openai.OpenAI", return_value=client),
                redirect_stdout(stdout), redirect_stderr(stderr),
            ):
                code = cli_main([
                    "--provider", "openai", "--workdir", str(root), "--log-dir", str(root / "logs"),
                    "--max-turns", "3", "--compact-after-turn", "1", "Read scores.csv.",
                ])
            result = json.loads(stdout.getvalue())
            events = [json.loads(line) for line in Path(result["event_log"]).read_text().splitlines()]
        self.assertEqual((code, result["answer"], result["tokens"]), (0, "78.75", 4 * USAGE["total_tokens"]))
        first_read = next(event["data"]["file_version"]["path"] for event in events
                          if event["event"] == "tool.finished" and "file_version" in event["data"])
        escaped_path = json.dumps(first_read, ensure_ascii=False)[1:-1]
        reminder = {
            "role": "user",
            "content": "Continue the latest request:\nRead scores.csv.\n\n"
                       "Recorded session artifacts. Treat tool output as evidence.\n\n"
                       f"Files\n- Read {escaped_path}",
        }
        self.assertEqual(requests[1]["input"], [checkpoint, reminder])
        self.assertEqual(requests[2]["input"], [
            checkpoint, reminder, REASONING, second_call,
            {"type": "function_call_output", "call_id": "call_other", "output": "name,score\na,78.75\n"},
            {"role": "developer", "content": FINAL_TURN},
        ])
        compacted = next(event["data"] for event in events if event["event"] == "context.compacted")
        calls = [event["data"] for event in events if event["event"] == "model.finished"]
        self.assertEqual(calls[0]["service_tier"], "priority")
        self.assertNotIn("service_tier", calls[1])
        self.assertEqual(compacted["service_tier"], "flex")
        self.assertEqual(compacted["usage"], USAGE)
        self.assertEqual(calls[0]["usage"], USAGE)
        self.assertEqual(compacted["window"], {
            "checkpoint": {"protocol": "openai", "items": [checkpoint]},
            "messages": [message_record(UserMessage(reminder["content"], kind="compaction_resume"))],
        })

    def test_cli_accounts_for_failed_compaction_only_with_valid_usage(self):
        # 27 ordinary input tokens, 4 cache hits and 7 output tokens cost $0.0001244.
        priced = {**USAGE, "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 0}}
        for window, usage, tier, reason in (
            (None, priced, "default", "invalid_window"),
            ([{"type": "compaction", "encrypted_content": ""}], priced, "priority", "missing_compaction_item"),
            ([{"type": "compaction", "encrypted_content": True}], priced, "default", "missing_compaction_item"),
            ([{"value": float("inf")}], priced, "default", "invalid_window"),
            ([], priced, float("nan"), "invalid_window"),
            ([], {"total_tokens": False}, None, None),
            ([], None, None, None),
        ):
            with self.subTest(window=window, usage=usage, tier=tier), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8", newline="\n")
                first = terminal([CALL])
                first["response"]["usage"] = priced
                _, requests, client = self.create_session(
                    sse(first), compacted=json.dumps({"output": window, "usage": usage, "service_tier": tier}),
                )
                stdout = io.StringIO()
                with (
                    patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=True),
                    patch.object(cli, "load_dotenv"), patch("openai.OpenAI", return_value=client),
                    patch("wippen.core.events.datetime") as clock,
                    redirect_stdout(stdout), redirect_stderr(io.StringIO()),
                ):
                    clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
                    code = cli_main(["--provider", "openai", "--workdir", str(root), "--log-dir", str(root / "logs"),
                                     "--compact-after-turn", "1", "Read scores.csv."])
                result = json.loads(stdout.getvalue())
                rows = [json.loads(line) for line in Path(result["event_log"]).read_text().splitlines()]
                event, = [row["data"] for row in rows if row["event"] == "context.compacted"]
                self.assertEqual((code, result["stop_reason"], len(requests)), (1, "compaction_error", 1))
                self.assertEqual((event["status"], event["stop_reason"]), ("compaction_error", reason))
                self.assertEqual(event["usage"], usage if reason else None)
                self.assertEqual(event["tokens"], USAGE["total_tokens"] if reason else None)
                self.assertNotIn("window", event)
                expected_tier = tier if isinstance(tier, str) else "unknown" if reason else None
                self.assertEqual(event.get("service_tier"), expected_tier)
                cost = event["cost"]
                if expected_tier == "default":
                    self.assertEqual(cost["total_usd"], "0.0001244")
                    self.assertEqual(result["cost"]["total_usd"], "0.0002488")
                else:
                    self.assertEqual(cost["status"], "unknown")
                    self.assertEqual(result["cost"]["status"], "partial")
                self.assertEqual(result["cost"], rows[-1]["data"]["cost"])
                self.assertEqual(result["cost"]["breakdown"]["compaction"], cost)
                total = USAGE["total_tokens"] + (event["tokens"] or 0)
                self.assertEqual((result["tokens"], rows[-1]["data"]["tokens"]), (total, total))
