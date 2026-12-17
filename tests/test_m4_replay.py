"""Script faults independently of the transition code and reopen the real journal."""

from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import test_background as background
from test_lead import assignment, decision, evidence
from test_resume import STARTED
from test_subagents import Session, entries, reply
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.ownership import TaskError
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.agent_messages import lead_tools

FIRST, SECOND = "a"*32, "b"*32
DIGEST = sha256(b"verified fixture").hexdigest()
REPORT = evidence(artifacts=[dict(path="output", sha256=DIGEST)], next="verify second root")
MAIL = "task-report " + json.dumps(dict(id="read", generation=1, proposal="result", evidence=REPORT))
# Expected owner, revision, claim count and terminal count after each operation.
TRACE = [
    ("first", FIRST, 1, 1, 0),
    ("publish", FIRST, 1, 1, 0),
    ("deliver", FIRST, 2, 1, 0),
    ("ack", FIRST, 2, 1, 0),
    ("repeat", FIRST, 2, 1, 0),
    ("handoff", None, 3, 1, 0),
    ("second", SECOND, 4, 2, 0),
    ("stale", SECOND, 4, 2, 0),
    ("late", SECOND, 5, 2, 0),
    ("complete", SECOND, 6, 2, 0),
    ("settle", None, 7, 2, 1),
    ("lost-ack", None, 7, 2, 1),
]


def reopen(stack, log):
    stack.close()
    saved = restore(log.path, STARTED)
    writer = stack.enter_context(EventLog.reopen(saved.path, saved.session_id, saved.sequence,
                                                saved.read_size, version=saved.version))
    writer.inbox.receipts = saved.receipts
    return writer


