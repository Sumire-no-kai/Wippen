"""Native compaction and cold replay with two different archived images."""

import json
import unittest
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import anthropic
import httpx2
from openai import OpenAI

import test_openai_responses as responses
from test_manual_compaction import COMPACTION_USAGE, SIGNED
from test_repl import events_of, sse
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.file_tools import read_file_tool
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.core.attachments import ImageBlock, TextBlock
from wippen.core.context import ContextLimits, ContextPolicy
from wippen.core.events import EventLog
from wippen.core.loop import run
from wippen.core.messages import AssistantMessage, NativeContent, ToolCall, ToolResult, UserMessage
from wippen.core.messages import content_fields, message_record, result_record
from wippen.providers.openai_responses import ResponsesSession
from wippen.core.sessions import restore


USER_IMAGE = ImageBlock(b"older user image", "image/png")
TOOL_IMAGE = ImageBlock(b"recent tool image", "image/png")
SIGNED_THOUGHT = {"type": "thinking", "thinking": "Inspect the other image.", "signature": "original-signature"}
TOOL_USE = {"type": "tool_use", "id": "call_read", "name": "read_file", "input": {"path": "scores.csv"}}


class MediaCompactionTests(unittest.TestCase):
    def seed_completed_batch(self, directory, protocol):
        # Task 19 will supply actual MCP images. Start at the already logged
        # tool boundary so both provider paths exercise the same resumed data.
        user = UserMessage.from_blocks((TextBlock("Compare."), USER_IMAGE))
        native = (SIGNED_THOUGHT, TOOL_USE) if protocol == "anthropic" else (responses.REASONING, responses.CALL)
        call = ToolCall("call_read", "read_file", {"path": "scores.csv"})
        assistant = AssistantMessage("", (call,), NativeContent(protocol, native))
        result = ToolResult.from_blocks(call.id, (TextBlock("Result"), TOOL_IMAGE))
        with EventLog(directory) as log:
            log.append("session.started", task=user.text, **content_fields(user, log.attachments, key="task_blocks"))
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(assistant))
            log.append("tool.finished", **result_record(result, log.attachments))
            log.append("turn.finished", turn=1)
        return log.path

    def exercise(self, protocol, compact_reply):
        counts, compactions, generations = [], [], []
        wire_key = "messages" if protocol == "anthropic" else "input"

        def respond(request):
            body = json.loads(request.content)
            if request.url.path.endswith(("/count_tokens", "/input_tokens")):
                counts.append(body[wire_key])
                return httpx2.Response(200, json={"object": "response.input_tokens", "input_tokens": 300})
            if request.url.path.endswith("/compact") or body.get("compaction"):
                compactions.append(body[wire_key])
                return compact_reply
            generations.append(body[wire_key])
            if protocol == "anthropic":
                return sse("end_turn", text="Done.")
            return responses.sse(responses.terminal([responses.ANSWER]))

        if protocol == "anthropic":
            client_type, session_type = anthropic.Anthropic, AnthropicSession
            base_url = "https://fixture.invalid"
        else:
            client_type, session_type = OpenAI, ResponsesSession
            base_url = "https://fixture.invalid/v1"
        with TemporaryDirectory() as temp, client_type(
            base_url=base_url,
            api_key="fixture", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)),
        ) as client:
            root = Path(temp)
            path = self.seed_completed_batch(root, protocol)
            previous = restore(path, {})
            session = session_type(client, "fixture", "Stable instructions")
            with EventLog.reopen(path, previous.session_id, previous.sequence, previous.read_size) as log:
                result = run(
                    session, log, root, conversation=previous.conversation, first_turn=previous.last_turn + 1,
                    context_limits=ContextLimits(100_000), context_policy=ContextPolicy(compact_at=250),
                    max_turns=None, token_budget=None, on_text=lambda _: None,
                    registry=ToolRegistry((read_file_tool(root),)),
                )
                log.append("session.finished", stop_reason=result.stop_reason, answer=result.answer, tokens=result.tokens)

            compacted, = [r["data"] for r in events_of(path) if r["event"] == "context.compacted"]
            self.assertEqual(compacted["trigger"], "automatic")
            self.assertFalse(compacted.get("media_replacements"))
            restored = restore(path, {})
            self.assertEqual(restored.conversation, result.conversation)
            later = restored.conversation.append(UserMessage("Next."))
            session_type(client, "fixture", "Stable instructions").prepare(later, allow_tools=True).count_input()
            for block in (USER_IMAGE, TOOL_IMAGE):
                blob = path.with_suffix(".attachments") / "sha256" / sha256(block.data).hexdigest()
                self.assertEqual(blob.read_bytes(), block.data)
        return compacted, counts, compactions, generations

    def test_anthropic_retains_signed_summary_thinking_and_tool_image(self):
        reply = httpx2.Response(200, json={
            "id": "compact", "model": "fixture", "role": "assistant", "type": "message",
            "content": [SIGNED], "stop_reason": "compaction", "usage": COMPACTION_USAGE,
        })
        compacted, counts, compactions, generations = self.exercise("anthropic", reply)
        before, after, resumed = counts
        summary_input, = compactions
        sent, = generations
        self.assertEqual(compacted["status"], "ok")
        self.assertEqual(compacted["window"]["checkpoint"], {"protocol": "anthropic", "items": [SIGNED]})
        self.assertEqual(summary_input, before[:1])
        self.assertEqual(summary_input[0]["content"][1]["source"]["data"], b64encode(USER_IMAGE.data).decode())
        self.assertEqual(before[1]["content"], [SIGNED_THOUGHT, TOOL_USE])
        tool_result, = before[2]["content"]
        self.assertEqual(tool_result["content"][1]["source"]["data"], b64encode(TOOL_IMAGE.data).decode())
        self.assertEqual(after[:3], [{"role": "assistant", "content": [SIGNED]}, *before[1:]])
        self.assertEqual(after, sent)
        self.assertEqual(resumed, [
            *sent, {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
            {"role": "user", "content": "Next."},
        ])
        self.assertNotIn("[Image omitted from this context.]", json.dumps(after))

    def test_responses_replays_all_returned_items_including_the_original_image(self):
        retained = {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Compare."},
            {"type": "input_image", "detail": "auto", "image_url": "data:image/png;base64," + b64encode(USER_IMAGE.data).decode()},
        ]}
        checkpoint = {"type": "compaction", "id": "cmp", "encrypted_content": "opaque-checkpoint"}
        window = [retained, checkpoint]
        reply = httpx2.Response(200, json={
            "object": "response.compaction", "output": window, "usage": responses.USAGE,
        })
        compacted, counts, compactions, generations = self.exercise("openai", reply)
        before, after, resumed = counts
        self.assertEqual(compacted["status"], "ok")
        self.assertEqual(before[0]["content"], retained["content"])
        self.assertEqual(before[-1]["output"][1]["image_url"], "data:image/png;base64," + b64encode(TOOL_IMAGE.data).decode())
        self.assertEqual(compactions, [before])
        self.assertEqual(compacted["window"]["checkpoint"], {"protocol": "openai", "items": window})
        reminded = [*window, {"role": "user", "content": "Continue the latest request:\nCompare."}]
        self.assertEqual(after, reminded)
        self.assertEqual(generations, [reminded])
        self.assertEqual(resumed, [*reminded, responses.ANSWER, {"role": "user", "content": "Next."}])

    def test_failed_compaction_preserves_original_window_for_resume(self):
        for protocol in ("anthropic", "openai"):
            with self.subTest(protocol=protocol):
                reply = httpx2.Response(503, headers={"Retry-After": "121"}, json={"error": {"message": "Unavailable"}})
                compacted, counts, compactions, generations = self.exercise(protocol, reply)
                self.assertEqual(compacted["status"], "compaction_error")
                self.assertNotIn("window", compacted)
                self.assertEqual(len(compactions), 1)
                self.assertEqual(generations, [])
                before, resumed = counts
                self.assertEqual(resumed, [*before, {"role": "user", "content": "Next."}])
