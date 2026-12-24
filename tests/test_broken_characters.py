"""Half a character, as a model or a file name can contain, must not stop a session."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_chat_completions
import test_gemini_interactions
import test_openai_responses
from catalog_fixture import cli_main
from test_resume import STARTED
from wippen import cli
from wippen.core.attachments import TextBlock
from wippen.core.events import EventLog
from wippen.core.messages import AssistantMessage, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, message_record
from wippen.core.saved_outputs import SavedOutput
from wippen.core.sessions import ResumeError, _message, restore

HALF, SPLIT = "a\ud83d", "\ud83d\ude00"


class BrokenCharacterTests(unittest.TestCase):
    def chat(self):
        case, module = test_chat_completions.ChatCompletionsTests(), test_chat_completions
        half = module.chunk({"content": HALF}), module.chunk({"content": SPLIT[1]})
        function = {"index": 0, "id": "read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": HALF})}}
        call = module.stream(*half, module.chunk({"tool_calls": [function]}), module.chunk(finish="tool_calls"), module.chunk(usage=module.USAGE))
        _, output, _, requests, _ = case.run_cli(call, module.stream(module.chunk({"content": "78.75"}), module.chunk(finish="stop")))
        return output, requests

    def gemini(self):
        case, module = test_gemini_interactions.GeminiInteractionsTests(), test_gemini_interactions
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.responses[:] = module.stream(
            module.start(0, "function_call", id="read", name="read_file", arguments={}),
            module.delta(0, "arguments_delta", arguments=json.dumps({"path": HALF})), module.stop(0), module.completed("requires_action"),
        ), module.answer("78.75")
        _, raw = case.run_cli("Read the score.")
        return json.loads(raw), case.requests

    def openai(self):
        case, module = test_openai_responses.OpenAIResponsesTests(), test_openai_responses
        self.addCleanup(case.doCleanups)
        call = module.CALL | {"arguments": json.dumps({"path": HALF})}
        _, requests, client = case.create_session(*(module.sse(module.terminal([item])) for item in (call, module.ANSWER)))
        stdout = io.StringIO()
        with (
            TemporaryDirectory() as root, patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}, clear=True),
            patch.object(cli, "load_dotenv"), patch("openai.OpenAI", return_value=client),
            redirect_stdout(stdout), redirect_stderr(io.StringIO()),
        ):
            cli_main(["--provider", "openai", "--workdir", root, "--log-dir", root + "/logs", "Read the score."])
        return json.loads(stdout.getvalue()), requests

    def test_a_run_continues_after_half_a_character(self):
        # Anthropic's SDK refuses such tool arguments itself, so they never reach the history.
        for protocol in (self.chat, self.gemini, self.openai):
            with self.subTest(protocol.__name__):
                output, requests = protocol()
                self.assertEqual((output["answer"], len(requests)), ("78.75", 2))

    def test_messages_hold_only_text_that_a_request_can_carry(self):
        items = ({"type": "text", "text": SPLIT, "parts": [HALF, 1, None]},)
        blocks = TextBlock(HALF), TextBlock(SPLIT)
        for message, expected in (
            (UserMessage(HALF + "b"), "a\ufffdb"), (UserMessage(SPLIT), "😀"), (UserMessage("\ude00\ud83d"), "\ufffd\ufffd"),
            (UserMessage.from_blocks(blocks), "a\ufffd😀"), (ToolMessage((ToolResult("read", HALF),)), "a\ufffd"),
            (AssistantMessage(HALF, (ToolCall("read", "read_file", {"path": [SPLIT]}),), NativeContent("anthropic", items)), "a\ufffd"),
        ):
            with self.subTest(ascii(expected)):
                record = message_record(message)
                json.dumps(record, ensure_ascii=False).encode()
                self.assertEqual(record["results"][0]["text"] if "results" in record else record["text"], expected)
        self.assertEqual(message.calls[0].arguments, {"path": ["😀"]})
        self.assertEqual(message.native.items, ({"type": "text", "text": "😀", "parts": ["a\ufffd", 1, None]},))

    def test_adjacent_text_parts_keep_a_split_character(self):
        blocks = TextBlock(HALF), TextBlock(SPLIT[1])
        self.assertEqual(UserMessage.from_blocks(blocks).text, "a😀")
        self.assertEqual(ToolResult.from_blocks("read", blocks).text, "a😀")

    def test_legacy_call_ids_still_match_their_results_and_start_markers(self):
        for finished in (True, False):
            with self.subTest(finished=finished), TemporaryDirectory() as root:
                with EventLog(Path(root)) as log:
                    log.append("session.started", task="Read", **STARTED)
                    log.append("turn.started", turn=1, allow_tools=True)
                    call = {"id": HALF, "name": "read_file", "arguments": {"path": "example"}}
                    log.append("model.finished", message={"role": "assistant", "text": "", "calls": [call], "native": None})
                    log.append("tool.started", call_id=HALF)
                    if finished:
                        log.append("tool.finished", call_id=HALF, text="saved", is_error=False)
                        log.append("turn.finished", turn=1)
                messages = restore(log.path, STARTED).conversation.messages
                result, = messages[-1].results
                self.assertEqual(result.call_id, messages[-2].calls[0].id)
                if finished:
                    self.assertEqual(result.text, "saved")
                else:
                    self.assertIn("may or may not have run", result.text)

    def test_legacy_output_mask_still_targets_the_repaired_id(self):
        with TemporaryDirectory() as root:
            with EventLog(Path(root)) as log:
                log.append("session.started", task="Read", **STARTED)
                log.append("turn.started", turn=1, allow_tools=True)
                call = {"id": HALF, "name": "read_file", "arguments": {"path": "example"}}
                log.append("model.finished", message={"role": "assistant", "text": "", "calls": [call], "native": None})
                saved = SavedOutput("0" * 32, 4000, "0" * 64, False)
                log.append("tool.finished", call_id=HALF, text="x" * 4000, is_error=False, saved_output=vars(saved))
                log.append("turn.finished", turn=1)
                log.append("turn.started", turn=2, allow_tools=True)
                log.append("context.outputs_masked", masks=[{
                    "message_index": 2, "result_index": 0, "call_id": HALF, "text": "summary",
                }])
            batch = restore(log.path, STARTED).conversation.messages[-1]
            self.assertEqual(batch.results[0].text, "summary")

    def test_repair_cannot_assign_two_distinct_results_to_the_same_id(self):
        calls = [{"id": key, "name": "read_file", "arguments": {}} for key in (HALF, "a\ufffd")]
        with self.assertRaisesRegex(ResumeError, "distinct"):
            _message({"role": "assistant", "text": "", "calls": calls, "native": None})

    def test_a_session_that_already_holds_half_a_character_can_be_resumed(self):
        call = {"id": "read", "name": "read_file", "arguments": {"path": HALF}}
        saved = {"role": "assistant", "text": SPLIT, "calls": [call], "native": {"protocol": "gemini", "items": [{"text": HALF}]}}
        message = _message(json.loads(json.dumps(saved)))
        self.assertEqual((message.text, message.calls[0].arguments), ("😀", {"path": "a\ufffd"}))
        self.assertEqual(message.native.items, ({"text": "a\ufffd"},))


if __name__ == "__main__":
    unittest.main()
