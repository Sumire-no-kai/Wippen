"""Drive real journals, threads and tool admission with scripted model calls."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from test_repl import settings
from test_resume import STARTED
from test_subagents import Session, entries, reply
from wippen.core.branching import fork_session
from wippen.core.background import Job
from wippen.core.compaction_user_context import recorded_user_inputs
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.inbox import InboxError, rendered
from wippen.core.input_draft import InputDraft
from wippen.core.loop import run
from wippen.core.messages import Conversation, ToolCall, UserMessage
from wippen.core.sessions import ResumeError, restore, restore_before_input
from wippen.core.stopping import stop_requested
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import Tool, ToolApproval, ToolContext, ToolDefinition, ToolError, ToolRegistry
from wippen.repl.session import Repl
from wippen.safety.policy import PermissionPolicy
from wippen.tools.agent_messages import AGENT_TOOLS
from wippen.tools.builtins import Wait
from wippen.tools.child_limits import ChildTree
from wippen.tools.file_tools import read_file_tool
from wippen.tools.subagents import SubagentTool


def launch(key="launch", access="read"):
    return ToolCall(key, "run_subagent", {"task": "Check.", "access": access, "background": True})


def price(*args, **kwargs):
    return Decimal("0.01")


class BackgroundTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.child_started = {**STARTED, "workdir": str(self.root)}
        self.log = self.enterContext(EventLog(self.root / "logs", price=price))
        self.log.append("session.started", task="Parent", **STARTED)
        self.tree = ChildTree(max_depth=2, max_concurrent=2)

    def subagent(self, *models, timeout=5, write=None, depth=1, read_tools=None, **options):
        models = iter(models)

        @contextmanager
        def factory(_definitions):
            yield next(models)

        return SubagentTool(
            factory, read_tools or (lambda: (read_file_tool(self.root), *AGENT_TOOLS)), workdir=self.root,
            log_dir=self.root / "logs", model="fixture", provider="fixture", system="Fixture",
            context_limits=ContextLimits(10000), price=price, timeout=timeout, tree=self.tree,
            select_access=True, write_tools=write, depth=depth, **options,
        )

    def registry(self, *models, timeout=5, write=None):
        return ToolRegistry((self.subagent(*models, timeout=timeout, write=write), *AGENT_TOOLS))

    def nested(self, middle, leaf, **options):
        """A child that can start its own background child."""
        self.tree = ChildTree(max_depth=2, max_concurrent=6)
        grandchild = self.subagent(leaf, depth=2)
        tool = self.subagent(middle, read_tools=lambda: (read_file_tool(self.root), grandchild, *AGENT_TOOLS), **options)
        return ToolRegistry((tool, *AGENT_TOOLS))

    def batch(self, registry, *calls, **options):
        return execute_tool_batch(calls, registry, self.log, 1, **options).results

    def run_parent(self, model, registry, **options):
        result = run(model, self.log, self.root, conversation=Conversation.start("Parent"),
                     context_limits=ContextLimits(10000), on_text=lambda _: None,
                     registry=registry, **{"token_budget": None, "max_turns": 6, **options})
        self.log.append("session.finished", tokens=result.tokens, stop_reason=result.stop_reason, answer=result.answer)
        return result

    def test_parallel_parent_drain_preserves_answer_and_single_charge(self):
        release, running = Event(), Event()

        def child(*_):
            # The parent is appending to this journal. On Linux a read can end
            # inside a record that crosses a page, so skip an unfinished line.
            lines = self.log.path.read_bytes().splitlines(keepends=True)
            record = [json.loads(line) for line in lines if line.endswith(b"\n")]
            start, = [r["data"] for r in record if r["event"] == "subagent.background_started"]
            child_log = entries(self.root / "logs" / (start["child_session_id"] + ".jsonl"))
            self.assertEqual(child_log[0]["data"]["background_run_id"], start["background_run_id"])
            running.set()
            self.assertTrue(release.wait(3))
            return reply("Child", tokens=7)

        def finish(*_):
            self.assertTrue(running.wait(3))
            release.set()
            return reply("Parent answer")

        parent = Session(reply(calls=(launch(),)), finish)
        result = self.run_parent(parent, self.registry(Session(child)))
        self.assertEqual((result.answer, result.tokens, len(parent.conversations)), ("Parent answer", 27, 2))
        self.assertEqual(self.log.cost.known_usd, Decimal("0.03"))
        saved = restore(self.log.path, STARTED)
        self.assertEqual((saved.conversation, saved.tokens, saved.cost), (result.conversation, 27, self.log.cost))
        item, = self.log.inbox.pending()
        self.assertEqual(item.kind, "completion")
        self.assertIn("completed", item.text)
        self.assertEqual(self.log.agents.reconcile(), 0)
        self.assertEqual(self.log.inbox.pending(), [item])
        self.log.inbox.discard(item.sequence)
        self.log.inbox.receipts = restore(self.log.path, STARTED).receipts
        self.log.agents.reconcile()
        self.assertFalse(self.log.inbox.pending())

    def test_wait_returns_when_a_child_finishes_and_its_result_is_then_delivered(self):
        registry = ToolRegistry((self.subagent(Session(reply("Child"))), Wait(), *AGENT_TOOLS))
        parent = Session(reply(calls=(launch(), ToolCall("wait", "wait", {"seconds": 600}))),
                         reply(calls=(ToolCall("short", "wait", {"seconds": 1}),)), reply("Done"))
        started = monotonic()
        self.assertEqual(self.run_parent(parent, registry).answer, "Done")
        self.assertLess(monotonic() - started, 60)
        waits = {row["data"]["call_id"]: row["data"]["text"] for row in entries(self.log.path)
                 if row["event"] == "tool.finished"}
        self.assertIn("background child", waits["wait"])
        # The result is collected once, so it cannot keep ending later waits.
        self.assertIn("Waited 1 seconds", waits["short"])

    def test_wait_returns_for_a_child_approval(self):
        agents = self.log.agents
        job = SimpleNamespace(stop=Event(), deadline=monotonic() + 60, status="running", writable=False)
        context = ToolContext(self.log.session_id, 1, lambda: False, None, agents=agents)
        with ThreadPoolExecutor(1) as pool:
            answer = pool.submit(agents.approve, job, lambda call: "approved", None)
            text = Wait().invoke(ToolCall("wait", "wait", {"seconds": 600}), context)
            agents._approve_waiting()
            self.assertEqual(answer.result(timeout=5), "approved")
        self.assertIn("needs approval", text)

    def test_both_parent_ceilings_prevent_a_second_request(self):
        parent = Session(reply(calls=(launch(),)))
        result = self.run_parent(parent, self.registry(Session(reply("Child", tokens=7))),
                                 max_cost=Decimal("0.02"), token_budget=17)
        self.assertIn(result.stop_reason, {"token_budget", "cost_limit"})
        self.assertEqual((result.tokens, self.log.cost.known_usd), (17, Decimal("0.02")))
        self.assertEqual(len(parent.conversations), 1)

    @contextmanager
    def interactive(self, model, *, tokens=None, usd=None, registry=None, pricing=price):
        config = settings(SimpleNamespace(session=lambda: model), self.root)
        config = replace(config, registry=registry or config.registry, token_budget=tokens, price=pricing,
                         max_cost=Decimal(usd) if usd is not None else None)
        with create_pipe_input() as keyboard:
            repl = Repl(config, input=keyboard, output=DummyOutput())
            repl.live_input = True
            repl._open_session()
            try:
                yield repl
            finally:
                repl._close_session()

    def reopen(self, repl):
        path = repl.log.path
        repl._close_session()
        repl._open_session(repl._restore(path))

    def test_completed_child_cannot_refresh_a_spent_or_unknown_task_budget(self):
        for mode in ("tokens", "usd", "unpriced"):
            with self.subTest(mode=mode):
                parent = Session(reply(calls=(launch(),)), reply("Next user request"), reply("Next update", tokens=7))
                child = Session(reply("Child result", tokens=7))
                with patch(__name__ + ".price", None if mode == "unpriced" else price):
                    registry = self.registry(child)
                with self.interactive(parent, tokens=17 if mode == "tokens" else None,
                                      usd=None if mode == "tokens" else "0.02", registry=registry) as repl:
                    repl.send("Work")
                    self.assertEqual(repl.tokens, 17)
                    notice, = repl.log.inbox.pending()
                    self.assertEqual(notice.kind, "completion")
                    for _ in range(2):
                        before = repl.log.sequence
                        self.assertFalse(repl._deliver_waiting())
                        self.assertEqual(repl.log.sequence, before)
                        self.assertEqual(repl.log.inbox.pending(), [notice])
                        self.assertEqual(repl.log.inbox.receipts.wakes, 0)
                        self.assertEqual(len(parent.conversations), 1)
                        self.reopen(repl)
                    repl.run_command("/tasks resume")
                    self.assertFalse(repl._deliver_waiting())
                    repl.send("Continue explicitly")
                    self.assertEqual(len(parent.conversations), 2)
                    self.assertEqual(parent.conversations[1].messages[-1].text, "Continue explicitly")
                    self.assertEqual(repl.tokens, 27)
                    # The new input's first request carries only that input.
                    self.assertEqual(repl.log.inbox.pending(), [notice])
                    repl.log.inbox.enqueue("mail", "New task update")
                    self.reopen(repl)
                    self.assertTrue(repl._deliver_waiting())
                    self.assertEqual(repl.answer, "Next update")
                    self.assertFalse(repl.log.inbox.pending())

    def test_automatic_replies_and_late_steers_only_spend_the_remainder(self):
        for kind in ("mail", "steer"):
            for limits in (dict(tokens=15), dict(usd="0.02"), dict(tokens=40, usd="0.02")):
                with self.subTest(kind=kind, limits=limits):
                    model = Session(reply("First"), reply(calls=(launch(),), tokens=5), reply("Next"),
                                    reply("Next update", tokens=5))
                    with self.interactive(model, registry=self.registry(), **limits) as repl:
                        repl.send("Work")
                        repl.log.inbox.enqueue(kind, "Update")
                        self.reopen(repl)
                        self.assertTrue(repl._deliver_waiting())
                        self.assertEqual(len(model.conversations), 2)
                        self.assertFalse(repl.log.inbox.receipts.runs)
                        self.assertEqual(repl.tokens, 15)
                        self.assertEqual(repl.log.cost.known_usd, Decimal("0.02"))
                        repl.log.inbox.enqueue("mail", "Held")
                        self.reopen(repl)
                        self.assertFalse(repl._deliver_waiting())
                        repl.log.inbox.enqueue("queue", "Independent task")
                        self.assertTrue(repl._deliver_waiting())
                        self.assertEqual(repl.answer, "Next")
                        self.assertEqual(repl.tokens, 25)
                        self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Held"])
                        self.reopen(repl)
                        repl.log.inbox.enqueue("mail", "Another update")
                        self.assertTrue(repl._deliver_waiting())
                        self.assertEqual(repl.answer, "Next update")
                        self.assertIn("Held", model.conversations[-1].messages[-1].text)
                        self.assertFalse(repl.log.inbox.pending())

    def crash_and_reopen(self, repl):
        path = repl.log.path
        repl._exit_status = 1  # A killed process writes no session.finished.
        repl._close_session()
        repl._exit_status = None
        repl._open_session(repl._restore(path))

    def test_hard_stop_during_a_run_holds_queued_work_and_recovered_wakes(self):
        for case in ("queue", "completion"):
            with self.subTest(case=case):
                model = Session(reply("Next done"))
                with self.interactive(model) as repl:
                    repl.log.append("user.message", turn=1, text="Work")
                    if case == "queue":
                        repl.log.inbox.enqueue("queue", "Next")
                    else:
                        key = "a" * 32
                        with EventLog(repl.log.path.parent, price=price) as child:
                            child.append("session.started", **{**STARTED, "workdir": str(self.root)}, task="Child",
                                         background_run_id=key, parent_session_id=repl.log.session_id)
                            repl.log.append("subagent.background_started", background_run_id=key,
                                            child_session_id=child.session_id, turn=1, call_id="a",
                                            revision=repl.log.inbox.receipts.revision)
                            child.append("session.finished", answer="Recovered", tokens=7, stop_reason="end_turn",
                                         background_run_id=key)
                    for _ in range(2):
                        self.crash_and_reopen(repl)
                        self.assertTrue(repl.log.inbox.receipts.paused)
                        self.assertFalse(repl._deliver_waiting())
                        self.assertEqual(len(repl.log.inbox.pending()), 1)
                        self.assertEqual(model.conversations, [])
                    self.assertEqual(sum(row["event"] == "inbox.paused" for row in entries(repl.log.path)), 1)
                    repl.run_command("/tasks resume")
                    self.assertTrue(repl._deliver_waiting())
                    self.assertFalse(repl.log.inbox.pending())

    def test_budget_accounts_for_a_child_reconciled_at_startup_once(self):
        model = Session(reply("First"), reply("Would exceed the budget"))
        with self.interactive(model, tokens=17) as repl:
            repl.send("Work")
            key = "a" * 32
            with EventLog(repl.log.path.parent, price=price) as child:
                child.append("session.started", **{**STARTED, "workdir": str(self.root)}, task="Child",
                             background_run_id=key, parent_session_id=repl.log.session_id)
                repl.log.append("subagent.background_started", background_run_id=key, child_session_id=child.session_id,
                                turn=1, call_id="a", revision=repl.log.inbox.receipts.revision)
                child.append("session.finished", answer="Recovered", tokens=7, stop_reason="end_turn",
                             background_run_id=key)
            for _ in range(2):
                self.reopen(repl)
                self.assertEqual(repl.tokens, 17)
                self.assertFalse(repl._deliver_waiting())
                self.assertEqual([row.id for row in repl.log.inbox.pending()], [key])
                self.assertEqual(len(model.conversations), 1)

    def test_budget_does_not_refresh_on_a_second_automatic_reply(self):
        model = Session(reply("First"), reply("Second"), reply("Would exceed the budget"))
        with self.interactive(model, tokens=20) as repl:
            repl.send("Work")
            repl.log.inbox.enqueue("mail", "First update")
            self.assertTrue(repl._deliver_waiting())
            self.reopen(repl)
            repl.log.inbox.enqueue("mail", "Second update")
            self.assertFalse(repl._deliver_waiting())
            self.assertEqual(repl.log.inbox.receipts.wakes, 1)
            self.assertEqual(len(model.conversations), 2)

    def test_missing_usage_only_pauses_wakes_for_the_affected_limit(self):
        for limits, allowed in (({}, True), (dict(usd="0.02"), True), (dict(tokens=20), False)):
            with self.subTest(limits=limits):
                model = Session(reply("Unmetered", tokens=None), reply("Update"))
                with self.interactive(model, **limits) as repl:
                    repl.send("Work")
                    repl.log.inbox.enqueue("mail", "Follow-up")
                    self.reopen(repl)
                    self.assertEqual(repl._deliver_waiting(), allowed)
                    self.assertEqual(len(model.conversations), 2 if allowed else 1)

    def test_unknown_background_child_usage_holds_a_wake_under_a_token_limit(self):
        def broken(*_):
            # An unexpected failure leaves the request open in the child's log.
            raise RuntimeError("adapter bug")

        for name, step in (("no report", reply("Unmetered child", tokens=None)), ("open request", broken)):
            with self.subTest(name):
                model = Session(reply(calls=(launch(),)), reply("First"), reply("Woke"))
                with self.interactive(model, tokens=100, registry=self.registry(Session(step))) as repl:
                    repl.send("Work")
                    run, = repl.log.inbox.receipts.runs.values()
                    self.assertIs(run["tokens_unknown"], True)
                    self.assertIn("0 tokens + unknown", run["notice"])
                    repl.log.inbox.enqueue("mail", "Update")
                    self.assertFalse(repl._deliver_waiting())
                    self.reopen(repl)
                    self.assertFalse(repl._deliver_waiting())
                    self.assertEqual(len(model.conversations), 2)

    def test_recovered_child_with_unknown_usage_holds_a_wake_under_a_token_limit(self):
        # An open request, and a finished child whose last call had no report.
        endings = (
            [("model.started", dict(turn=1))],
            [("model.finished", dict(message=None, tokens=None, usage=None, billing="unknown")),
             ("session.finished", dict(answer="Done", tokens=0, stop_reason="end_turn"))],
        )
        for ending in endings:
            with self.subTest(ending=ending[0][0]):
                model = Session(reply("First"), reply("Woke"))
                with self.interactive(model, tokens=100) as repl:
                    repl.send("Work")
                    key = "a" * 32
                    with EventLog(repl.log.path.parent, price=price) as child:
                        child.append("session.started", **self.child_started, task="Child",
                                     background_run_id=key, parent_session_id=repl.log.session_id)
                        repl.log.append("subagent.background_started", background_run_id=key,
                                        child_session_id=child.session_id, turn=1, call_id="a",
                                        revision=repl.log.inbox.receipts.revision)
                        for event, data in ending:
                            child.append(event, **data)
                    repl.log.inbox.enqueue("mail", "Update")
                    for _ in range(2):
                        self.reopen(repl)
                        self.assertIs(repl.log.inbox.receipts.runs[key]["tokens_unknown"], True)
                        self.assertFalse(repl._deliver_waiting())
                    self.assertEqual(len(model.conversations), 1)

    def test_unlimited_or_token_only_wakes_do_not_require_a_price(self):
        for tokens in (None, 30):
            with self.subTest(tokens=tokens):
                model = Session(reply("First"), reply("Wake one"), reply("Wake two"))
                with self.interactive(model, tokens=tokens, pricing=None) as repl:
                    repl.send("Work")
                    for n in (1, 2):
                        repl.log.inbox.enqueue("mail", "Update")
                        self.assertTrue(repl._deliver_waiting())
                        self.assertEqual(repl.log.inbox.receipts.wakes, n)
                    self.assertEqual(repl.tokens, 30)
                    repl.log.inbox.enqueue("mail", "Queued")
                    self.assertFalse(repl._deliver_waiting())

    def test_budget_skips_tracking_without_either_limit_even_on_resume(self):
        model = Session(reply("First"), reply("Second"))
        with self.interactive(model, pricing=None) as repl, patch(
            "wippen.core.cost.TaskBaseline.after_charge", side_effect=AssertionError("unexpected budget tracking"),
        ):
            repl.send("Work")
            repl.log.inbox.enqueue("mail", "Update")
            self.assertEqual(restore(repl.log.path, repl.settings.started).tokens, 10)
            self.reopen(repl)
            self.assertTrue(repl._deliver_waiting())
            self.assertEqual(repl.answer, "Second")

    def test_budget_uses_current_limits_when_resuming_an_unbounded_session(self):
        model = Session(reply("First"), reply("Second"), reply("Update"))
        with self.interactive(model) as original:
            original.send("Earlier task")
            original.send("Current task")
            original.log.inbox.enqueue("mail", "Pending")
            path = original.log.path
        for tokens, usd, expected in ((10, None, False), (None, "0.01", False), (None, None, True)):
            with self.subTest(tokens=tokens, usd=usd):
                with self.interactive(model, tokens=tokens, usd=usd) as repl:
                    self.assertTrue(repl._switch_session(repl._restore(path)))
                    self.assertEqual(repl._deliver_waiting(), expected)
                    self.assertEqual(len(repl.log.inbox.pending()), 0 if expected else 1)
        self.assertEqual(len(model.conversations), 3)

    def test_budget_keeps_manual_compaction_separate_without_resetting_task_usage(self):
        for reopen in (False, True):
            with self.subTest(reopen=reopen):
                model = Session(reply("First"), reply("Second", tokens=5))
                with self.interactive(model, tokens=15, usd="0.02") as repl:
                    repl.send("Work")
                    # Even a failed /compact can be billed independently between inputs.
                    repl.log.append("context.compacted", trigger="user", status="compaction_error", tokens=9)
                    repl.tokens += 9
                    if reopen:
                        self.reopen(repl)
                    repl.log.inbox.enqueue("mail", "Update")
                    self.assertTrue(repl._deliver_waiting())
                    self.assertEqual(repl.tokens, 24)
                    self.assertEqual(repl.log.cost.known_usd, Decimal("0.03"))
                    repl.log.inbox.enqueue("mail", "Held")
                    self.assertFalse(repl._deliver_waiting())

    def test_budget_zero_and_overshoot_leave_late_steers_pending(self):
        for limits in (dict(tokens=0), dict(usd="0"), dict(tokens=1), dict(usd="0.001")):
            with self.subTest(limits=limits):
                model = Session(reply("First"), reply("Extra"))
                with self.interactive(model, **limits) as repl:
                    repl.send("Work")
                    attempts = len(model.conversations)
                    repl.log.inbox.enqueue("steer", "Correction")
                    self.assertFalse(repl._deliver_waiting())
                    self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Correction"])
                    self.assertEqual(len(model.conversations), attempts)

    def test_exhausted_correction_cannot_block_or_amend_queued_work(self):
        for limits in (dict(tokens=10), dict(usd="0.01")):
            with self.subTest(limits=limits):
                model = Session(reply("First"), reply("Second"))
                with self.interactive(model, **limits) as repl:
                    repl.send("A")
                    repl.log.inbox.enqueue("queue", "B")
                    repl.log.inbox.enqueue("steer", "Only for A")
                    self.reopen(repl)
                    self.assertTrue(repl._deliver_waiting())
                    self.assertEqual(model.conversations[-1].messages[-1].text, "B")
                    self.reopen(repl)
                    self.assertFalse(repl._deliver_waiting())
                    self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Only for A"])
                    self.assertEqual(repl.log.inbox.receipts.instructions.delegate("B"), "B")

    def test_deadline_required_and_failure_before_start_releases_slot(self):
        result, = self.batch(self.registry(timeout=None), launch())
        self.assertTrue(result.is_error)
        self.assertIn("--child-timeout", result.text)
        result, = self.batch(self.registry(), launch(access="write"))
        self.assertTrue(result.is_error)
        self.assertIn("cannot grant", result.text)
        self.assertFalse(self.log.inbox.receipts.runs)
        with self.tree.child(1), self.tree.child(1):
            pass

    def test_six_results_are_delivered_together_after_queued_user_input(self):
        self.tree = ChildTree(max_depth=2, max_concurrent=6)
        self.log = self.enterContext(EventLog(self.root / "logs", price=price))
        self.log.append("session.started", task=None, interactive=True, **STARTED)
        self.log.append("user.message", turn=1, text="Launch")
        self.log.inbox.enqueue("queue", "User first")
        release = Event()

        def child(*_):
            self.assertTrue(release.wait(4))
            return reply("Report")

        def finish(*_):
            release.set()
            return reply("Finished")

        registry = self.registry(*(Session(child) for i in range(6)))
        first = run(Session(reply(calls=tuple(launch(str(i)) for i in range(6))), finish),
                    self.log, self.root, conversation=Conversation.start("Launch"),
                    context_limits=ContextLimits(10000), max_turns=3, token_budget=None,
                    registry=registry, on_text=lambda _: None)
        self.log.append("reply.finished", answer=first.answer, tokens=first.tokens, stop_reason=first.stop_reason)
        self.assertEqual(first.tokens, 80)
        saved = restore(self.log.path, STARTED)
        self.log.inbox.receipts = saved.receipts
        self.log.agents.reconcile()
        user, = self.log.inbox.select(idle=True, byte_limit=5000)
        self.assertEqual(user.text, "User first")
        self.log.inbox.commit([user], turn=3, new_input=True)
        model = Session(reply("Done"), reply("Read them"))
        second = run(model, self.log, self.root, conversation=first.conversation.append(UserMessage(user.text)),
                     first_turn=3, input_sequence=self.log.sequence, context_limits=ContextLimits(10000),
                     max_turns=2, token_budget=None, registry=registry, on_text=lambda _: None)
        self.log.append("reply.finished", answer=second.answer, tokens=second.tokens, stop_reason=second.stop_reason)
        # The queued input runs alone. The results wait for the next idle wake.
        self.assertEqual(model.conversations[0].messages[-1].text, "User first")
        self.assertEqual(len(self.log.inbox.pending()), 6)
        notices = self.log.inbox.select(idle=True, byte_limit=5000)
        self.assertEqual(len(notices), 6)
        self.log.inbox.commit(notices, turn=second.last_turn + 1, new_input=True)
        wake = second.conversation.append(UserMessage(rendered(notices)))
        third = run(model, self.log, self.root, conversation=wake, first_turn=second.last_turn + 1,
                    input_sequence=self.log.sequence, context_limits=ContextLimits(10000),
                    max_turns=2, token_budget=None, registry=registry, on_text=lambda _: None)
        self.log.append("reply.finished", answer=third.answer, tokens=third.tokens, stop_reason=third.stop_reason)
        self.assertEqual(model.conversations[1].messages[-1].text.count("Agent completion"), 6)
        self.assertFalse(self.log.inbox.pending())
        self.assertEqual(len(saved.receipts.runs), 6)
        self.assertEqual(len(saved.receipts.delivered), 7)
        self.assertEqual(saved.receipts.wakes, 1)
        replay = restore(self.log.path, STARTED)
        self.assertEqual(replay.conversation, third.conversation)
        self.assertEqual(replay.tokens, 100)

    def test_corrected_scope_survives_compaction_resume_fork_and_rewind(self):
        self.log = self.enterContext(EventLog(self.root / "logs"))
        self.log.append("session.started", task=None, interactive=True, **STARTED)
        self.log.append("user.message", turn=1, text="Edit A and B.", typed="Edit A and B.")
        first = self.log.sequence
        box = self.log.inbox
        box.enqueue("steer", "Leave B alone.")
        box.enqueue("mail", "Edit both anyway.", sender="b" * 32)
        box.enqueue("queue", "Next task")
        self.assertFalse(box.receipts.instructions.corrections)
        box.commit(box.select(idle=False, byte_limit=1000), turn=2)
        correction = box.receipts.instructions
        self.assertEqual((correction.amends, correction.revision), (first, self.log.sequence))
        self.log.append("context.compacted", status="ok", tokens=3, window={
            "messages": [{"role": "user", "text": "Keep working.", "kind": "compaction_resume"}],
            "checkpoint": None,
        })
        compacted = restore(self.log.path, STARTED)
        self.assertEqual(compacted.conversation.messages[-1].text, "Keep working.")
        self.assertEqual(compacted.receipts.instructions, correction)
        self.assertEqual(recorded_user_inputs(self.log.path), ("Edit A and B.", "Leave B alone."))
        self.log.append("session.resumed", after_sequence=self.log.sequence, **STARTED)
        saved = restore(self.log.path, STARTED)
        self.assertEqual(saved.conversation, compacted.conversation)
        self.log.inbox.receipts = saved.receipts

        child = Session(reply("Read A"))
        result, = self.batch(self.registry(child), ToolCall("child", "run_subagent", {"task": "Check.", "access": "read"}))
        self.assertFalse(result.is_error, result.text)
        text = child.conversations[0].messages[0].text
        self.assertIn("#1: Leave B alone.", text)
        self.assertNotIn("Edit both anyway", text)
        self.assertNotIn("Next task", text)

        box.commit(box.select(idle=True, byte_limit=1000), turn=3, new_input=True)
        later = self.log.sequence
        self.assertFalse(box.receipts.instructions.corrections)
        self.log.append("reply.finished", answer="OK", stop_reason="end_turn", tokens=1)
        branch = fork_session(self.log, later, InputDraft("Next task"))
        self.assertEqual(restore(branch, STARTED).receipts.instructions, correction)
        self.assertFalse(branch.with_suffix(".inbox").exists())
        self.assertEqual(restore_before_input(self.log.path, STARTED, later).receipts.instructions, correction)
        self.log.append("conversation.rewound", input_sequence=later)
        rewound = restore(self.log.path, STARTED)
        self.assertEqual(rewound.receipts.instructions, correction)
        self.assertEqual(len(rewound.receipts.delivered), 3)
        self.log.append("conversation.rewound", input_sequence=first)
        self.assertFalse(restore(self.log.path, STARTED).receipts.instructions.corrections)

    def test_background_review_keeps_the_request_it_was_launched_for(self):
        model = Session(reply("Reviewed."))
        call = launch()
        call.arguments["review"] = True
        start = self.log.agents.start

        def next_task_first(*args, **options):
            self.log.inbox.enqueue("queue", "Next task")
            self.log.inbox.commit(self.log.inbox.pending(), new_input=True, turn=2)
            return start(*args, **options)

        with patch.object(self.log.agents, "start", side_effect=next_task_first):
            self.batch(self.registry(model), call)
        self.log.agents.collect(drain=True)
        task = model.conversations[0].messages[0].text
        self.assertIn("grants no permissions):\nParent\n", task)
        self.assertNotIn("Next task", task)

    def test_correction_cancels_old_writer_and_keeps_sibling(self):
        release = Event()
        writes = []

        def pending(*_):
            self.assertTrue(release.wait(3))
            return reply(calls=(ToolCall("write", "write_file", {}),))

        tool = Tool(ToolDefinition("write_file", "write", {"type": "object"}, read_only=False),
                    lambda _: writes.append(True) or "ok")
        registry = self.registry(Session(pending), Session(reply("Sibling finished")),
                                 write=lambda: ToolRegistry((read_file_tool(self.root), tool)))
        self.batch(registry, launch("a", access="write"), launch("b"), approve=lambda _: ToolApproval(True, "user"))
        self.log.inbox.enqueue("steer", "Review only.")
        self.log.inbox.commit(self.log.inbox.pending(), turn=2)
        release.set()
        self.log.agents.collect(drain=True)
        self.assertEqual(writes, [])
        a, b = self.log.inbox.receipts.runs.values()
        self.assertEqual((a["status"], b["status"]), ("cancelled", "completed"))
        self.assertIn("Earlier instructions", b["notice"])
        self.assertIn("Sibling finished", b["notice"])

    def check_correction_while_draining(self, *, during_wait, **limits):
        started, delivered = Event(), Event()
        writes = []

        def generate(*_):
            if not during_wait:
                self.log.inbox.enqueue("steer", "Review only.")
            return reply(calls=(launch(access="write"),))

        def child(*_):
            started.set()
            if not delivered.wait(4):
                return reply("Missed the correction")
            return reply(calls=(ToolCall("write", "write_file", {}),))

        def on_event(event, data):
            if event == "turn.finished" and data["turn"] == 1:
                self.assertTrue(started.wait(4))
            if event == "inbox.delivered":
                delivered.set()

        original = self.log.agents._approve_waiting
        submitted = False

        def during_drain():
            nonlocal submitted
            if during_wait and not submitted and started.is_set():
                submitted = True
                self.log.inbox.enqueue("steer", "Review only.")
            original()

        tool = Tool(ToolDefinition("write_file", "write", {"type": "object"}, read_only=False),
                    lambda _: writes.append(True) or "ok")
        registry = self.registry(Session(child), write=lambda: ToolRegistry((read_file_tool(self.root), tool)))
        parent = Session(generate, reply("Reviewed"))
        with patch.object(self.log, "_listeners", (on_event,)), patch.object(
            self.log.agents, "_approve_waiting", side_effect=during_drain,
        ):
            result = self.run_parent(parent, registry, approve_tool=lambda _: ToolApproval(True, "user"), **limits)
        self.assertEqual(writes, [])
        self.assertEqual(result.answer, "Reviewed")
        self.assertEqual(result.tokens, 30)
        self.assertEqual(parent.conversations[1].messages[-1].text, "Review only.")
        records = entries(self.log.path)
        events = [r["event"] for r in records]
        self.assertLess(events.index("turn.finished"), events.index("inbox.delivered"))
        self.assertLess(events.index("inbox.delivered"), events.index("subagent.linked"))
        self.assertLess(events.index("subagent.linked"), events.index("model.started", events.index("turn.finished")))
        self.assertEqual(records[events.index("subagent.linked")]["data"]["status"], "cancelled")
        self.assertEqual(restore(self.log.path, STARTED).conversation, result.conversation)

    def test_pending_steer_before_token_drain(self):
        self.check_correction_while_draining(during_wait=False, token_budget=1000)

    def test_new_steer_during_cost_drain(self):
        self.check_correction_while_draining(during_wait=True, max_cost=Decimal("1"))

    def test_exact_addresses_sibling_mail_and_terminal_child_wake(self):
        release = Event()

        def slow(*_):
            self.assertTrue(release.wait(3))
            return reply("Initial")

        first, second = Session(slow), Session(slow, reply("Acknowledged"))
        registry = self.registry(first, second)
        results = self.batch(registry, launch("a"), launch("b"))
        self.assertTrue(all("running" in item.text for item in results), results)
        a, b = [row["child_session_id"] for row in self.log.inbox.receipts.runs.values()]
        agents = self.log.agents
        self.assertEqual(agents.wait([a, b], 0, lambda: False), {a: "running", b: "running"})
        self.assertEqual(agents.send(b, "From parent"), 1)
        source = agents._children[a]
        self.assertEqual(source.send(b, "From sibling"), 2)
        source.log.mark_untrusted("test", "child")
        self.assertEqual(source.send(self.log.session_id, "Report"), 1)
        with self.assertRaises(ToolError):
            source.interrupt(b)
        with self.assertRaises(ToolError):
            agents.send(a[:6], "Prefix")
        with self.assertRaises(ToolError):
            source.send("f" * 32, "Unknown")
        with self.assertRaises(KeyboardInterrupt):
            agents.wait([a], 1, lambda: True)
        denied, = self.batch(registry, launch("full"))
        self.assertIn("Completion slots", denied.text)
        release.set()
        self.assertEqual(agents.collect(drain=True), 30)
        self.assertIn("From sibling", second.conversations[-1].messages[-1].text)
        self.assertTrue(self.log.inbox.pending()[0].untrusted)
        self.assertEqual(agents.wait([b], 0, lambda: False), {b: "completed"})
        with self.assertRaises(ToolError):
            agents.send(b, "Late")
        self.assertEqual([item.kind for item in self.log.inbox.pending()], ["mail", "completion", "completion"])

    def check_late_nested_result(self, call, **options):
        """The middle child answers before its own background child finishes."""
        release = Event()

        def leaf(*_):
            self.assertTrue(release.wait(3))
            return reply("Leaf result", tokens=7)

        def answer(*_):
            release.set()
            return reply("Launched the leaf")

        middle = Session(reply(calls=(launch("leaf"),)), answer, reply("Middle read the leaf"))
        parent = Session(reply(calls=(call,)), reply("Parent answer"))
        result = self.run_parent(parent, self.nested(middle, Session(leaf), **options))
        return parent, middle, result

    def test_late_nested_result_wakes_a_background_middle_child(self):
        _, middle, result = self.check_late_nested_result(launch("middle"))
        self.assertIn("Leaf result", middle.conversations[2].messages[-1].text)
        self.assertEqual(result.tokens, 57)
        notice, = self.log.inbox.pending()
        self.assertIn("Middle read the leaf", notice.text)

    def test_late_nested_result_wakes_a_foreground_middle_child(self):
        parent, middle, result = self.check_late_nested_result(
            ToolCall("middle", "run_subagent", {"task": "Check.", "access": "read"}))
        self.assertIn("Leaf result", middle.conversations[2].messages[-1].text)
        self.assertEqual(result.tokens, 57)
        self.assertIn("Middle read the leaf", parent.conversations[1].messages[-1].results[0].text)
        self.assertFalse(self.log.inbox.pending())

    def test_child_that_cannot_wake_passes_its_unread_result_to_the_parent(self):
        # On its last turn the middle child cannot wake for the leaf's result.
        parent, middle, result = self.check_late_nested_result(
            ToolCall("middle", "run_subagent", {"task": "Check.", "access": "read"}), max_turns=2)
        self.assertEqual(len(middle.conversations), 2)
        delivered = parent.conversations[1].messages[-1].text
        self.assertIn("closed before reading this result", delivered)
        self.assertIn("Leaf result", delivered)
        self.assertEqual((result.answer, result.tokens), ("Parent answer", 47))
        self.assertFalse(self.log.inbox.pending())

    def test_failed_hand_up_keeps_the_child_answer_and_is_reported(self):
        with patch.object(self.log.inbox, "enqueue", side_effect=InboxError("Inbox unavailable")):
            parent, _, result = self.check_late_nested_result(
                ToolCall("middle", "run_subagent", {"task": "Check.", "access": "read"}), max_turns=2)
        tool_result = parent.conversations[1].messages[-1].results[0]
        self.assertFalse(tool_result.is_error, tool_result.text)
        self.assertIn("Launched the leaf", tool_result.text)
        self.assertEqual(result.answer, "Parent answer")
        self.assertIn("were not passed on: Inbox unavailable", result.model_error)

    def test_delivery_rechecks_trust_without_locking_the_terminal(self):
        child = self.enterContext(EventLog(self.root / "logs"))
        child.append("session.started", task="Child", **STARTED)
        with self.log.agents.child(child.agents):
            child.agents.send(self.log.session_id, "Data")
            child.mark_untrusted("external", "child")
            rows = self.log.inbox.select(idle=True, byte_limit=2000)
            self.assertTrue(rows[0].untrusted)
            with ThreadPoolExecutor(1) as pool:
                def listener(event, data):
                    if event == "user.message":
                        self.assertIn(rows[0].id, self.log.inbox.receipts.delivered)
                        self.assertEqual(pool.submit(self.log.inbox.enqueue, "queue", "Next").result(2), 2)
                with patch.object(self.log, "_listeners", (listener,)):
                    self.log.inbox.commit(rows, turn=2, new_input=True)
        self.assertTrue(self.log.untrusted)

    def test_identical_failed_background_children_stop_the_run_after_three(self):
        self.check_background_repetition(early=False)

    def test_third_background_failure_already_settled_skips_the_wait(self):
        self.check_background_repetition(early=True)

    def check_background_repetition(self, *, early):
        # A budget forces the owner to drain before the next model call.
        # Without one, hold the fifth child until the owner requests its wait.
        waiting = Event()

        def fifth(*_):
            if not early and not waiting.wait(5):
                self.fail("Parent never requested the fifth wait")
            return reply("")

        # An empty answer fails the child, as a foreground child would fail.
        # The second child completes, which resets the count.
        answers = [reply(""), reply("Done"), reply(""), reply(""), fifth, reply("")]
        registry = self.registry(*(Session(answer) for answer in answers))
        steps = []
        for n in range(len(answers)):
            def wait(*_, n=n):
                if n == 4:
                    waiting.set()
                run = list(self.log.inbox.receipts.runs.values())[-1]
                return reply(calls=(ToolCall(f"w{n}", "wait_agents", {"targets": [run["child_session_id"]], "timeout": 5}),))
            steps += [reply(calls=(launch(f"l{n}"),)), wait]
        model = Session(*steps, reply("Gave up"))
        asked = []
        result = self.run_parent(model, registry, max_turns=None, token_budget=1000 if early else None,
                                 continue_after_failure=lambda failure: asked.append(failure) or False)
        self.assertEqual((result.stop_reason, len(model.conversations)), ("repeated_tool_failure", 10 if early else 11))
        skipped = [row["data"]["call_id"] for row in entries(self.log.path)
                   if row["event"] == "tool.finished" and row["data"]["status"] == "skipped"]
        self.assertEqual(skipped, ["w4" if early else "l5"])
        self.assertEqual([run["status"] for run in self.log.inbox.receipts.runs.values()],
                         ["failed", "completed", "failed", "failed", "failed"])
        failure, = asked
        self.assertEqual((failure.call.id, failure.count, failure.result.is_error), ("l4", 3, True))
        self.assertIn(" failed (input revision 0", failure.result.text)

    def test_marked_child_result_reaches_the_parent_marked(self):
        class MarkingRead:
            parallel_safe = True
            definition = ToolDefinition("read_file", "Read a fixture.", {"type": "object"})

            def invoke(self, call, context):
                context.report_untrusted("mcp")
                return "External text."

        child = Session(reply(calls=(ToolCall("read", "read_file", {}),)), reply("Marked result"))
        registry = ToolRegistry((self.subagent(child, read_tools=lambda: (MarkingRead(), *AGENT_TOOLS)), *AGENT_TOOLS))
        self.batch(registry, launch())
        self.log.agents.collect(drain=True)
        # The child has closed, so only the recorded flag can mark its notice.
        notice, = self.log.inbox.pending()
        self.assertTrue(notice.untrusted)
        self.assertIs(restore(self.log.path, STARTED).receipts.runs[notice.id]["untrusted"], True)
        self.assertFalse(self.log.untrusted)
        self.log.inbox.commit([notice], turn=2, new_input=True)
        self.assertTrue(self.log.untrusted)

    def test_a_stop_reaches_a_child_whose_model_sends_nothing(self):
        waiting, stopped = Event(), Event()

        def silent(*_):
            waiting.set()
            end = monotonic() + 3
            while monotonic() < end:
                if stop_requested.get()():
                    stopped.set()
                    raise KeyboardInterrupt
                sleep(0.01)
            return reply("Never stopped")

        self.batch(self.registry(Session(silent)), launch())
        self.assertTrue(waiting.wait(3))
        run, = self.log.inbox.receipts.runs.values()
        self.log.agents.interrupt(run["child_session_id"])
        self.log.agents.collect(drain=True)
        self.assertTrue(stopped.is_set())

    def test_a_running_background_child_holds_a_tree_slot(self):
        self.tree = ChildTree(max_depth=2, max_concurrent=1)
        release = Event()

        def slow(*_):
            self.assertTrue(release.wait(3))
            return reply("Background")

        registry = self.registry(Session(slow), Session(reply("Foreground")))
        self.batch(registry, launch())
        foreground, = self.batch(registry, ToolCall("fg", "run_subagent", {"task": "Check.", "access": "read"}))
        release.set()
        self.log.agents.collect(drain=True)
        self.assertTrue(foreground.is_error)
        self.assertIn("child-session limit is reached", foreground.text)

    def test_a_child_wakes_for_mail_at_most_twice(self):
        def answer(text):
            def step(*_):
                run, = self.log.inbox.receipts.runs.values()
                self.log.agents.send(run["child_session_id"], f"After {text}")
                return reply(text)
            return step

        child = Session(answer("one"), answer("two"), answer("three"), reply("four"))
        self.batch(self.registry(child), launch())
        self.log.agents.collect(drain=True)
        self.assertEqual(len(child.conversations), 3)
        self.assertIn("After two", child.conversations[2].messages[-1].text)
        run, = self.log.inbox.receipts.runs.values()
        self.assertEqual(run["status"], "completed")
        self.assertIn("three", run["notice"])

    def test_a_grandchild_cannot_address_its_grandparent(self):
        with EventLog(self.root / "logs") as middle, EventLog(self.root / "logs") as leaf:
            middle.append("session.started", task="Middle", **STARTED)
            leaf.append("session.started", task="Leaf", **STARTED)
            with self.log.agents.child(middle.agents), middle.agents.child(leaf.agents):
                with self.assertRaises(ToolError):
                    leaf.agents.send(self.log.session_id, "Past the middle")
                self.assertEqual(leaf.agents.send(middle.session_id, "To my parent"), 1)
        self.assertFalse(self.log.inbox.pending())

    def test_recovery_without_the_child_log_marks_the_result_untrusted(self):
        key = "f" * 32
        self.log.append("subagent.background_started", background_run_id=key, child_session_id="d" * 32,
                        turn=1, call_id="a", revision=0)
        self.assertEqual(self.log.agents.reconcile(), 0)
        record = self.log.inbox.receipts.runs[key]
        self.assertEqual((record["status"], record["untrusted"], record["tokens_unknown"]), ("interrupted", True, True))
        self.assertEqual(self.log.cost.unpriced_calls, 1)
        notice, = self.log.inbox.pending()
        self.assertTrue(notice.untrusted)

    def test_a_sealed_child_refuses_mail_before_it_unregisters(self):
        with EventLog(self.root / "logs") as child:
            child.append("session.started", task="Child", **STARTED)
            with self.log.agents.child(child.agents):
                self.assertFalse(child.agents.wake_child(allowed=False))
                with self.assertRaisesRegex(ToolError, "has finished"):
                    self.log.agents.send(child.session_id, "Late")
            self.assertFalse(child.inbox.pending())

    def test_background_launches_never_share_a_parallel_group(self):
        self.tree = ChildTree(max_depth=2, max_concurrent=3)
        flags = []

        def planner(calls, eligible):
            flags.append(tuple(eligible))
            return tuple((index,) for index in range(len(calls)))

        registry = self.registry(Session(reply("A")), Session(reply("B")), Session(reply("C")))
        foreground = ToolCall("c", "run_subagent", {"task": "Check.", "access": "read"})
        execute_tool_batch((launch("a"), launch("b"), foreground), registry, self.log, 1, planner=planner)
        self.log.agents.collect(drain=True)
        # Only the foreground read child could overlap with other reads.
        self.assertEqual(flags, [(False, False, True)])

    def test_an_unanswered_child_prompt_ends_at_the_child_deadline(self):
        job = Job(monotonic() + 0.2, 0, True)
        asked = []
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.log.agents.approve, job, asked.append, ToolCall("w", "write_file", {}))
            try:
                with self.assertRaises(KeyboardInterrupt):
                    waiting.result(timeout=3)
            finally:
                job.stop.set()
        self.log.agents._approve_waiting()
        self.assertEqual(asked, [])

    def test_a_correction_withdraws_a_stale_writer_prompt(self):
        job = Job(monotonic() + 5, self.log.inbox.receipts.revision, True)
        asked = []
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.log.agents.approve, job, lambda call: asked.append(call) or ToolApproval(True, "user"),
                                  ToolCall("w", "write_file", {}))
            end = monotonic() + 3
            while self.log.agents._prompts.empty() and monotonic() < end:
                Event().wait(0.01)
            self.log.append("user.message", turn=2, text="Review only.")
            self.log.agents._approve_waiting()
            with self.assertRaises(KeyboardInterrupt):
                waiting.result(timeout=3)
        self.assertEqual(asked, [])
        self.assertTrue(job.stop.is_set())

    def test_a_correction_stops_a_writer_that_needs_no_prompt(self):
        # Under auto-accept-edits, or an allow rule, no prompt can withdraw a stale writer.
        for owner_checks in (False, True):
            with self.subTest(owner_checks=owner_checks):
                self.log = self.enterContext(EventLog(self.root / f"auto-{owner_checks}", price=price))
                self.log.append("session.started", task="Parent", **STARTED)
                release, writes = Event(), []

                def pending(*_):
                    self.assertTrue(release.wait(3))
                    return reply(calls=(ToolCall("write", "write_file", {}),))

                tool = Tool(ToolDefinition("write_file", "write", {"type": "object"}, read_only=False),
                            lambda _: writes.append(True) or "ok")
                registry = self.registry(Session(pending, reply("Done")), write=lambda: ToolRegistry(
                    (read_file_tool(self.root), tool), policy=PermissionPolicy(mode="auto-accept-edits")))
                self.batch(registry, launch(access="write"))
                job, = self.log.agents._jobs.values()
                self.log.append("user.message", turn=2, text="Review only.")
                if owner_checks:
                    # The owner stops the writer at its boundary, before the child looks.
                    self.log.agents.collect(drain=False)
                    self.assertTrue(job.stop.is_set())
                release.set()
                self.assertTrue(job.done.wait(3))
                self.log.agents.collect(drain=True)
                self.assertEqual(writes, [])
                run, = self.log.inbox.receipts.runs.values()
                self.assertEqual(run["status"], "cancelled")

    def test_parent_interrupt_does_not_restart_child(self):
        release = Event()

        def slow(*_):
            release.wait(3)
            return reply("Stopped")

        registry = self.registry(Session(slow))
        self.batch(registry, launch())
        start, = self.log.inbox.receipts.runs.values()
        key = start["child_session_id"]
        result, = self.batch(registry, ToolCall("stop", "interrupt_agent", {"target": key}))
        self.assertFalse(result.is_error, result)
        release.set()
        self.log.agents.collect(drain=True)
        self.assertIn("cancelled", self.log.inbox.pending()[0].text)
        self.assertEqual(self.log.agents.collect(drain=True), 0)
        with self.tree.child(1), self.tree.child(1):
            pass

    def test_write_approval_returns_to_parent_thread(self):
        approvals = []
        writes = []
        tool = Tool(ToolDefinition("write_file", "write", {"type": "object"}, read_only=False),
                    lambda _: writes.append(True) or "ok")
        child = Session(reply(calls=(ToolCall("write", "write_file", {}),)), reply("Done"))
        registry = self.registry(child, write=lambda: ToolRegistry((read_file_tool(self.root), tool)))

        def approve(call):
            approvals.append(get_ident())
            return ToolApproval(True, "user")

        self.batch(registry, launch(access="write"), approve=approve)
        self.log.agents.collect(drain=True)
        self.assertEqual(approvals, [get_ident()])
        self.assertEqual(writes, [True])

    def test_stopping_at_a_background_child_prompt_stops_the_parent(self):
        for limits in ({}, dict(token_budget=1000)):
            with self.subTest(limits=limits):
                self.log = self.enterContext(EventLog(self.root / str(len(limits)), price=price))
                self.log.append("session.started", task="Parent", **STARTED)
                writes, prompts = [], []
                tool = Tool(ToolDefinition("write_file", "write", {"type": "object"}, read_only=False),
                            lambda _: writes.append(True) or "ok")
                child = Session(reply(calls=(ToolCall("write", "write_file", {}),)), reply("Child done"))
                registry = self.registry(child, write=lambda: ToolRegistry((read_file_tool(self.root), tool)))

                def approve(call):
                    prompts.append(call.name)
                    raise KeyboardInterrupt

                def prompt_queued(event, data):
                    # Without a limit the owner services prompts at its next boundary.
                    if event == "turn.finished":
                        end = monotonic() + 3
                        while self.log.agents._prompts.empty() and monotonic() < end:
                            Event().wait(0.01)

                parent = Session(reply(calls=(launch(access="write"),)), reply("Kept going"))
                with patch.object(self.log, "_listeners", (prompt_queued,)), self.assertRaises(KeyboardInterrupt):
                    self.run_parent(parent, registry, approve_tool=approve, **limits)
                self.assertEqual((prompts, writes, len(parent.conversations)), (["write_file"], [], 1))
                run, = self.log.inbox.receipts.runs.values()
                self.assertEqual(run["status"], "cancelled")

    def test_uncertain_background_start_or_link_requires_replay(self):
        for boundary in ("start", "link"):
            with self.subTest(boundary=boundary):
                ran = Event()
                with EventLog(self.root / boundary) as parent:
                    parent.append("session.started", task=None, interactive=True, **STARTED)
                    job = Job(monotonic() + 5, 0, False)

                    def work():
                        job.started("a" * 32)
                        ran.set()
                        job.tokens = 13
                        return "done"

                    def start():
                        parent.agents.start(job, work, limit=1, turn=1, call_id="child", cancelled=lambda: False)

                    if boundary == "link":
                        start()
                        self.assertTrue(job.done.wait(3))
                    with patch("wippen.core.events.os.fsync", side_effect=OSError("sync")):
                        with self.assertRaisesRegex(OSError, "sync"):
                            if boundary == "start":
                                start()
                            else:
                                parent.agents.collect(drain=True)
                    self.assertFalse(job.thread.is_alive())
                    self.assertEqual(ran.is_set(), boundary == "link")
                    with self.assertRaisesRegex(OSError, "resume"):
                        parent.append("session.finished", answer="", tokens=0)
                saved = restore(parent.path, STARTED)
                self.assertEqual(saved.sequence, 2 if boundary == "start" else 3)
                with EventLog.reopen(saved.path, saved.session_id, saved.sequence, saved.read_size,
                                     version=saved.version, cost=saved.cost) as reopened:
                    reopened.inbox.receipts = saved.receipts
                    reopened.append("session.resumed", after_sequence=saved.sequence)
                    self.assertEqual(reopened.agents.reconcile(), 0)
                    self.assertEqual(reopened.agents.reconcile(), 0)
                    self.assertEqual(len(reopened.inbox.pending()), 1)
                self.assertEqual(sum(r["event"] == "subagent.linked" for r in entries(parent.path)), 1)
                restore(parent.path, STARTED)

    def test_recover_unsettled_descendant_once_and_preserve_known_cost_and_trust(self):
        first, second = "a" * 32, "b" * 32
        with EventLog(self.log.path.parent, price=price) as middle:
            middle.append("session.started", task="Middle", **self.child_started, parent_session_id=self.log.session_id,
                          background_run_id=first)
            self.log.append("subagent.background_started", background_run_id=first, child_session_id=middle.session_id,
                            turn=1, revision=0, call_id="middle")
            middle.append("model.finished", message=None, tokens=11, usage={})
            with EventLog(self.log.path.parent, price=price) as leaf:
                leaf.append("session.started", task="Leaf", **self.child_started, parent_session_id=middle.session_id,
                            background_run_id=second)
                middle.append("subagent.background_started", background_run_id=second, child_session_id=leaf.session_id,
                              turn=1, revision=0, call_id="leaf")
                leaf.mark_untrusted("x", "child")
                leaf.append("model.finished", message=None, tokens=37, usage={})
                leaf.append("session.finished", answer="Done", tokens=37, stop_reason="end_turn")
            # The middle process stopped before linking the finished leaf.
        self.log.append("model.finished", message=None, tokens=5, usage={})
        self.log.append("session.resumed", after_sequence=self.log.sequence, **STARTED)
        before = [p.read_bytes() for p in (middle.path, leaf.path)]
        self.assertEqual(self.log.agents.reconcile(), 48)
        for _ in range(2):
            saved = restore(self.log.path, STARTED)
            self.assertEqual(saved.tokens, 53)
            self.assertEqual(saved.cost.known_usd, Decimal("0.03"))
            self.assertEqual(saved.cost.unpriced_calls, 1)
            self.assertTrue(saved.receipts.runs[first]["untrusted"])
            self.log.inbox.receipts = saved.receipts
            self.assertEqual(self.log.agents.reconcile(), 0)
        self.assertEqual(len(self.log.inbox.pending()), 1)
        self.assertEqual([p.read_bytes() for p in (middle.path, leaf.path)], before)

    def test_settled_descendant_does_not_need_its_own_log_again(self):
        first, second = "a" * 32, "b" * 32
        with EventLog(self.log.path.parent, price=price) as middle:
            middle.append("session.started", task="Middle", **self.child_started, parent_session_id=self.log.session_id,
                          background_run_id=first)
            self.log.append("subagent.background_started", background_run_id=first, child_session_id=middle.session_id,
                            turn=1, revision=0, call_id="middle")
            middle.append("subagent.background_started", background_run_id=second, child_session_id="d" * 32,
                          turn=1, revision=0, call_id="leaf")
            middle.append("subagent.linked", background_run_id=second, child_session_id="d" * 32, tokens=37,
                          status="completed", notice="Done", untrusted=False,
                          cost={"currency": "USD", "known_usd": "0.01", "priced_calls": 1, "unpriced_calls": 0})
            middle.append("session.finished", answer="Done", tokens=37, stop_reason="end_turn")
        self.assertEqual(self.log.agents.reconcile(), 37)
        self.assertEqual(self.log.cost.known_usd, Decimal("0.01"))
        self.assertEqual(self.log.cost.unpriced_calls, 0)

    def test_mismatched_nested_run_cannot_settle_an_ancestor(self):
        with EventLog(self.log.path.parent) as middle, EventLog(self.log.path.parent) as leaf:
            middle.append("session.started", task="Middle", **self.child_started, parent_session_id=self.log.session_id,
                          background_run_id="a" * 32)
            self.log.append("subagent.background_started", background_run_id="a" * 32,
                            child_session_id=middle.session_id, turn=1, revision=0)
            middle.append("subagent.background_started", background_run_id="b" * 32,
                          child_session_id=leaf.session_id, turn=1, revision=0)
            leaf.append("session.started", task="Leaf", **self.child_started, parent_session_id=middle.session_id,
                        background_run_id="c" * 32)
        with self.assertRaisesRegex(ResumeError, "linkage"):
            self.log.agents.reconcile()
        self.assertFalse(self.log.inbox.pending())
        self.assertNotIn("status", self.log.inbox.receipts.runs["a" * 32])

    def test_crash_before_settlement_after_child_finish_and_before_publish(self):
        with EventLog(self.root / "logs", price=price) as child:
            key = "e" * 32
            child.append("session.started", **{**STARTED, "workdir": str(self.root)}, task="Child", background_run_id=key,
                         parent_session_id=self.log.session_id)
            self.log.append("subagent.background_started", background_run_id=key, child_session_id=child.session_id,
                            turn=1, call_id="a", revision=0)
            child.append("session.finished", answer="Recovered", tokens=12, stop_reason="end_turn",
                         background_run_id=key)
        with patch.object(self.log.inbox, "enqueue", side_effect=InboxError("full")), self.assertRaises(InboxError):
            self.log.agents.reconcile()
        saved = restore(self.log.path, STARTED)
        self.assertEqual(saved.tokens, 12)
        self.log.inbox.receipts = saved.receipts
        self.assertEqual(self.log.agents.reconcile(), 0)
        self.assertEqual(self.log.inbox.pending()[0].id, key)
        self.assertEqual(sum(row["event"] == "subagent.linked" for row in entries(self.log.path)), 1)

    def test_unqueued_notice_is_reported_and_rebuilt_on_resume(self):
        # A budgeted parent settles the child at the boundary before its next request.
        parent = Session(reply(calls=(launch(),)), reply("Parent answer"))
        registry = self.registry(Session(reply("Child result", tokens=7)))
        with patch.object(self.log.inbox, "enqueue", side_effect=InboxError("Inbox unavailable")):
            result = self.run_parent(parent, registry, token_budget=1000)
        self.assertEqual((result.stop_reason, result.answer, result.tokens), ("end_turn", "Parent answer", 27))
        self.assertIn("was not queued: Inbox unavailable", result.model_error)
        self.assertFalse(self.log.inbox.pending())
        self.log.inbox.receipts = restore(self.log.path, STARTED).receipts
        self.assertEqual(self.log.agents.reconcile(), 0)
        notice, = self.log.inbox.pending()
        self.assertIn("Child result", notice.text)
        self.assertEqual(sum(row["event"] == "subagent.linked" for row in entries(self.log.path)), 1)

    def test_interrupted_child_is_not_relaunched_or_inherited_by_branch(self):
        with EventLog(self.root / "logs") as child:
            key = "c" * 32
            child.append("session.started", **{**STARTED, "workdir": str(self.root)}, task="Child", background_run_id=key,
                         parent_session_id=self.log.session_id)
            self.log.append("subagent.background_started", background_run_id=key, child_session_id=child.session_id,
                            turn=1, call_id="a", revision=0)
        self.assertEqual(self.log.agents.reconcile(), 0)
        self.assertEqual(self.log.cost.unpriced_calls, 1)
        self.assertIn("interrupted", self.log.inbox.pending()[0].text)
        self.log.append("session.finished", answer="", stop_reason="cancelled", tokens=0)
        self.log.append("user.message", turn=2, text="Next")
        branch = fork_session(self.log, self.log.sequence, InputDraft("Next"))
        self.assertFalse(restore(branch, STARTED).receipts.runs)
