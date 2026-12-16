import io
import json
import unittest
from unittest.mock import patch

import httpx2
from openai import OpenAI
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from test_repl import MockAnthropic, events_of, settings, sse, workspace
from wippen.providers.anthropic_messages import COMPACTION_BETA
from wippen.core.loop import ModelSession
from wippen.core.manual_compaction import ManualCompaction, check_plan, plan_manual_compaction
from wippen.core.messages import (
    AssistantMessage, Conversation, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage,
)
from wippen.providers.openai_responses import ResponsesSession
from wippen.repl.session import Repl
from wippen.core.sessions import restore

SIGNED = {"type": "compaction", "content": "Summary so far.", "signature": "opaque"}
COMPACTION_USAGE = {
    "input_tokens": 0, "output_tokens": 0,
    "iterations": [{"type": "compaction", "input_tokens": 80, "output_tokens": 20}],
}


def answer(text):
    return AssistantMessage(text, (), NativeContent("anthropic", ({"type": "text", "text": text},)))


def calling(call_id):
    call = ToolCall(call_id, "read_file", {"path": "scores.csv"})
    block = {"type": "tool_use", "id": call_id, "name": "read_file", "input": {"path": "scores.csv"}}
    return AssistantMessage("", (call,), NativeContent("anthropic", (block,)))


def result(call_id):
    return ToolMessage((ToolResult(call_id, "name,score\na,78.75\n"),))


# The windows `/compact` sees, named as in task 15 of docs/stage-2-tasks.md.
WINDOWS = {
    "ends with the final answer": (UserMessage("What is the average?"), answer("78.75.")),
    "one user input with a tool call": (
        UserMessage("What is the average?"), calling("a"), result("a"), answer("78.75."),
    ),
    "several inputs with tool calls between them": (
        UserMessage("What is the average?"), calling("a"), result("a"), answer("78.75."),
        UserMessage("Now write it to summary.md."), calling("b"), result("b"), answer("Done."),
    ),
    "a window compacted once before": (
        calling("a"), result("a"),
        UserMessage("Resume the task from the summary.", kind="compaction_resume"), answer("78.75."),
        UserMessage("Now write it to summary.md."), answer("Done."),
    ),
}


class AuthorDecisionTests(unittest.TestCase):
    """Contract for the author's rule. Skipped until plan_manual_compaction is written."""

    def test_every_window_gets_a_plan_the_protocols_accept(self):
        for name, messages in WINDOWS.items():
            with self.subTest(window=name):
                try:
                    plan = plan_manual_compaction(messages)
                except NotImplementedError:
                    self.skipTest("The author-owned /compact rule is pending.")
                self.assertIsInstance(plan, ManualCompaction)
                check_plan(messages, plan)


class RuleTests(unittest.TestCase):
    """The author's rule: what it keeps, and a reminder that does not repeat or bloat."""

    def test_what_each_window_keeps(self):
        expected = {
            "ends with the final answer": 0,
            "one user input with a tool call": 1,
            "several inputs with tool calls between them": 1,
            "a window compacted once before": 2,
        }
        for name, keep in expected.items():
            with self.subTest(window=name):
                self.assertEqual(plan_manual_compaction(WINDOWS[name]).keep, keep)
        unfinished = (UserMessage("Read the scores."), calling("a"), result("a"))
        self.assertEqual(plan_manual_compaction(unfinished).keep, 2)

    def test_a_kept_request_is_not_repeated_and_answered_work_is_marked(self):
        plan = plan_manual_compaction(WINDOWS["a window compacted once before"])
        self.assertNotIn("Now write it to summary.md.", plan.reminder)
        self.assertIn("already answered", plan.reminder)
        self.assertIn("Reply to the message that follows this note.", plan.reminder)
        unfinished = plan_manual_compaction((UserMessage("Read the scores."), calling("a"), result("a")))
        self.assertIn("not finished", unfinished.reminder)
        self.assertNotIn("Reply to the message", unfinished.reminder)
        self.assertEqual(unfinished.reminder.count("Read the scores."), 1)

    def test_long_requests_are_quoted_by_their_first_line(self):
        expanded = "Summarize @notes.md\n\n" + "file text " * 1000
        plan = plan_manual_compaction((UserMessage(expanded), answer("Summary."), UserMessage("Thanks."), answer("Sure.")))
        self.assertIn("Summarize @notes.md …", plan.reminder)
        self.assertNotIn("file text", plan.reminder)
        long_line = "x" * 1000
        plan = plan_manual_compaction((UserMessage(long_line), answer("Ok.")))
        self.assertIn("x" * 300 + " …", plan.reminder)
        self.assertNotIn("x" * 301, plan.reminder)

    def test_a_window_without_requests_gets_no_reminder(self):
        window = (UserMessage("Resume from the summary.", kind="compaction_resume"), answer("Done."))
        self.assertEqual(plan_manual_compaction(window), ManualCompaction(0, None))


