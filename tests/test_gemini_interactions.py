"""Offline Interactions wire fixtures based on https://aistudio.google.com/docs/streaming (2026-12-01)."""

import io
import json
import os
import unittest
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx2

from catalog_fixture import cli_main
from stream_fixture import cut
from wippen import cli
from wippen.core.attachments import ImageBlock, PdfBlock, TextBlock
from wippen.core.events import EventLog
from wippen.core.sessions import restore
from wippen.providers.gemini_interactions import GeminiSession
from wippen.core.messages import FINAL_TURN, AssistantMessage, ContextWindowError, Conversation, MediaRejected, ModelError, NativeContent
from wippen.core.messages import ToolMessage, ToolResult, UserMessage, content_fields, message_record, result_record
from wippen.tools.file_tools import READ_FILE_DEFINITION


MODEL = "gemini-3.8-flash"
BASE_URL = "https://gateway.test/v1beta/"
SIGNATURE = "AAH+/42="
USAGE = {"total_input_tokens": 31, "total_output_tokens": 5, "total_thought_tokens": 4, "total_tokens": 40}
CLIENT = httpx2.Client


def event(event_type, **fields):
    return {"event_type": event_type, **fields}


def start(index, kind, **fields):
    return event("step.start", index=index, step={"type": kind, **fields})


def delta(index, kind, **fields):
    return event("step.delta", index=index, delta={"type": kind, **fields})


def stop(index):
    return event("step.stop", index=index)


def completed(status, usage=USAGE):
    interaction = {"id": "server-only-id", "object": "interaction", "model": MODEL, "status": status,
                   "service_tier": "standard"}
    if usage is not None:
        interaction["usage"] = usage
    return event("interaction.completed", interaction=interaction)


def stream(*events):
    events = (event("interaction.created", interaction={"id": "server-only-id", "status": "in_progress"}), *events)
    body = "".join(f"event: {row['event_type']}\ndata: {json.dumps(row)}\n\n" for row in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body + "event: done\ndata: [DONE]\n\n")


def file_calls(usage=USAGE):
    return stream(
        start(0, "thought"),
        delta(0, "thought_summary", content={"type": "text", "text": "Compare both files."}),
        delta(0, "thought_signature", signature=SIGNATURE), stop(0),
        start(1, "function_call", id="read-a", name="read_file", arguments={}),
        delta(1, "arguments_delta", arguments='{"path":"sco'),
        delta(1, "arguments_delta", arguments='res.csv"}'), stop(1),
        start(2, "function_call", id="read-b", name="unknown_tool", arguments={}),
        delta(2, "arguments_delta", arguments='{"path":"missing.csv"}'), stop(2),
        completed("requires_action", usage),
    )


def answer(*chunks):
    return stream(start(0, "model_output"), *(delta(0, "text", text=chunk) for chunk in chunks),
                  stop(0), completed("completed"))


class GeminiInteractionsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "scores.csv").write_text("score\n78.75\n", encoding="utf-8")
        self.requests = []
        self.responses = []

    def handle(self, request):
        self.assertEqual((request.method, str(request.url)), ("POST", BASE_URL + "interactions"))
        body = json.loads(request.content)
        self.requests.append(body)
        call_names = {}
        for step in body["input"]:
            if step["type"] == "function_call":
                call_names[step["id"]] = step["name"]
            elif step["type"] == "function_result":
                name = step.get("name")
                if not name:
                    return httpx2.Response(400, json={"error": {"code": "invalid_request",
                                           "message": "function_response.name: Name cannot be empty"}})
                self.assertEqual(name, call_names.pop(step["call_id"]))
        return self.responses.pop(0)

    def test_cli_accepts_compaction_flags_and_uses_the_catalog_output_allowance(self):
        self.responses.append(answer("Done."))
        code, raw = self.run_cli("--compact-at", "100000", "--compact-after-turn", "1", "Check the fixture.")
        self.assertEqual((code, json.loads(raw)["answer"]), (0, "Done."))
        self.assertEqual(self.requests[0]["generation_config"]["max_output_tokens"], 65_536)

    def test_leaderboard_effort_is_sent_and_recorded(self):
        for model, effort in (
            ("gemini-4-carbon", "high"), ("gemini-4-hydrogen", "high"),
            ("gemini-4-argon", "high"), ("gemini-4-neon", "xhigh"),
        ):
            with self.subTest(model=model):
                self.responses.append(answer("Done."))
                code, raw = self.run_cli(
                    "--model", model, "--context-window", "128000", "--reasoning-effort", effort, "Check the fixture.",
                )
                self.assertEqual(code, 0)
                self.assertEqual(self.requests[-1]["generation_config"]["thinking_level"], effort)
                event_log = Path(json.loads(raw)["event_log"])
                first = json.loads(event_log.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(first["data"]["request_options"]["generation_config"], {"thinking_level": effort})

    def test_cli_rejects_an_unverified_gemini_effort_before_sending(self):
        with self.assertRaises(SystemExit) as failure:
            self.run_cli("--model", "gemini-4-carbon", "--reasoning-effort", "xhigh", "Check the fixture.")
        self.assertEqual(failure.exception.code, 2)
        self.assertEqual(self.requests, [])

    def test_transient_stream_error_retries_and_handoff_omits_final_turn_note(self):
        self.responses.extend([
            stream(event("error", error={"code": "resource_exhausted"})),
            answer("Done."),
        ])
        with patch("wippen.core.retries.sleep") as wait:
            code, raw = self.run_cli("Check the fixture.")
        self.assertEqual((code, json.loads(raw)["answer"]), (0, "Done."))
        self.assertEqual(self.requests[0], self.requests[1])
        wait.assert_called_once()
        self.assertTrue(1.0 <= wait.call_args.args[0] <= 1.25)

        self.responses.append(answer("Summary."))
        with CLIENT(base_url=BASE_URL, transport=httpx2.MockTransport(self.handle)) as client:
            session = GeminiSession(client, MODEL, "Stable instructions.", 512, tools=(READ_FILE_DEFINITION,))
            session.prepare_handoff(Conversation.start("Summarize it.")).send(lambda: None, lambda _: None)
        sent = self.requests[-1]
        self.assertEqual(sent["generation_config"]["tool_choice"], "none")
        self.assertEqual(len(sent["input"]), 1)

    def test_interrupted_thought_or_call_recovers_once_but_shown_text_does_not(self):
        thought = (start(0, "thought"), delta(0, "thought_signature", signature=SIGNATURE), stop(0))
        call = (*thought, start(1, "function_call", id="read-a", name="read_file", arguments={}))
        text = (*thought, start(1, "model_output"), delta(1, "text", text="Do"))
        error = event("error", error={"code": "unavailable"})
        for label, interrupted, expected in (
            ("ended thought", stream(*thought), 2), ("dropped thought", cut(stream(*thought)), 2),
            ("dropped call", cut(stream(*call)), 2), ("failed call", stream(*call, error), 2),
            ("dropped text", cut(stream(*text)), 1), ("failed text", stream(*text, error), 1),
        ):
            with self.subTest(label), patch("wippen.core.retries.sleep"):
                self.requests.clear()
                self.responses[:] = [interrupted, answer("Done.")]
                _, raw = self.run_cli("Check the fixture.")
                self.assertEqual((json.loads(raw)["stop_reason"], len(self.requests)),
                                 ("end_turn" if expected == 2 else "error", expected))

    def run_cli(self, *args):
        def local_client(**options):
            self.assertEqual(options["headers"]["x-goog-api-key"], "local-test-key")
            return CLIENT(**{**options, "transport": httpx2.MockTransport(self.handle)})

        out = io.StringIO()
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "local-test-key", "XDG_CONFIG_HOME": str(self.root)}, clear=True),
            patch.object(cli, "load_dotenv"), patch.object(httpx2, "Client", side_effect=local_client),
            redirect_stdout(out), redirect_stderr(io.StringIO()),
        ):
            code = cli_main(["--provider", "gemini", "--base-url", BASE_URL, "--workdir", str(self.root),
                             "--log-dir", str(self.root / "logs"), "--max-turns", "2", *args])
        return code, out.getvalue()

    def send(self, response, conversation=None):
        self.responses.append(response)
        with CLIENT(base_url=BASE_URL, transport=httpx2.MockTransport(self.handle)) as client:
            session = GeminiSession(client, MODEL, "Stable instructions.", 512, tools=(READ_FILE_DEFINITION,))
            prepared = session.prepare(conversation or Conversation.start("Inspect."), allow_tools=True)
            self.assertIsNone(prepared.count_input)
            self.assertIsNone(prepared.compact)
            return prepared.send(lambda: None, lambda _: None)

    def test_user_and_tool_media_survive_a_stateless_exchange_and_cold_replay(self):
        requests = []
        replies = [file_calls(), answer("fine"), answer("fine")]

        def handler(request):
            requests.append(json.loads(request.content))
            return replies.pop(0)

        image = ImageBlock(b"fixture png", "image/png")
        pdf = PdfBlock(b"fixture pdf")
        text = TextBlock("between")
        image_wire = {"type": "image", "mime_type": "image/png", "data": b64encode(image.data).decode()}
        pdf_wire = {"type": "document", "mime_type": "application/pdf", "data": b64encode(pdf.data).decode()}
        user = UserMessage.from_blocks((image, text, pdf))
        original = Conversation.start(user)
        base = "https://generativelanguage.googleapis.com/v1beta/"
        with CLIENT(base_url=base, transport=httpx2.MockTransport(handler)) as client:
            session = GeminiSession(client, MODEL, "Stable instructions", tools=(READ_FILE_DEFINITION,))
            first = session.prepare(original, allow_tools=True).send(lambda: None, lambda _: None)
            results = (
                ToolResult.from_blocks(first.message.calls[0].id, (pdf, text, image), True),
                ToolResult(first.message.calls[1].id, "plain text"),
            )
            continued = original.append(first.message).append(ToolMessage(results))
            session.prepare(continued, allow_tools=False).send(lambda: None, lambda _: None)
            with EventLog(self.root) as log:
                log.append("session.started", task=user.text, **content_fields(user, log.attachments, key="task_blocks"))
                log.append("turn.started", turn=1, allow_tools=True)
                log.append("model.finished", message=message_record(first.message))
                for result in results:
                    log.append("tool.finished", **result_record(result, log.attachments))
                log.append("turn.finished", turn=1)
            restored = restore(log.path, {})
            session.prepare(restored.conversation, allow_tools=False).send(lambda: None, lambda _: None)

            with self.assertRaisesRegex(ModelError, "image/gif"):
                session.validate_input(UserMessage.from_blocks((ImageBlock(b"gif", "image/gif"),)))
            unsupported = ToolResult.from_blocks("test", (ImageBlock(b"heic", "image/heic"),))
            fallback = session.normalize_tool_result(unsupported)
            self.assertTrue(fallback.is_error)
            self.assertIn("image/heic", fallback.text)

        first, following, replay = requests
        self.assertEqual(first["input"], [{"type": "user_input", "content": [
            image_wire, {"type": "text", "text": "between"}, pdf_wire,
        ]}])
        self.assertEqual(following["input"][:len(first["input"])], first["input"])
        self.assertFalse(following["store"])
        self.assertNotIn("previous_interaction_id", following)
        self.assertEqual(following["tools"], first["tools"])
        self.assertEqual(following["input"][-3:-1], [
            {"type": "function_result", "name": "read_file", "call_id": "read-a", "is_error": True,
             "result": [pdf_wire, {"type": "text", "text": "between"}, image_wire]},
            {"type": "function_result", "name": "unknown_tool", "call_id": "read-b",
             "result": "plain text", "is_error": False},
        ])
        self.assertEqual(replay, following)

    def test_official_flash_rejects_image_payload_above_conservative_inline_budget(self):
        endpoint = "https://generativelanguage.googleapis.com/v1beta"
        # Exactly 15,000,000 raw bytes use 20 MB of base64; a single extra
        # source byte requires a further four encoded bytes.
        image = ImageBlock(b"x" * 15_000_000, "image/png")
        larger = ImageBlock(image.data + b"x", image.media_type)
        with CLIENT(base_url=endpoint, transport=httpx2.MockTransport(lambda _: self.fail("Unexpected request"))) as client:
            model = GeminiSession(client, MODEL, "fixture")
            model.validate_input(UserMessage.from_blocks((image,)))
            with self.assertRaisesRegex(ModelError, "inline size limit"):
                model.validate_input(UserMessage.from_blocks((larger,)))

    def test_unattributed_media_errors_do_not_select_a_part_for_withdrawal(self):
        image = ImageBlock(b"fixture", "image/png")
        conv = Conversation.start(UserMessage.from_blocks((image, image)))
        for status in (400, 503):
            with self.subTest(status=status):
                response = httpx2.Response(status, json={"error": {
                    "code": "invalid_request", "message": "Unsupported image MIME type: private fixture",
                }})
                with self.assertRaises(ModelError) as caught:
                    self.send(response, conv)
                self.assertNotIsInstance(caught.exception, MediaRejected)
                self.assertNotIn("private fixture", str(caught.exception))
                self.assertEqual(conv.messages[0].content_blocks, (image, image))

    def test_parallel_tool_results_signatures_and_resumed_prefix(self):
        self.responses.extend([file_calls(), answer("78", ".75"), answer("Yes.")])
        code, raw = self.run_cli("Compare the scores.")
        result = json.loads(raw)
        self.assertEqual((code, result["answer"], result["tokens"], result["stop_reason"]), (0, "78.75", 80, "max_turns"))
        path = Path(result["event_log"])
        original_log = path.read_text(encoding="utf-8")
        self.assertNotIn("local-test-key", original_log)
        rows = [json.loads(line) for line in original_log.splitlines()]
        first, last = self.requests
        self.assertEqual((first["model"], first["stream"]), (MODEL, True))
        self.assertEqual(first["tools"], last["tools"])
        self.assertEqual(first["system_instruction"], last["system_instruction"])
        self.assertEqual(last["generation_config"]["tool_choice"], "none")
        names = [tool["name"] for tool in first["tools"]]
        self.assertIn("read_file", names)
        self.assertEqual(names, sorted(names))

        thought = {"type": "thought", "signature": SIGNATURE,
                   "summary": [{"type": "text", "text": "Compare both files."}]}
        calls = [{"type": "function_call", "id": call_id, "name": tool, "arguments": {"path": path}}
                 for call_id, tool, path in [("read-a", "read_file", "scores.csv"),
                                             ("read-b", "unknown_tool", "missing.csv")]]
        reports = [row["data"] for row in rows if row["event"] == "model.finished"]
        self.assertEqual((reports[0]["stop_reason"], reports[0]["normalized_stop_reason"]), ("requires_action", "tool_use"))
        self.assertEqual(reports[0]["message"]["native"], {"protocol": "gemini", "items": [thought, *calls]})
        self.assertEqual([report["usage"] for report in reports], [USAGE, USAGE])
        self.assertEqual([report["service_tier"] for report in reports], ["standard", "standard"])
        prefix = [*first["input"], thought, *calls]
        self.assertEqual(last["input"][:len(prefix)], prefix)
        outputs = last["input"][len(prefix):-1]
        self.assertEqual([out["type"] for out in outputs], ["function_result", "function_result"])
        self.assertEqual([(out["call_id"], out["name"]) for out in outputs],
                         [("read-a", "read_file"), ("read-b", "unknown_tool")])
        self.assertIn("78.75", outputs[0]["result"])
        self.assertTrue(outputs[1]["is_error"])
        self.assertEqual(last["input"][-1], {"type": "user_input", "content": [{"type": "text", "text": FINAL_TURN}]})

        # Resume via the CLI in a fresh client. The next wire request must
        # include the prior closing note, the answer, and the new user input.
        with patch("wippen.repl.session.PromptSession.prompt", side_effect=["Confirm.", "/exit"]):
            self.assertEqual(self.run_cli("--continue")[0], 0)
        self.assertEqual(len(self.requests), 3)
        resumed = self.requests[-1]
        self.assertEqual(resumed["tools"], first["tools"])
        # Dict equality alone would miss a reordered key in a previously sent step.
        self.assertEqual(json.dumps(resumed["input"][:len(last["input"])]), json.dumps(last["input"]))
        self.assertEqual(resumed["input"], [
            *last["input"], {"type": "model_output", "content": [{"type": "text", "text": "78.75"}]},
            {"type": "user_input", "content": [{"type": "text", "text": "Confirm."}]},
        ])
        for request in self.requests:
            self.assertIs(request["store"], False)
            self.assertNotIn("previous_interaction_id", request)
            self.assertNotIn("server-only-id", json.dumps(request))
        self.assertIn("session.resumed", path.read_text(encoding="utf-8"))

    def test_budget_or_missing_usage_stops_before_tools_run(self):
        for usage, flags, reason in [(USAGE, ["--token-budget", "40"], "token_budget"),
                                     (None, [], "usage_unavailable")]:
            with self.subTest(reason=reason):
                self.responses.append(file_calls(usage))
                _, raw = self.run_cli(*flags, "Compare the scores.")
                result = json.loads(raw)
                self.assertEqual(result["stop_reason"], reason)
                rows = [json.loads(line) for line in Path(result["event_log"]).read_text().splitlines()]
                self.assertFalse(any(row["event"] == "tool.started" for row in rows))
                skipped = [row["data"] for row in rows if row["event"] == "tool.finished"]
                self.assertEqual([(item["call_id"], item["status"]) for item in skipped],
                                 [("read-a", "skipped"), ("read-b", "skipped")])

    def test_final_turn_never_runs_a_call_even_if_the_provider_returns_one(self):
        self.responses.append(file_calls())
        _, raw = self.run_cli("--max-turns", "1", "Compare the scores.")
        result = json.loads(raw)
        self.assertEqual(result["stop_reason"], "max_turns")
        request, = self.requests
        self.assertEqual(request["generation_config"]["tool_choice"], "none")
        self.assertTrue(request["tools"])
        rows = [json.loads(line) for line in Path(result["event_log"]).read_text().splitlines()]
        self.assertFalse(any(row["event"] == "tool.started" for row in rows))
        self.assertEqual([row["data"]["call_id"] for row in rows if row["event"] == "tool.finished"],
                         ["read-a", "read-b"])

    def test_foreign_native_content_is_rejected_before_sending(self):
        conversation = Conversation.start("Hi.").append(AssistantMessage(
            "Hi.", native=NativeContent("openai", ({"type": "message"},)),
        ))
        with self.assertRaises(ModelError):
            self.send(answer("Unexpected"), conversation)
        self.assertFalse(self.requests)

    def test_unfinished_or_malformed_stream_does_not_dispatch_calls(self):
        for events in [
            [start(0, "model_output"), delta(0, "text", text="Partial"), stop(0)],
            [start(0, "function_call", id="c", name="read_file", arguments={}),
             delta(0, "arguments_delta", arguments='{"path":'), stop(0), completed("requires_action")],
            [start(0, "function_call", id="c", name="read_file", arguments={}), completed("requires_action")],
            [start(0, "function_call", id="c", name="read_file", arguments={}), stop(0),
             start(1, "function_call", id="c", name="read_file", arguments={}), stop(1), completed("requires_action")],
        ]:
            with self.subTest(events=events), self.assertRaises(ModelError):
                self.send(stream(*events))

    def test_unknown_event_is_skipped_but_unknown_native_steps_and_deltas_fail(self):
        with self.assertLogs("wippen.providers.gemini_interactions", "DEBUG") as log:
            reply = self.send(stream(event("interaction.heartbeat"),
                                     start(0, "model_output"), delta(0, "text", text="Done."),
                                     stop(0), completed("completed")))
        self.assertIn("interaction.heartbeat", log.output[0])
        self.assertEqual(reply.message.text, "Done.")
        for events in ((start(0, "unknown_step"),),
                       (start(0, "model_output"), delta(0, "unknown_delta"))):
            with self.subTest(events=events), self.assertRaises(ModelError):
                self.send(stream(*events, completed("completed")))

    def test_incomplete_tool_arguments_preserve_terminal_usage_without_execution(self):
        for status, expected in (("incomplete", "incomplete"), ("cancelled", "error")):
            with self.subTest(status=status):
                self.responses.append(stream(
                    start(0, "model_output", content=[{"type": "text", "text": "Partial "}]),
                    delta(0, "text", text="answer."),
                    start(1, "function_call", id="a", name="read_file", arguments={}),
                    delta(1, "arguments_delta", arguments='{"path":'),
                    start(2, "function_call", id="b", name="read_file", arguments={}),
                    delta(2, "arguments_delta", arguments='{"path":'), stop(2),
                    completed(status),
                ))
                code, raw = self.run_cli("Try a tool.")
                self.assertNotEqual(code, 130)
                result = json.loads(raw)
                self.assertEqual((result["stop_reason"], result["tokens"]), (expected, USAGE["total_tokens"]))
                rows = [json.loads(line) for line in Path(result["event_log"]).read_text().splitlines()]
                finished, = [row["data"] for row in rows if row["event"] == "model.finished"]
                self.assertEqual((finished["stop_reason"], finished["usage"]), (status, USAGE))
                self.assertEqual(finished["message"]["calls"], [])
                self.assertEqual(finished["message"]["native"]["items"], [
                    {"type": "model_output", "content": [{"type": "text", "text": "Partial answer."}]},
                ])
                self.assertFalse(any(row["event"] == "tool.started" for row in rows))

    def test_summary_chunks_join_and_invalid_service_tier_is_omitted(self):
        terminal = completed("completed")
        terminal["interaction"]["service_tier"] = {"invalid": True}
        reply = self.send(stream(
            start(0, "thought"), delta(0, "thought_signature", signature=SIGNATURE),
            delta(0, "thought_summary", content={"type": "text", "text": "One "}),
            delta(0, "thought_summary", content={"type": "text", "text": "summary."}), stop(0), terminal,
        ))
        self.assertEqual(reply.message.native.items[0]["summary"], [{"type": "text", "text": "One summary."}])
        self.assertEqual(reply.message.native.items[0]["signature"], SIGNATURE)
        self.assertIsNone(reply.service_tier)

    def test_context_limit_is_distinct_from_other_provider_failures(self):
        detail = "The input token count (20) exceeds the maximum number of tokens allowed (10)."
        with self.assertRaises(ContextWindowError):
            self.send(httpx2.Response(400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": detail}}))
        with self.assertRaises(ContextWindowError):
            self.send(stream(event("error", error={"code": "invalid_request", "message": detail})))
        for status, code in [(400, "INVALID_ARGUMENT"), (429, "RESOURCE_EXHAUSTED"), (503, "UNAVAILABLE")]:
            with self.subTest(status=status), self.assertRaises(ModelError) as caught:
                self.send(httpx2.Response(status, json={"error": {"code": status, "status": code, "message": "Other error."}}))
            self.assertNotIsInstance(caught.exception, ContextWindowError)

    def test_http_validation_diagnostic_keeps_only_the_provider_code(self):
        detail = "function_response.name: Name cannot be empty; echoed payload"
        with self.assertRaisesRegex(ModelError, r"HTTP 400 \(invalid_request\)") as caught:
            self.send(httpx2.Response(400, json={"error": {"code": "invalid_request", "message": detail}}))
        self.assertNotIsInstance(caught.exception, ContextWindowError)
        self.assertNotIn(detail, str(caught.exception))
