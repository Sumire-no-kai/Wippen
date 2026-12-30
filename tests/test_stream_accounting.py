"""Interrupted streams through all four adapters, the loop and a reopened log."""

from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx2

from stream_fixture import cut
import test_anthropic_run as messages
import test_chat_completions as chat
import test_gemini_interactions as interactions
import test_openai_responses as responses
from test_request_prefix import adapter
from wippen.core.context import ContextLimits
from wippen.core.cost import SessionCost
from wippen.core.events import EventLog
from wippen.core.loop import run
from wippen.core.messages import Conversation, UserMessage
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolRegistry


TOKENS = {"anthropic": 35, "chat-completions": 45, "openai": 38, "gemini": 40}
VISIBLE = {"type": "response.output_text.delta", "delta": "78.75", "item_id": "msg_test",
           "output_index": 0, "content_index": 0, "sequence_number": 0}


def answer(protocol):
    if protocol == "anthropic":
        return messages.stream({"type": "text", "text": ""}, "end_turn")
    if protocol == "chat-completions":
        return chat.stream(chat.chunk({"content": "78.75"}, finish="stop"), chat.chunk(usage=chat.USAGE))
    if protocol == "openai":
        return responses.sse(VISIBLE, responses.terminal([responses.ANSWER]))
    return interactions.answer("78.75")


def price(started, usage, when, **options):
    """One synthetic unit per reported request, independent of the real catalog."""
    return Decimal(1) if usage else None


class StreamAccountingTests(TestCase):
    def test_disconnect_and_cancellation_before_and_after_visible_output(self):
        for protocol in TOKENS:
            for visible in (False, True):
                for cancel in (False, True):
                    with self.subTest(protocol=protocol, visible=visible, cancel=cancel):
                        body = answer(protocol).text
                        if protocol == "chat-completions":
                            body = chat.stream(chat.chunk({"content": "78.75"})).text
                        else:
                            body = body[:body.index("\n\n", body.index("78.75")) + 2]
                        interrupted = cut(httpx2.Response(200, text=body if visible else ""),
                                          KeyboardInterrupt() if cancel else None)
                        retry = not visible and not cancel
                        stop = "cancelled" if cancel else "end_turn" if retry else "error"
                        self.check_stream(protocol, interrupted, stop, shown=visible or retry, retry=retry)

    def test_failure_with_reported_usage(self):
        failed = responses.terminal([responses.ANSWER], "failed")
        failed["response"]["error"] = {"code": "server_error", "message": "failure"}
        interaction = interactions.completed("failed")
        interaction["interaction"]["error"] = {"code": "UNAVAILABLE", "message": "failure"}
        for protocol, response in (
            ("anthropic", cut(messages.stream({"type": "text", "text": ""}, "end_turn", finished=False))),
            ("chat-completions", cut(answer("chat-completions"))),
            ("openai", responses.sse(VISIBLE, failed)),
            ("gemini", interactions.stream(interactions.start(0, "model_output"),
                                            interactions.delta(0, "text", text="78.75"), interaction)),
        ):
            with self.subTest(protocol=protocol):
                self.check_stream(protocol, response, "error", shown=True, known=True)

    def test_cancel_after_usage_before_stream_close(self):
        for protocol, response in (
            ("anthropic", messages.stream({"type": "text", "text": ""}, "end_turn", finished=False)),
            ("chat-completions", answer("chat-completions")),
        ):
            with self.subTest(protocol=protocol):
                self.check_stream(protocol, cut(response, KeyboardInterrupt()), "cancelled", shown=True, known=True)

    def test_reported_provisional_attempt_and_recovery_both_count_once(self):
        call = {"type": "tool_use", "id": "read-1", "name": "read_file", "input": {}}
        first = cut(messages.stream(call, "tool_use", finished=False))
        self.check_stream("anthropic", first, "end_turn", shown=True, known=True, retry=True)

    def test_metered_failure_before_output_respects_the_token_budget(self):
        event = interactions.completed("failed")
        event["interaction"]["error"] = {"code": "UNAVAILABLE", "message": "failure"}
        self.check_stream("gemini", interactions.stream(event), "error", shown=False, known=True, budget=40)

    def check_stream(self, protocol, first, stop, *, shown, retry=False, known=False, budget=None):
        requests = []
        displayed = []

        def handle(request):
            requests.append(request.content)
            return first if len(requests) == 1 else answer(protocol)

        client, session = adapter(protocol, handle)
        started = {"provider": protocol, "model": session._model, "task": "Check."}
        with TemporaryDirectory() as directory, client, patch("wippen.core.loop.retry_delay", return_value=0):
            root = Path(directory)
            with EventLog(root, price=price) as log:
                log.append("session.started", **started)
                result = run(session, log, root, conversation=Conversation.start("Check."),
                             context_limits=ContextLimits(100_000), max_turns=None, token_budget=budget,
                             on_text=displayed.append, registry=ToolRegistry(()))
                log.append("session.finished", tokens=result.tokens, stop_reason=result.stop_reason, answer=result.answer)
            self.assertEqual(result.stop_reason, stop)
            self.assertEqual("".join(displayed), "78.75" if shown else "")
            self.assertEqual(requests, [requests[0]] * (1 + retry))
            rows = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
            completed = [e["data"] for e in rows if e["event"] == "model.finished"]
            self.assertEqual([(e["turn"], e["attempt"]) for e in completed],
                             [(1, 1), (1, 2)] if retry else [(1, 1)])
            self.assertEqual(sum(e["event"] == "model.retry" for e in rows), int(retry))
            if not known:
                self.assertIsNone(completed[0]["usage"])
                self.assertIsNone(completed[0]["tokens"])
                self.assertIsNone(completed[0]["cost"]["total_usd"])
            amount = int(known) + int(retry)
            self.assertEqual(result.tokens, TOKENS[protocol] * amount)
            self.assertEqual(log.cost, SessionCost(Decimal(amount), amount, int(not known)))
            saved = restore(log.path, started)
            self.assertEqual(saved.cost.record(), log.cost.record())
            self.assertEqual(saved.tokens, result.tokens)
            with EventLog.reopen(saved.path, saved.session_id, saved.sequence, saved.read_size,
                                 cost=saved.cost, price=price) as reopened:
                reopened.append("session.resumed", **started)
                reopened.append("user.message", text="Continue.")
                following = run(session, reopened, root, first_turn=saved.last_turn + 1,
                                conversation=saved.conversation.append(UserMessage("Continue.")),
                                context_limits=ContextLimits(100_000), max_turns=None, token_budget=None,
                                on_text=displayed.append, registry=ToolRegistry(()))
                reopened.append("reply.finished", tokens=following.tokens, answer=following.answer)
            self.assertEqual(following.stop_reason, "end_turn")
            self.assertEqual("".join(displayed), "78.75" * (1 + shown))
            again = restore(log.path, started)
            self.assertEqual(again.cost.record(), reopened.cost.record())
            self.assertEqual(again.cost, SessionCost(Decimal(amount + 1), amount + 1, int(not known)))
            self.assertEqual(again.tokens, result.tokens + TOKENS[protocol])
