import json
from unittest import TestCase

import test_background as background
from bench.request_prefix import HISTORY
from test_request_prefix import adapter, response
from test_subagents import Session, reply, entries
from wippen.core.messages import Conversation, ToolCall
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.agent_messages import AGENT_TOOLS, lead_tools
from wippen.tools.subagents import CHILD_EXECUTION


def assignment(**args):
    return ToolCall("assign", "run_subagent", dict(task="Check files", access="read", assignment={
        "id": "files", "revision": 0, "seconds": 90, "proposal": "first", **args}))


def decision(action, revision=2, **args):
    return ToolCall(action, "wait_agents", dict(targets=[], timeout=0, decision={
        "id": "files", "action": action, "proposal": action, "revision": revision, "generation": 1, **args}))


class LeadTests(TestCase):
    setUp = background.BackgroundTests.setUp
    subagent = background.BackgroundTests.subagent
    batch = background.BackgroundTests.batch
    run_parent = background.BackgroundTests.run_parent

    def registry(self, *models, teams=True):
        return ToolRegistry((self.subagent(*models, teams=teams), *lead_tools(teams)))

    def worker(self, evidence):
        def send(*_):
            report = dict(id="files", generation=1, proposal="item", evidence=evidence)
            return reply(calls=(ToolCall("evidence", "send_message", dict(
                target=self.log.session_id, text="task-report " + json.dumps(report))),))
        return Session(send, reply("Short report"))

    def test_assignment_delivery_acceptance_and_replay(self):
        child = self.worker({"observations": "found"})
        lead = Session(reply(calls=(assignment(),)), reply(calls=(decision("settle", outcome="checked"),)),
                       reply("done"))
        result = self.run_parent(lead, self.registry(child))
        self.assertEqual(result.answer, "done")
        task = self.log.inbox.receipts.tasks.records["files"]
        self.assertEqual(task.outcome, "checked", lead.conversations[-1])
        self.assertIn("generation 1", child.conversations[0].messages[0].text)
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks.records["files"], task)
        rows = entries(self.log.path)
        self.assertEqual([r["data"]["action"] for r in rows if r["event"] == "task.changed"],
                         ["claim", "deliver", "settle"])
        self.assertEqual(result.tokens, 50)

    def test_lost_ack_does_not_dispatch_again(self):
        child = Session(reply("done"))
        registry = self.registry(child)
        first, duplicate = self.batch(registry, assignment(), assignment())
        self.assertFalse(first.is_error, first.text)
        self.assertIn("No new dispatch", duplicate.text)
        self.assertEqual(len(child.conversations), 1)
        refused, = self.batch(registry, decision("settle", 1, outcome="done"))
        self.assertTrue(refused.is_error)
        self.assertIsNone(self.log.inbox.receipts.tasks.records["files"].outcome)

    def test_disabled_and_unrelated_mail(self):
        result, = self.batch(self.registry(teams=False), assignment())
        self.assertTrue(result.is_error)
        self.assertFalse(self.log.inbox.receipts.tasks.records)
        self.batch(self.registry(Session(reply("done"))), assignment())
        box = self.log.inbox
        box.enqueue("mail", 'task-report {"id":"files","generation":1,"proposal":"x","evidence":{"ok":1}}',
                    sender="b"*32)
        box.commit(box.pending(), turn=2)
        self.assertIsNone(box.receipts.tasks.records["files"].delivery)

    def test_four_wire_bodies(self):
        # The pre-option fixture uses the original static declarations, including
        # background and write access. The lead branch must preserve the same bytes.
        legacy = sorted([CHILD_EXECUTION, *(t.definition for t in AGENT_TOOLS)], key=lambda t: t.name)
        def declarations(enabled):
            return ToolRegistry((self.subagent(teams=enabled, write=lambda: None), *lead_tools(enabled))).definitions

        for protocol in HISTORY:
            bodies = []
            def handle(request):
                bodies.append(request.content)
                return response(protocol, False)
            client, prototype = adapter(protocol, handle)
            self.addCleanup(client.close)
            for tools in (legacy, declarations(False), declarations(True)):
                session = type(prototype)(client, prototype._model, "Stable instructions", 512, tools=tools)
                session.prepare(Conversation.start("Check files"), allow_tools=True).send(lambda: None, lambda _: None)
            previous, disabled, enabled = bodies
            self.assertEqual(previous, disabled)
            self.assertGreater(len(enabled), len(previous))
            self.assertIn(b"assignment", enabled)
            self.assertIn(b"decision", enabled)
