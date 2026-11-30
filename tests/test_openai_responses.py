import json
import unittest

import httpx2
from openai import OpenAI

from wippen.loop import FINAL_TURN, ModelError, ToolResult
from wippen.openai_responses import ResponsesSession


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


def terminal(output, status="completed", detail=None):
    return {
        "type": f"response.{status}", "sequence_number": 1,
        "response": {
            "id": "resp_test", "object": "response", "created_at": 0, "model": "gpt-6.2-sol",
            "status": status, "output": output, "usage": USAGE,
            "incomplete_details": {"reason": detail} if detail else None,
        },
    }


def reply(session, results, *, allow_tools, on_output, on_text):
    prepared = session.prepare(results, allow_tools=allow_tools)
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
                return httpx2.Response(200, json=compacted)
            self.assertEqual(str(request.url), "http://tapedeck.test/v1/responses")
            sent = json.loads(request.content)
            self.assertEqual(counts[-1], {key: sent[key] for key in counts[-1]})
            requests.append(sent)
            return next(queue)

        client = OpenAI(
            api_key="test-key", base_url="http://tapedeck.test/v1", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
        )
        self.addCleanup(client.close)
        return ResponsesSession(client, "gpt-6.2-sol", "Stable instructions", "Read scores.csv."), requests

    def test_replays_reasoning_tool_output_and_last_turn_without_server_state(self):
        session, requests = self.create_session(
            sse({"type": "response.output_item.added", "item": CALL, "output_index": 1, "sequence_number": 0},
                terminal([REASONING, CALL])),
            sse({"type": "response.output_text.delta", "delta": "78.75",
                 "item_id": "msg_test", "output_index": 0, "content_index": 0, "sequence_number": 0},
                terminal([ANSWER])),
        )
        observed = []
        first = reply(session, [], allow_tools=True, on_output=lambda: observed.append("tool"), on_text=self.fail)
        self.assertEqual(observed, ["tool"])
        self.assertEqual(first.calls[0].id, "call_read")
        self.assertEqual(first.calls[0].arguments, {"path": "scores.csv"})
        self.assertEqual(first.stop_reason, "tool_use")
        self.assertEqual((first.tokens, first.usage), (38, USAGE))

        last = reply(
            session, [ToolResult("call_read", "name,score\na,78.75\n")],
            allow_tools=False, on_output=lambda: None, on_text=observed.append,
        )
        self.assertEqual((last.stop_reason, last.text, observed[-1]), ("end_turn", "78.75", "78.75"))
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
        session, _ = self.create_session(sse(terminal([CALL], "incomplete", "max_output_tokens")))
        result = reply(session, [], allow_tools=True, on_output=lambda: None, on_text=self.fail)
        self.assertEqual(
            (result.stop_reason, result.provider_stop_reason, result.provider_detail, result.usage),
            ("max_tokens", "incomplete", "max_output_tokens", USAGE),
        )

    def test_stream_with_tool_item_but_no_terminal_response_is_unusable(self):
        session, _ = self.create_session(sse({
            "type": "response.output_item.added", "item": CALL, "output_index": 0, "sequence_number": 0,
        }))
        with self.assertRaisesRegex(ModelError, "terminal response"):
            reply(session, [], allow_tools=True, on_output=lambda: None, on_text=self.fail)

    def test_completed_response_cannot_dispatch_an_incomplete_function_call(self):
        session, _ = self.create_session(sse(terminal([{**CALL, "status": "incomplete"}])))
        result = reply(session, [], allow_tools=True, on_output=lambda: None, on_text=self.fail)
        self.assertEqual(
            (result.stop_reason, result.provider_detail, result.calls, result.usage),
            ("error", "invalid_function_calls", (), USAGE),
        )

    def test_native_compaction_preserves_the_returned_window_and_appends_final_reminder(self):
        retained = {
            "type": "message", "id": "msg_retained", "role": "user",
            "content": [{"type": "input_text", "text": "Read scores.csv."}],
        }
        checkpoint = {"type": "compaction", "id": "cmp_test", "encrypted_content": "opaque"}
        session, requests = self.create_session(
            sse(terminal([REASONING, CALL])), sse(terminal([ANSWER])),
            compacted={"id": "compact_test", "created_at": 0, "object": "response.compaction",
                       "output": [retained, checkpoint], "usage": USAGE},
        )
        reply(session, [], allow_tools=True, on_output=lambda: None, on_text=self.fail)
        compacted = session.prepare([ToolResult("call_read", "file")], allow_tools=False).compact()
        self.assertEqual(compacted.replacement, [retained, checkpoint])
        compacted.prepared.count_input()
        answer = compacted.prepared.send(lambda: None, self.fail)
        self.assertEqual(answer.text, "78.75")
        self.assertEqual(requests[-1]["input"], [retained, checkpoint, {"role": "developer", "content": FINAL_TURN}])