class PlanCheckTests(unittest.TestCase):
    def test_invalid_plans_are_rejected_before_any_request(self):
        messages = WINDOWS["one user input with a tool call"]
        for plan, reason in (
            (ManualCompaction(-1, None), "between"),
            (ManualCompaction(len(messages), None), "between"),
            (ManualCompaction(2, None), "cannot start with tool results"),
            (ManualCompaction(0, "  "), "reminder"),
        ):
            with self.subTest(plan=plan), self.assertRaisesRegex(ValueError, reason):
                check_plan(messages, plan)
        check_plan(messages, ManualCompaction(3, "Continue."))
        check_plan(messages, ManualCompaction(0, None))


class AnthropicWindowTests(unittest.TestCase):
    def test_summary_goes_first_and_kept_messages_follow_unchanged(self):
        mock = MockAnthropic(
            httpx2.Response(200, json={
                "id": "msg_compacted", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "content": [SIGNED], "stop_reason": "compaction", "usage": COMPACTION_USAGE,
            }),
            sse("end_turn", text="Next answer."),
        )
        session = mock.session()
        conversation = Conversation("First.", (
            UserMessage("First."), answer("One."), UserMessage("Second."), answer("Two."),
        ))
        compacted = session.compact_window(conversation, 2, "Continue from the latest request.")
        self.assertEqual(compacted.tokens, 100)
        later = compacted.conversation.append(UserMessage("Third."))
        session.prepare(later, allow_tools=True).send(lambda: None, lambda _: None)

        summary, generation = mock.requests
        self.assertTrue(summary["compaction"])
        # The summarized part may end with the model's answer.
        self.assertEqual(summary["messages"], [
            {"role": "user", "content": "First."}, {"role": "assistant", "content": [{"type": "text", "text": "One."}]},
        ])
        self.assertEqual(generation["messages"], [
            {"role": "assistant", "content": [SIGNED]},
            {"role": "user", "content": "Second."},
            {"role": "assistant", "content": [{"type": "text", "text": "Two."}]},
            {"role": "user", "content": "Continue from the latest request."},
            {"role": "user", "content": "Third."},
        ])


