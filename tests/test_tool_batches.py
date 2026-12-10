import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, get_ident
from time import sleep
from unittest.mock import patch

from wippen.core.context import ContextLimits, InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, NativeContent, ToolCall
from wippen.core.tool_batches import ToolFailureStreak, _interval_union_ns, execute_tool_batch, plan_tool_groups
from wippen.core.tool_registry import ToolError, ToolInterrupted, Tool, ToolApproval, ToolDefinition, ToolRegistry


def tool(name, handler, *, read_only=True, parallel_safe=True):
    return Tool(ToolDefinition(name, "A fixture", {"type": "object"}, read_only=read_only), handler, parallel_safe)


class ToolSchedulingContractTests(unittest.TestCase):
    def test_author_plan_groups_contiguous_reads_and_keeps_write_barriers(self):
        cases = (
            ((), ()), ((True,), ((0,),)), ((True, True), ((0, 1),)),
            ((False, False), ((0,), (1,))), ((True, False, True, True), ((0,), (1,), (2, 3))),
        )
        for flags, expected in cases:
            with self.subTest(flags=flags):
                calls = tuple(ToolCall(str(i), "fixture", {}) for i in range(len(flags)))
                try:
                    actual = plan_tool_groups(calls, flags)
                except NotImplementedError:
                    self.skipTest("Author-owned grouping hook is pending.")
                self.assertEqual(actual, expected)


class ApprovalTimingTests(unittest.TestCase):
    """Waiting for the user's approval is not tool time (issue #44)."""

    def test_the_approval_wait_is_reported_apart_from_the_tool(self):
        def approve(call):
            sleep(0.05)
            return ToolApproval(True, "user")

        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            registry = ToolRegistry((tool("write", lambda arguments: "written", read_only=False),))
            result = execute_tool_batch([ToolCall("w", "write", {})], registry, log, 1, approve=approve)
            finished, = [json.loads(line)["data"] for line in log.path.read_text().splitlines()
                         if json.loads(line)["event"] == "tool.finished"]
        self.assertGreaterEqual(result.approval_ns, 50_000_000)
        self.assertLess(result.elapsed_ns, 50_000_000)
        self.assertEqual(finished["approval_ns"], result.approval_ns)
        self.assertLess(finished["elapsed_ns"], 50_000_000)

    def test_a_failed_approval_prompt_is_logged_with_its_cause(self):
        def approve(call):
            raise AttributeError("not shown")

        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            registry = ToolRegistry((tool("write", lambda arguments: "written", read_only=False),))
            execute_tool_batch([ToolCall("w", "write", {})], registry, log, 1, approve=approve)
            approval, = [json.loads(line)["data"] for line in log.path.read_text().splitlines()
                         if json.loads(line)["event"] == "tool.approval"]
        self.assertEqual((approval["approved"], approval["by"]), (False, "policy"))
        self.assertEqual(approval["error"], "The approval prompt failed (AttributeError).")

    def test_a_turn_keeps_the_wait_out_of_its_four_parts(self):
        call = ToolCall("w", "write", {})
        replies = iter((
            ModelReply(AssistantMessage("", (call,), NativeContent("anthropic", ())), "tool_use", "tool_use", {}, 10),
            ModelReply(AssistantMessage("Done.", (), NativeContent("anthropic", ())), "end_turn", "end_turn", {}, 10),
        ))

        class Session(ModelSession):
            tools = ()

            def prepare(self, conversation, *, allow_tools):
                reply = next(replies)
                return PreparedTurn(100, lambda: InputCount(10), lambda on_output, on_text: reply)

        def approve(call):
            sleep(0.05)
            return ToolApproval(True, "user")

        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            run(
                Session(), log, Path(tmp), conversation=Conversation.start("Write."), context_limits=ContextLimits(10_000),
                max_turns=3, token_budget=1_000, on_text=lambda _: None,
                registry=ToolRegistry((tool("write", lambda arguments: "written", read_only=False),)), approve_tool=approve,
            )
            turns = [json.loads(line)["data"] for line in log.path.read_text().splitlines()
                     if json.loads(line)["event"] == "turn.finished"]
        first = turns[0]
        self.assertGreaterEqual(first["approval_ns"], 50_000_000)
        self.assertLess(first["tool_ns"], 50_000_000)
        # The approval wait stays out of the four parts and out of the total.
        parts = ("model_ns", "tool_ns", "context_ns", "harness_ns")
        self.assertEqual(first["total_ns"], sum(first[part] for part in parts))
        self.assertLess(first["total_ns"], first["approval_ns"])
        self.assertGreaterEqual(first["harness_ns"], 0)


