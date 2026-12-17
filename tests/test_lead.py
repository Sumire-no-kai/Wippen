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


def evidence(**overrides):
    return dict(covered="all", observations="found", artifacts=[], effects=[], next="finish",
                checks=[dict(criterion="config", conditions="fresh start", status="passed", reason="read back")]) | overrides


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
        child = self.worker(evidence())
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

    def test_handoff_verifies_read_permissions_and_exact_file(self):
        from hashlib import sha256
        from wippen.safety.policy import PermissionPolicy, Rule
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        (self.root / "ok").write_bytes(b"verified")
        (self.root / "blocked").write_bytes(b"verified")
        digest = sha256(b"verified").hexdigest()
        artifacts = [dict(path=path, sha256=digest) for path in ("ok", "blocked", "missing", "../outside")]
        artifacts.append(dict(path="ok", sha256="0"*64))
        report = evidence(artifacts=artifacts, next="Read the remaining files")
        registry, _ = builtin_registry(
            Workspace(self.root), self.log, extra_tools=(self.subagent(self.worker(report), teams=True), *lead_tools(True)),
            policy=PermissionPolicy(rules=(Rule("read_file", "deny", self.root / "blocked"),)))
        self.batch(registry, assignment())
        result, = self.batch(registry, decision("handoff"))
        self.assertFalse(result.is_error, result.text)
        task = self.log.inbox.receipts.tasks.records["files"]
        self.assertEqual(task.handoffs[0]["evidence"], report)
        self.assertEqual(len(task.gaps), 4, task.gaps)
        self.assertIn("digest mismatch", task.gaps[-1])
        self.assertFalse(self.log.file_versions)

    def test_short_report_steer_and_stopped_successor(self):
        box = self.log.inbox
        first = self.worker(evidence(next="check cold start"))
        self.batch(self.registry(first), assignment())
        box.enqueue("steer", "Check the second workspace too.")
        box.commit(box.pending(), turn=2)
        result, = self.batch(self.registry(), decision("settle", outcome="accepted"))
        self.assertIn("corrected the request", result.text)
        self.assertIsNone(box.receipts.tasks.records["files"].outcome)
        self.batch(self.registry(), decision("handoff", 3))
        second = Session(reply("stopped"))
        self.batch(self.registry(second), assignment(revision=4, proposal="second", reason="continued"))
        prompt = second.conversations[0].messages[0].text
        for text in ("Original user request:\nParent", "Check the second workspace too.", "check cold start"):
            self.assertIn(text, prompt)
        self.batch(self.registry(), decision("retire", 5, generation=2, reason="No effects found"))
        third = Session(reply("recovered"))
        self.batch(self.registry(third), assignment(revision=6, proposal="third", reason="finish checks"))
        prompt = third.conversations[0].messages[0].text
        self.assertIn("Later work is unknown", prompt)
        self.assertIn("check cold start", prompt)

    def test_delivery_supersedes_old_verdict_and_missing_checks_stay_open(self):
        self.batch(self.registry(self.worker(evidence())), assignment())
        box = self.log.inbox
        owner = box.receipts.tasks.records["files"].claim.owner
        report = dict(id="files", generation=1, proposal="second", evidence=evidence(checks=[]))
        for _ in range(2):
            box.enqueue("mail", "task-report " + json.dumps(report), sender=owner)
        result, = self.batch(self.registry(), decision("settle", outcome="first"))
        self.assertIn("Stale", result.text)
        result, = self.batch(self.registry(), decision("settle", 3, proposal="later", outcome="second"))
        self.assertIn("No checks", result.text)
        self.assertIsNone(box.receipts.tasks.records["files"].outcome)

    def test_correction_after_acceptance_marks_it_stale_without_resettling(self):
        box = self.log.inbox
        self.batch(self.registry(self.worker(evidence())), assignment())
        self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertEqual(box.receipts.tasks.records["files"].accepted_revision, 2)
        box.enqueue("steer", "Also test the previous version")
        box.commit(box.pending(), turn=2)
        task = box.receipts.tasks.records["files"]
        self.assertTrue(task.stale)
        self.assertEqual(task.outcome, "ok")
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks.records["files"], task)

    def test_a_new_prompt_does_not_block_finished_work(self):
        box = self.log.inbox
        self.batch(self.registry(self.worker(evidence(effects=["receipt-9"]))), assignment())
        box.record_reports()
        box.receipts.tasks.apply(self.log, "files", "human/1", "resolve", 2, effect="receipt-9",
                                 decision="applied", proof="seen")
        # The person has to type something before the lead can go on.
        self.log.append("user.message", turn=5, text="I checked it, continue.", typed="I checked it, continue.")
        result, = self.batch(self.registry(), decision("settle", 3, outcome="done"))
        self.assertFalse(result.is_error, result.text)
        box.enqueue("steer", "Amends the new prompt only")
        box.commit(box.pending(), turn=6)
        self.assertFalse(box.receipts.tasks.records["files"].stale)

    def test_refused_launch_releases_the_claim(self):
        from wippen.core.tool_registry import ToolApproval
        call = ToolCall("edit", "run_subagent", dict(task="Edit", access="write", assignment={
            "id": "files", "revision": 0, "seconds": 90, "proposal": "first"}))
        result, = self.batch(self.registry(), call, approve=lambda _: ToolApproval(True, "user"))
        self.assertIn("cannot grant", result.text)
        self.log.agents.reconcile()
        task = self.log.inbox.receipts.tasks.records["files"]
        self.assertEqual((task.claim, task.effects, task.waiting_slot), (None, (), False))
        self.assertIn("Not started", task.gaps[0])
        child = self.worker(evidence())
        self.batch(self.registry(child), assignment(revision=2, proposal="second", reason="Read instead"))
        self.assertEqual(self.log.inbox.receipts.tasks.records["files"].claim.generation, 2)

    def test_reused_proposal_is_an_error_and_unsettled_tasks_can_be_listed(self):
        self.batch(self.registry(self.worker(evidence())), assignment())
        result, = self.batch(self.registry(), decision("settle", proposal="first", outcome="done"))
        self.assertTrue(result.is_error)
        self.assertIn("Choose a new ID", result.text)
        listing = ToolCall("list", "wait_agents", dict(targets=[], timeout=0, decision={"action": "inspect"}))
        result, = self.batch(self.registry(), listing)
        row, = json.loads(result.text)["unsettled"]
        self.assertEqual((row["id"], row["revision"], row["generation"]), ("files", 2, 1))
        drop = ToolCall("drop", "wait_agents", dict(targets=[], timeout=0, decision=dict(
            id="files", action="drop", revision=2, proposal="drop", reason="Not needed")))
        result, = self.batch(self.registry(), drop)
        self.assertFalse(result.is_error, result.text)
        result, = self.batch(self.registry(), listing)
        self.assertEqual(json.loads(result.text)["unsettled"], [])

    def test_read_only_owner_needs_no_digest_of_its_own(self):
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        for name in ("read", "changed", "unread"):
            (self.root / name).write_bytes(b"first")
        report = evidence(artifacts=[{"path": name} for name in ("read", "changed", "unread")])
        text = "task-report " + json.dumps(dict(id="files", generation=1, proposal="item", evidence=report))
        worker = Session(
            reply(calls=tuple(ToolCall(name, "read_file", {"path": name}) for name in ("read", "changed"))),
            reply(calls=(ToolCall("evidence", "send_message", dict(target=self.log.session_id, text=text)),)),
            reply("done"))

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        owner = self.subagent(worker, teams=True, read_tools=lambda: registry(*AGENT_TOOLS))
        tools = registry(owner, *lead_tools(True))
        self.batch(tools, assignment())
        (self.root / "changed").write_bytes(b"second")
        result, = self.batch(tools, decision("handoff"))
        self.assertFalse(result.is_error, result.text)
        task = self.log.inbox.receipts.tasks.records["files"]
        self.assertEqual([row["path"] for row in task.handoffs[0]["verified"]], ["read"])
        self.assertEqual(len(task.handoffs[0]["verified"][0]["sha256"]), 64)
        changed, unread = task.gaps
        self.assertIn("Artifact 2 digest mismatch", changed)
        self.assertIn("Artifact 3 has no digest", unread)

    def test_human_hold_json_and_narrow_terminal(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from prompt_toolkit.utils import get_cwidth
        from wippen.cli import _one_shot_json
        from wippen.repl.session import _tasks
        from wippen.tools.builtins import SessionTodos

        effect = "receipt " + "未确认" * 30 + "\x1b[1m"
        self.run_parent(Session(reply(calls=(assignment(),)), reply("check")),
                        self.registry(self.worker(evidence(effects=[effect]))))
        self.log.inbox.receipts = restore(self.log.path, background.STARTED).receipts
        args = (self.log, SessionTodos(self.log), "check", "end_turn", 50)
        original = _one_shot_json(*args)
        result = json.loads(_one_shot_json(*args, teams=True))
        self.assertEqual(result.pop("waiting_tasks"), {"files": [effect]})
        self.assertEqual(json.dumps(result), original)
        held, = self.batch(self.registry(), decision("settle", outcome="complete"))
        self.assertIn("human reconciliation", held.text)
        repl = SimpleNamespace(log=self.log, display=Mock(), _composer=None, _columns=lambda: 80)
        _tasks(repl, "")
        rows = [call.args[0] for call in repl.display.notice.call_args_list]
        self.assertIn("waiting for a person", " ".join(rows))
        self.assertNotIn("\x1b", "".join(rows))
        self.assertTrue(all(get_cwidth(line) <= 76 for line in rows))
        for value in ("resolve files 1 1 applied proof", "resolve files 2 1 applied"):
            _tasks(repl, value)
            self.assertTrue(self.log.inbox.receipts.tasks.records["files"].effects)
        _tasks(repl, "resolve files 2 1 applied Receipt 42")
        resolved = restore(self.log.path, background.STARTED).receipts.tasks.records["files"]
        self.assertFalse(resolved.effects)
        self.assertEqual(resolved.resolutions[0]["proof"], "Receipt 42")
        self.assertEqual(len(resolved.owners), 1)

    def test_unpaired_writer_operation_requires_a_person_even_after_expiry(self):
        from wippen.core.events import EventLog
        from wippen.core.task_effects import check_holds
        tasks = self.log.inbox.receipts.tasks
        with EventLog(self.log.path.parent) as writer:
            writer.append("session.started", parent_session_id=self.log.session_id)
            tasks.apply(self.log, "save", "first", "claim", 0, owner=writer.session_id, request="save",
                        writable=True, input_revision=0, seconds=1, clock=lambda: 0)
            writer.append("tool.started", name="run_command", call_id="op")
        check_holds(self.log)
        effect, = tasks.records["save"].effects
        tasks.apply(self.log, "save", "human", "resolve", 2, decision="applied", proof="ledger", effect=effect)
        check_holds(self.log)
        self.assertFalse(tasks.records["save"].effects)

    def test_slot_is_not_an_automatic_retry(self):
        from wippen.repl.team_view import lines
        with self.tree.child(1), self.tree.child(1):
            result, = self.batch(self.registry(), assignment())
        self.assertTrue(result.is_error)
        self.assertIn("execution slot", " ".join(lines(self.log, 80)))
        self.assertIsNone(self.log.inbox.receipts.tasks.records["files"].claim)
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks.records["files"].revision, 2)

    def test_view_distinguishes_answer_and_approval(self):
        from wippen.core.background import Job
        from wippen.repl.team_view import lines
        log = self.log
        owner = "b"*32
        log.inbox.receipts.tasks.apply(log, "files", "claim", "claim", 0, owner=owner, seconds=60,
                                       input_revision=0, request="Check")
        job = Job(100, 0, False, child_id=owner)
        log.agents._jobs[owner] = job
        try:
            job.requesting = True
            self.assertIn("waiting for an answer", " ".join(lines(log, 80)))
            job.status = "waiting for approval"
            view = list(lines(log, 80))
            self.assertIn("waiting for approval", " ".join(view))
            self.assertLessEqual(len(view), 3)
        finally:
            del log.agents._jobs[owner]

    def test_reused_tool_id_cannot_clear_an_earlier_unknown_result(self):
        from wippen.core.events import EventLog
        from wippen.core.task_effects import check_holds
        tasks = self.log.inbox.receipts.tasks
        with EventLog(self.log.path.parent) as writer:
            writer.append("session.started", parent_session_id=self.log.session_id)
            tasks.apply(self.log, "save", "first", "claim", 0, owner=writer.session_id, request="save",
                        writable=True, input_revision=0, seconds=60)
            writer.append("tool.started", turn=1, name="run_command", call_id="same")
            writer.append("tool.finished", turn=1, call_id="same", status="completed", outcome="unknown")
            writer.append("tool.started", turn=2, name="read_file", call_id="same")
            writer.append("tool.finished", turn=2, call_id="same", status="completed")
        check_holds(self.log)
        self.assertEqual(tasks.records["save"].effects, ("Unknown result at owner record 3",))