class ResponsesWindowTests(unittest.TestCase):
    def test_the_returned_window_is_used_as_is_with_the_reminder_after_it(self):
        retained = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "First."}]}
        checkpoint = {"type": "compaction", "id": "cmp", "encrypted_content": "opaque"}
        sent = []

        def handle(request):
            sent.append((request.url.path, json.loads(request.content)))
            if request.url.path == "/v1/responses/compact":
                return httpx2.Response(200, json={
                    "id": "compact", "created_at": 0, "object": "response.compaction",
                    "output": [retained, checkpoint], "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50},
                })
            return httpx2.Response(200, json={"object": "response.input_tokens", "input_tokens": 31})

        client = OpenAI(api_key="test-key", base_url="http://tapedeck.test/v1", max_retries=0,
                        http_client=httpx2.Client(transport=httpx2.MockTransport(handle)))
        session = ResponsesSession(client, "gpt-6.2-sol", "Answer briefly.")
        reply = {"type": "message", "id": "msg", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "One.", "annotations": []}]}
        conversation = Conversation("First.", (
            UserMessage("First."), AssistantMessage("One.", (), NativeContent("openai", (reply,))),
        ))
        compacted = session.compact_window(conversation, 1, "Continue from the latest request.")
        self.assertEqual(compacted.tokens, 50)
        compacted.prepared.count_input()
        session.prepare(compacted.conversation.append(UserMessage("Second.")), allow_tools=True).count_input()

        (_, compact_body), _, (_, next_body) = sent
        # The endpoint chooses what to retain, so the whole window is sent.
        self.assertEqual(compact_body["input"], [{"role": "user", "content": "First."}, reply])
        self.assertEqual(next_body["input"], [
            retained, checkpoint,
            {"role": "user", "content": "Continue from the latest request."},
            {"role": "user", "content": "Second."},
        ])


class ReplCompactTests(unittest.TestCase):
    def drive(self, mock, keys, resume=None):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text(keys)
            repl = Repl(settings(mock, root), input=keyboard, output=DummyOutput(),
                        display_output=PlainTextOutput(shown))
            self.assertEqual(repl.run(resume=resume), 0)
        return repl, root, shown.getvalue()

    def test_without_a_rule_nothing_is_sent(self):
        mock = MockAnthropic(sse("end_turn", text="Hi."))
        with patch("wippen.core.manual_compaction.plan_manual_compaction", side_effect=NotImplementedError):
            _, _, shown = self.drive(mock, "Hello.\r/compact\r/exit\r")
        self.assertIn("Compacting between messages is not supported yet.", shown)
        self.assertEqual(len(mock.requests), 1)

    def test_compact_between_inputs_logs_counts_and_survives_a_resume(self):
        mock = MockAnthropic(
            sse("end_turn", text="Hi."),
            httpx2.Response(200, json={
                "id": "msg_compacted", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "content": [SIGNED], "stop_reason": "compaction", "usage": COMPACTION_USAGE,
            }),
            sse("end_turn", text="Sure."),
        )
        plan = ManualCompaction(0, "Continue from the latest request.")
        with patch("wippen.core.manual_compaction.plan_manual_compaction", return_value=plan):
            repl, root, shown = self.drive(mock, "Hello.\r/compact\rNext.\r/exit\r")
        self.assertIn("→ 250 tokens", shown)
        self.assertEqual(mock.requests[2]["messages"][0], {"role": "assistant", "content": [SIGNED]})
        self.assertEqual(repl.tokens, 25 + 100 + 25)

        log, = (root / "logs").glob("*.jsonl")
        compacted, = [e["data"] for e in events_of(log) if e["event"] == "context.compacted"]
        self.assertEqual((compacted["trigger"], compacted["status"], compacted["tokens"]), ("user", "ok", 100))
        restored = restore(log, repl.settings.started)
        self.assertEqual((restored.conversation, restored.tokens), (repl.conversation, repl.tokens))

    def test_a_protocol_without_native_compaction_uses_the_same_model_for_the_handoff(self):
        class NoCompaction(MockAnthropic):
            def session(self):
                session = super().session()
                return type("ChatLike", (ModelSession,), {"prepare": session.prepare, "tools": session.tools})()

        mock = NoCompaction(sse("end_turn", text="Hi."), sse("end_turn", text="Handoff for this session."))
        repl, _, _ = self.drive(mock, "Hello.\r/compact\r/exit\r")
        self.assertEqual(len(mock.requests), 2)
        self.assertIn("Write a handoff", mock.requests[1]["messages"][0]["content"])
        self.assertIn("contradictory evidence, proxy checks and unverified requirements",
                      mock.requests[1]["messages"][0]["content"])
        self.assertEqual(mock.requests[1]["tool_choice"], {"type": "none"})
        self.assertIn("Handoff for this session.", repl.conversation.messages[0].text)


if __name__ == "__main__":
    unittest.main()