class ToolBatchTests(unittest.TestCase):
    def run_batch(self, calls, definitions, **options):
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            result = execute_tool_batch(calls, ToolRegistry(definitions), log, 1, **options)
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        return result, events

    def test_repeat_guard_stops_before_dispatching_more_reads_and_pairs_skipped_calls(self):
        calls_run = []

        def fail(arguments):
            calls_run.append(arguments)
            raise ToolError("fixture error")

        specs = [{"a": 1, "b": 2}, {"a": 2}, {"b": 2, "a": 1}, {"a": 1, "b": 2},
                 {"b": 2, "a": 1}, {"a": 1, "b": 2}, {"a": 3}]
        calls = [ToolCall(str(index), "read", args) for index, args in enumerate(specs)]
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            registry = ToolRegistry((tool("read", fail),))
            streak = ToolFailureStreak()
            execute_tool_batch(calls[:4], registry, log, 1, failure_streak=streak)
            result = execute_tool_batch(calls[4:], registry, log, 2, failure_streak=streak)
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertTrue(result.stopped_after_repetition)
        self.assertEqual(len(calls_run), 5)
        self.assertEqual([item.call_id for item in result.results], ["4", "5", "6"])
        self.assertEqual([row["data"]["status"] for row in events if row["event"] == "tool.finished"],
                         ["completed"] * 5 + ["skipped", "skipped"])

    def test_repeat_prompt_sees_the_failure_and_a_broken_prompt_stops_with_the_decision_first(self):
        def fail(arguments):
            raise ToolError(f"fixture error {arguments['attempt']}\nsecond line")

        calls = [ToolCall(f"r{index}", "read", {"attempt": 1}) for index in range(3)] + [ToolCall("o", "other", {})]
        prompts = []

        def broken_prompt(call, result, failures):
            prompts.append((call.id, call.arguments, result.call_id, result.text, failures))
            raise OSError("terminal unavailable")

        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            registry = ToolRegistry((tool("read", fail), tool("other", lambda arguments: "ok")))
            result = execute_tool_batch(calls, registry, log, 1, failure_streak=ToolFailureStreak(),
                                        continue_after_failure=broken_prompt)
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertEqual(prompts, [("r2", {"attempt": 1}, "r2", "fixture error 1\nsecond line", 3)])
        self.assertTrue(result.stopped_after_repetition)
        self.assertEqual([item.call_id for item in result.results], ["r0", "r1", "r2", "o"])
        order = [(row["event"], row["data"]["call_id"]) for row in events
                 if row["event"] in {"tool.finished", "tool.repeat_failure"}]
        self.assertEqual(order, [("tool.finished", "r0"), ("tool.finished", "r1"), ("tool.finished", "r2"),
                                 ("tool.repeat_failure", "r2"), ("tool.finished", "o")])
        decision, = [row["data"] for row in events if row["event"] == "tool.repeat_failure"]
        self.assertEqual((decision["decision"], decision["source"], decision["error"]),
                         ("stop", "user", "The prompt failed (OSError)."))
        self.assertEqual(events[-1]["data"]["status"], "skipped")

    def test_unimplemented_planner_falls_back_to_serial_original_order(self):
        def read(arguments):
            self.assertEqual(get_ident(), owner)
            return arguments["value"]

        def unimplemented(calls, eligible):
            raise NotImplementedError

        owner = get_ident()
        calls = [ToolCall(str(i), "fixture", {"value": str(i)}) for i in range(3)]
        result, events = self.run_batch(calls, (tool("fixture", read),), planner=unimplemented)
        self.assertEqual([item.text for item in result.results], ["0", "1", "2"])
        self.assertEqual([row["event"] for row in events], ["tool.started", "tool.finished"] * 3)
        self.assertFalse(result.cancelled)

    def test_parallel_reads_complete_before_write_and_after_write_reads(self):
        read_threads = set()
        before_write = Barrier(2)
        written = Event()
        owner = get_ident()

        def first_read(arguments):
            read_threads.add(get_ident())
            before_write.wait(timeout=2)
            return arguments["value"]

        def write(_):
            self.assertEqual(get_ident(), owner)
            self.assertEqual(len(read_threads), 2)
            written.set()
            return "written"

        def after(_):
            self.assertTrue(written.is_set())
            return "view"

        calls = [
            ToolCall("a", "read", {"value": "1"}), ToolCall("b", "read", {"value": "2"}),
            ToolCall("c", "write", {}), ToolCall("d", "after", {}),
        ]
        definitions = (tool("read", first_read), tool("write", write, read_only=False), tool("after", after))
        result, events = self.run_batch(
            calls, definitions, planner=lambda *_: ((0, 1), (2,), (3,)), approve=lambda _: ToolApproval(True, "user"),
        )
        self.assertEqual([item.text for item in result.results], ["1", "2", "written", "view"])
        self.assertTrue(all(not item.is_error for item in result.results))
        self.assertIsNotNone(next(row for row in events if row["event"] == "tool.approval"))
        self.assertEqual(len(read_threads), 2)
        self.assertNotIn(owner, read_threads)

    def test_interrupted_tool_cleanup_notice_survives_in_the_result(self):
        notice = "Run cancelled during tool execution. Moved a fixture entry."

        def writer(_):
            raise ToolInterrupted(notice)

        calls = [ToolCall("a", "write", {}), ToolCall("b", "write", {})]
        result, events = self.run_batch(calls, (tool("write", writer, read_only=False),),
                                        approve=lambda _: ToolApproval(True, "user"))
        self.assertTrue(result.cancelled)
        self.assertEqual(result.results[0].text, notice)
        outcomes = [row["data"]["status"] for row in events if row["event"] == "tool.finished"]
        self.assertEqual(outcomes, ["interrupted", "skipped"])

    def test_parallel_interrupt_preserves_started_and_skipped_calls(self):
        both_started = Barrier(2)
        let_return = Event()

        def read(arguments):
            both_started.wait(timeout=2)
            if arguments["cancel"]:
                raise KeyboardInterrupt
            let_return.wait(timeout=5)
            return "value"

        calls = [ToolCall(str(i), "read", {"cancel": i == 0}) for i in range(3)]
        try:
            with patch("wippen.core.tool_batches.MAX_READ_WORKERS", 2):
                result, events = self.run_batch(calls, (tool("read", read),), planner=lambda *_: ((0, 1, 2),))
        finally:
            let_return.set()
        self.assertTrue(result.cancelled)
        outcomes = [row["data"] for row in events if row["event"] == "tool.finished"]
        self.assertEqual([row["status"] for row in outcomes], ["interrupted", "interrupted", "skipped"])
        self.assertEqual([item.call_id for item in result.results], ["0", "1", "2"])

    def test_scheduler_cannot_reorder_or_parallelize_a_serial_only_tool(self):
        calls = [ToolCall("a", "tool", {}), ToolCall("b", "tool", {})]
        definitions = (tool("tool", lambda _: self.fail(), parallel_safe=False),)
        for groups in (((1,), (0,)), ((0, 1),)):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                self.run_batch(calls, definitions, planner=lambda *_: groups)

    def test_empty_batch_and_interval_union(self):
        result, events = self.run_batch((), ())
        self.assertEqual((result.results, result.elapsed_ns, result.cancelled, events), ((), 0, False, []))
        self.assertEqual(_interval_union_ns(((20, 30), (0, 10), (5, 15), (22, 28))), 25)
