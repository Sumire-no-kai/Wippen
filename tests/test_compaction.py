import json
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.tool_registry import ToolRegistry
from wippen.tools.file_tools import read_file_tool
from wippen.core.context import CompactedTurn, ContextLimits, ContextMeter, ContextPolicy, InputCount, PreparedTurn
from wippen.core.compaction import compact_context
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.messages import AssistantMessage, CompactionError, Conversation, ModelError, ModelReply, NativeContent, RetryableModelError, ToolCall, ToolMessage, UserMessage


class ScriptedSession(ModelSession):
    """Recipe for one read followed by a generation that can use compacted history."""

    def __init__(self, *, recount_fails=False, compact_fails=False, cleared_count=None, raw_count=950, missing_usage=False):
        self.recount_fails = recount_fails
        self.compact_fails = compact_fails
        self.cleared_count = cleared_count
        self.raw_count = raw_count
        self.missing_usage = missing_usage
        self.compacted = 0
        self.sent = []

    def prepare(self, conversation, *, allow_tools):
        tail = conversation.messages[-1]
        if conversation.checkpoint is not None:
            return PreparedTurn(100, self.recount, self.complete)
        if not isinstance(tail, ToolMessage):
            return PreparedTurn(100, lambda: InputCount(80), self.first)
        assert [(r.call_id, r.text) for r in tail.results] == [("read-1", "fixture")]
        count = InputCount(
            self.cleared_count if self.cleared_count is not None else self.raw_count,
            self.raw_count if self.cleared_count is not None else None,
            {"input_tokens_before_edits": self.raw_count} if self.cleared_count is not None else {},
        )
        return PreparedTurn(100, lambda: count, self.complete, self.compact)

    def first(self, on_output, on_text):
        self.sent.append("first")
        message = AssistantMessage("", (ToolCall("read-1", "read_file", {"path": "file.txt"}),))
        if self.missing_usage:
            return ModelReply(message, "tool_use", "tool_use", None, None)
        return ModelReply(message, "tool_use", "tool_use", {"input": 80}, 80, input_tokens=self.raw_count - 75)

    def complete(self, on_output, on_text):
        self.sent.append("second")
        on_text("result")
        return ModelReply(AssistantMessage("result"), "end_turn", "end_turn", {"input": 300}, 300)

    def compact(self):
        self.compacted += 1
        if isinstance(self.compact_fails, ModelError):
            raise self.compact_fails
        if self.compact_fails:
            raise ModelError("Compaction request failed.")
        return CompactedTurn(
            PreparedTurn(100, self.recount, self.complete),
            Conversation("Read file.txt.", (), NativeContent("openai", ({"type": "summary"},))),
            {"input": 950, "output": 250}, 1200, "compaction",
        )

    def recount(self):
        if self.recount_fails:
            raise ModelError("Recount failed.")
        return InputCount(300)


class GrowingSession(ModelSession):
    """Read once per turn while the provider reports scripted window sizes.

    `sizes[c][r]` is the counted input after `c` compactions and `r` reads since the
    last one. The run answers once the window has been compacted twice.
    """

    def __init__(self, sizes):
        self.sizes = sizes
        self.compacted = 0
        self.reads = 0

    def prepare(self, conversation, *, allow_tools):
        size = self.sizes[self.compacted][sum(isinstance(m, ToolMessage) for m in conversation.messages)]
        return PreparedTurn(100, lambda: InputCount(size), self.reply, self.compact)

    def reply(self, on_output, on_text):
        if self.compacted == 2:
            return ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {"input": 1}, 1)
        self.reads += 1
        call = ToolCall(f"read-{self.reads}", "read_file", {"path": "file.txt"})
        return ModelReply(AssistantMessage("", (call,)), "tool_use", "tool_use", {"input": 1}, 1)

    def compact(self):
        self.compacted += 1
        conversation = Conversation("Read file.txt.", (), NativeContent("openai", ({"type": "summary"},)))
        return CompactedTurn(self.prepare(conversation, allow_tools=True), conversation, {"input": 1}, 1, "compaction")