class ReplayTests(TestCase):
    def exercise(self, cut):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            log = stack.enter_context(EventLog(Path(tmp).resolve()))
            log.append("session.started", task="Check both roots", **STARTED)
            observed = []
            for index, (name, owner, revision, attempts, settlements) in enumerate(TRACE):
                if index == cut:
                    log = reopen(stack, log)
                box = log.inbox

                def commit(action, base, proposal=name, **details):
                    return box.receipts.tasks.apply(log, "read", proposal, action, base, clock=lambda: 100, **details)

                if name in ("first", "second"):
                    commit("claim", revision - 1, request="Check both roots", owner=owner, input_revision=0,
                           seconds=90, reason="check the second root")
                elif name in ("publish", "repeat"):
                    box.enqueue("mail", MAIL, identifier="d"*32, sender=FIRST)
                elif name == "deliver":
                    box.record_reports()
                elif name == "ack":
                    box.commit(box.pending(), turn=2)
                elif name == "handoff":
                    commit("handoff", 2, generation=1)
                elif name == "stale":
                    with self.assertRaises(TaskError):
                        commit("settle", 4, generation=1, outcome="wrong")
                elif name == "late":
                    commit("deliver", 4, generation=1, owner=FIRST, evidence={"late": True})
                elif name == "complete":
                    commit("deliver", 5, generation=2, owner=SECOND, evidence=evidence())
                else:
                    commit("settle", 6, proposal="settle", generation=2, outcome="verified")
                task = box.receipts.tasks.records["read"]
                changes = [r["data"]["action"] for r in entries(log.path) if r["event"] == "task.changed"]
                self.assertEqual((task.claim.owner if task.claim else None, task.revision,
                                  changes.count("claim"), changes.count("settle")),
                                 (owner, revision, attempts, settlements))
                if task.handoffs:
                    self.assertEqual(task.handoffs[0]["evidence"], REPORT)
                if revision >= 5:
                    self.assertEqual(task.late[0]["generation"], 1)
                # Include the whole next window, outstanding delivery IDs and
                # lease generation. Comparing final text alone misses divergence.
                saved = restore(log.path, STARTED)
                self.assertEqual(saved.receipts.tasks, box.receipts.tasks)
                observed.append((task, saved.conversation, tuple(box.pending()), tuple(saved.receipts.delivered)))
            log = reopen(stack, log)
            self.assertEqual(log.inbox.receipts.tasks.records["read"].accepted_revision, 6)
            self.assertEqual(list(log.inbox.receipts.delivered), ["d"*32])
            self.assertFalse(log.inbox.pending())
            return observed

    @patch("wippen.core.ownership.time", lambda: 100)
    def test_every_boundary_matches_uninterrupted(self):
        reference = self.exercise(None)
        for index, (name, *_) in enumerate(TRACE):
            with self.subTest(before=name):
                self.assertEqual(self.exercise(index), reference)

    def test_lost_receipt_expiry_and_repeated_resume(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            log = stack.enter_context(EventLog(Path(tmp).resolve()))
            log.append("session.started", task="save", **STARTED)
            tasks = log.inbox.receipts.tasks
            tasks.apply(log, "save", "attempt-1", "claim", 0, request="save", owner=FIRST,
                        input_revision=0, seconds=1, clock=lambda: 1)
            tasks.apply(log, "save", "lost", "deliver", 1, generation=1, owner=FIRST,
                        evidence=evidence(effects=["write-17"]), clock=lambda: 2)
            for now in (3, 600, 10000):
                log = reopen(stack, log)
                for action in ("retire", "claim", "settle", "renew"):
                    with self.assertRaisesRegex(TaskError, "human"):
                        log.inbox.receipts.tasks.apply(log, "save", "retry", action, 2,
                                                      generation=1, clock=lambda: now)
                self.assertEqual(log.agents.reconcile(), 0)
                self.assertEqual(log.inbox.receipts.tasks.records["save"].effects, ("write-17",))
                self.assertEqual(log.sequence, 3)


class ContainmentTests(TestCase):
    setUp = background.BackgroundTests.setUp
    subagent = background.BackgroundTests.subagent
    batch = background.BackgroundTests.batch

    def test_stop_one_reader_then_replace_explicitly(self):
        release = Event()
        both = Event()

        def stopped(*_):
            self.assertTrue(release.wait(10))
            return reply("stopped")

        def sibling(*_):
            both.set()
            self.assertTrue(release.wait(10))
            return reply("untouched sibling")

        def launch(key):
            call = assignment(id=key, proposal=key)
            return replace(call, id=key, arguments={**call.arguments, "background": True})

        tools = ToolRegistry((self.subagent(Session(stopped), Session(sibling), timeout=20, teams=True),
                              *lead_tools(True)))
        tasks = self.log.inbox.receipts.tasks
        try:
            self.batch(tools, launch("files"), launch("other"))
            self.assertTrue(both.wait(10))
            first = tasks.records["files"].claim.owner
            other = tasks.records["other"].claim.owner
            self.log.agents.interrupt(first)
        finally:
            release.set()
        self.log.agents.collect(drain=True)
        runs = {r["child_session_id"]: r for r in self.log.inbox.receipts.runs.values()}
        self.assertEqual(runs[first]["status"], "cancelled")
        self.assertIn("untouched sibling", runs[other]["notice"])
        self.batch(tools, decision("retire", 1, reason="stopped read only"))
        successor = Session(reply("checked"))
        tools = ToolRegistry((self.subagent(successor, teams=True), *lead_tools(True)))
        self.batch(tools, assignment(revision=2, proposal="replace", reason="outstanding read"))
        second = tasks.records["files"].claim.owner
        for key, sender, generation in (("files", first, 1), ("files", second, 2), ("other", other, 1)):
            report = dict(id=key, generation=generation, proposal="report", evidence=evidence())
            self.log.inbox.enqueue("mail", "task-report " + json.dumps(report), sender=sender)
        self.log.inbox.record_reports()
        for key, generation, revision in (("files", 2, 5), ("other", 1, 2)):
            self.batch(tools, decision("settle", revision, generation=generation, id=key,
                                       proposal="finish_" + key, outcome="done"))
            self.assertEqual(tasks.records[key].outcome, "done")
        self.assertEqual(tasks.records["files"].late[0]["owner"], first)
        self.assertEqual(tasks.records["other"].owners, (other,))
        self.assertEqual(self.log.agents.collect(drain=True), 0)