class CompactionTests(unittest.TestCase):
    def exercise(self, policy, session, *, budget=10_000, max_turns=2):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "file.txt").write_text("fixture")
            with EventLog(root / "logs") as log:
                result = run(
                    session, log, root, conversation=Conversation.start("Read file.txt."), context_limits=ContextLimits(1000), max_turns=max_turns,
                    token_budget=budget, on_text=lambda _: None, context_policy=policy,
                    registry=ToolRegistry((read_file_tool(root),)),
                )
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        return result, events

    def test_handoff_compacts_above_native_ceiling_and_drops_previous_reminder(self):
        class Handoff(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                return PreparedTurn(100, None, lambda *_: ModelReply(
                    AssistantMessage("summary"), "end_turn", "end_turn", {}, 3,
                ))

        session = Handoff()
        messages = (UserMessage("old"), AssistantMessage("a"), UserMessage("latest"),
                    AssistantMessage("b"), UserMessage("stale reminder", kind="compaction_resume"))
        conversation = Conversation("old", messages)
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log, patch.object(
            session, "prepare_handoff", wraps=session.prepare_handoff,
        ) as handoff:
            result = compact_context(session, conversation, log, turn=2, trigger="automatic",
                                     before=1500, raw_input=1500, allowed_input=900, hard_input_limit=1000,
                                     allow_tools=True, budget=None)
        self.assertEqual(result.status, "ok")
        self.assertNotIn("stale reminder", handoff.call_args.args[0].messages[0].text)
        self.assertIn("latest", [m.text for m in result.conversation.messages])

    def test_compaction_retries_same_operation_and_records_zero_charge(self):
        failure = RetryableModelError("rate_limit", "HTTP 429").rejected_http()
        session = ScriptedSession()
        with patch("wippen.core.retries.sleep") as pause, patch.object(
            session, "compact", side_effect=[failure, session.compact()],
        ):
            result, events = self.exercise(ContextPolicy(compact_after_turn=1), session)
        compacted = [row["data"] for row in events if row["event"] == "context.compacted"]
        self.assertEqual([event["status"] for event in compacted], ["compaction_error", "ok"])
        self.assertEqual(compacted[0]["cost"]["total_usd"], "0")
        self.assertEqual(result.answer, "result")
        pause.assert_called_once()
        self.assertTrue(1.0 <= pause.call_args.args[0] <= 1.25)
        retry, = [row["data"] for row in events if row["event"] in ("context.retry", "model.retry")]
        self.assertEqual((retry["operation"], retry["error_class"], retry["attempt"]), ("compaction", "rate_limit", 2))

    def test_output_limit_fits_remaining_room_with_small_admission_reserve(self):
        limits = ContextLimits(100_000)
        self.assertEqual(limits.reserve(32_000), 1024)
        self.assertEqual(limits.fit_output(32_000, 90_000, measured=True), 9000)
        self.assertEqual(limits.fit_output(32_000, 90_000, measured=False), 1024)
        self.assertEqual(limits.fit_output(512, 90_000, measured=False), 512)

    def test_manual_compaction_recounts_and_charges_usage(self):
        session = ScriptedSession()
        result, events = self.exercise(ContextPolicy(compact_after_turn=1), session)
        self.assertEqual((result.answer, result.tokens, session.sent), ("result", 1580, ["first", "second"]))
        compacted, = [event["data"] for event in events if event["event"] == "context.compacted"]
        self.assertEqual((compacted["trigger"], compacted["input_tokens_before"], compacted["input_tokens_after"]),
                         ("manual", 950, 300))
        self.assertEqual(compacted["covers_through_turn"], 1)
        self.assertEqual(compacted["window"], {
            "checkpoint": {"protocol": "openai", "items": [{"type": "summary"}]}, "messages": [],
        })
        timing = [event["data"] for event in events if event["event"] == "turn.finished"][-1]
        self.assertGreater(timing["count_ns"], 0)
        self.assertGreater(timing["compact_ns"], 0)
        self.assertEqual(timing["context_ns"], timing["count_ns"] + timing["compact_ns"])

    def test_turn_trigger_is_relative_to_each_input(self):
        session = ScriptedSession()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "file.txt").write_text("fixture")
            with EventLog(root / "logs") as log:
                result = run(
                    session, log, root, conversation=Conversation.start("Read file.txt."),
                    first_turn=8, context_limits=ContextLimits(1000), max_turns=2,
                    token_budget=None, on_text=lambda _: None, context_policy=ContextPolicy(compact_after_turn=1),
                    registry=ToolRegistry((read_file_tool(root),)),
                )
            rows = [json.loads(line) for line in log.path.read_text().splitlines()]
        compacted, = [row["data"] for row in rows if row["event"] == "context.compacted"]
        self.assertEqual((compacted["turn"], compacted["trigger"], result.last_turn), (9, "manual", 9))

    def test_automatic_threshold_uses_count_after_provider_clearing(self):
        session = ScriptedSession(cleared_count=400)
        result, events = self.exercise(ContextPolicy(compact_at=700), session)
        self.assertEqual((result.answer, session.compacted), ("result", 0))
        checked = [event["data"] for event in events if event["event"] == "context.checked"]
        self.assertEqual((checked[-1]["input_tokens_before_edits"], checked[-1]["input_tokens"]), (950, 400))

    def test_automatic_compaction_counts_again_before_generation(self):
        session = ScriptedSession()
        result, events = self.exercise(ContextPolicy(compact_at=700), session)
        self.assertEqual((result.answer, session.compacted), ("result", 1))
        compacted, = [event["data"] for event in events if event["event"] == "context.compacted"]
        self.assertEqual((compacted["trigger"], compacted["input_tokens_after"]), ("automatic", 300))

    def test_fitting_final_turn_skips_automatic_compaction(self):
        session = ScriptedSession(raw_count=900)
        result, _ = self.exercise(ContextPolicy(compact_at=700), session)
        self.assertEqual((result.answer, session.compacted), ("result", 0))

    def test_fitting_nonfinal_turn_can_compact_at_threshold(self):
        session = ScriptedSession(raw_count=900)
        result, _ = self.exercise(ContextPolicy(compact_at=700), session, max_turns=3)
        self.assertEqual((result.answer, session.compacted), ("result", 1))

    def test_cooldown_after_compaction_scales_with_an_explicit_threshold(self):
        # The window is about 99,000 usable tokens and the threshold 10,000. The
        # first summary leaves 10,500, still over the threshold, as a large retained
        # tool batch did in the Haiku runs. Growth of 600 waits; growth of 1,200
        # passes a tenth of the threshold, though not a tenth of the window.
        session = GrowingSession([(100, 12_000), tuple(10_500 + 600 * reads for reads in range(6)), (2_000,)])
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "file.txt").write_text("fixture")
            with EventLog(root / "logs") as log:
                result = run(
                    session, log, root, conversation=Conversation.start("Read file.txt."),
                    context_limits=ContextLimits(100_000), max_turns=6, token_budget=None,
                    on_text=lambda _: None, context_policy=ContextPolicy(compact_at=10_000),
                    registry=ToolRegistry((read_file_tool(root),)),
                )
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        compacted = [(e["data"]["turn"], e["data"]["input_tokens_before"]) for e in events if e["event"] == "context.compacted"]
        self.assertEqual(compacted, [(2, 12_000), (4, 11_700)])
        self.assertEqual(result.answer, "done")

    def test_cooldown_is_a_tenth_of_the_threshold(self):
        self.assertEqual(ContextPolicy(compact_at=80_000).cooldown(998_976), 8_000)
        self.assertEqual(ContextPolicy().cooldown(998_976), 89_907)
        self.assertEqual(ContextPolicy(compact_at=5).cooldown(998_976), 1)

    def test_raw_input_beyond_hard_limit_is_not_sent_to_compaction(self):
        for cleared_count in (None, 950):
            with self.subTest(cleared_count=cleared_count):
                session = ScriptedSession(raw_count=1010, cleared_count=cleared_count)
                result, _ = self.exercise(ContextPolicy(compact_at=700), session)
                self.assertEqual((result.stop_reason, session.compacted, session.sent), ("context_limit", 0, ["first"]))

    def test_compaction_usage_is_retained_when_recount_fails(self):
        session = ScriptedSession(recount_fails=True)
        result, events = self.exercise(ContextPolicy(compact_after_turn=1), session)
        self.assertEqual((result.stop_reason, result.tokens, session.sent), ("context_count_error", 1280, ["first"]))
        compacted, = [event["data"] for event in events if event["event"] == "context.compacted"]
        self.assertEqual((compacted["status"], compacted["input_tokens_after"], compacted["usage"]["output"]), ("ok", 8, 250))

    def test_compaction_budget_prevents_a_subsequent_generation(self):
        session = ScriptedSession()
        result, _ = self.exercise(ContextPolicy(compact_after_turn=1), session, budget=1000)
        self.assertEqual((result.stop_reason, result.tokens, session.sent), ("token_budget", 1280, ["first"]))

    def test_unknown_generation_usage_cannot_spend_the_budget_on_another_turn(self):
        session = ScriptedSession(missing_usage=True)
        result, events = self.exercise(ContextPolicy(), session)
        self.assertEqual((result.stop_reason, session.sent), ("usage_unavailable", ["first"]))
        self.assertFalse(any(event["event"] == "tool.started" for event in events))
        terminal = next(event["data"] for event in events if event["event"] == "model.finished")
        self.assertEqual(terminal["normalized_stop_reason"], "tool_use")
        self.assertIsNone(terminal["tokens"])

    def test_compaction_failure_stops_with_a_log(self):
        session = ScriptedSession(compact_fails=True)
        result, events = self.exercise(ContextPolicy(compact_after_turn=1), session)
        self.assertEqual((result.stop_reason, result.tokens, session.sent), ("compaction_error", 80, ["first"]))
        self.assertTrue(any(event["event"] == "context.compacted" and event["data"]["usage"] is None for event in events))

    def test_billed_compaction_without_room_reports_context_limit_and_spend(self):
        usage = {"iterations": [{"type": "compaction", "input_tokens": 60}]}
        failure = CompactionError("model_context_window_exceeded", usage, 60, context_overflow=True)
        result, events = self.exercise(ContextPolicy(compact_after_turn=1), ScriptedSession(compact_fails=failure))
        self.assertEqual((result.stop_reason, result.tokens), ("context_limit", 140))
        compacted, = [event["data"] for event in events if event["event"] == "context.compacted"]
        self.assertEqual(compacted["usage"], usage)
