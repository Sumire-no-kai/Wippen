import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import patch

import test_background as background
from bench.request_prefix import HISTORY
from test_request_prefix import adapter, response
from test_subagents import Session, reply, entries
from wippen.core.messages import Conversation, ToolCall
from wippen.core.sessions import restore
from wippen.core.task_effects import check_holds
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

    def send(self, text, target=None):
        return reply(calls=(ToolCall("send", "send_message", dict(target=target or self.log.session_id, text=text)),))

    def results(self):
        """What the tools told the child that started last."""
        child = [row["data"]["child_session_id"] for row in entries(self.log.path) if row["event"] == "subagent.linked"][-1]
        return [row["data"] for row in entries(self.log.path.with_name(child + ".jsonl")) if row["event"] == "tool.finished"]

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

    def audited(self, *steps, nested=(), link="subagent.linked"):
        """Holds raised for a writer whose journal holds these commands."""
        from wippen.core.events import EventLog
        def record(log, steps):
            for index, (arguments, status, extra) in enumerate(steps):
                log.append("tool.started", turn=index, call_id="same", name="run_command", arguments=arguments)
                if status:
                    log.append("tool.finished", turn=index, call_id="same", status=status, text="", **extra)

        key = f"t{len(self.log.inbox.receipts.tasks.records)}"
        with EventLog(self.log.path.parent) as writer:
            writer.append("session.started", parent_session_id=self.log.session_id)
            self.log.inbox.receipts.tasks.apply(self.log, key, key, "claim", 0, owner=writer.session_id, request="save",
                                                writable=True, input_revision=0, seconds=60)
            record(writer, steps)
            if nested:
                with EventLog(self.log.path.parent) as child:
                    child.append("session.started", parent_session_id=writer.session_id)
                    record(child, nested)
                writer.append(link, child_session_id=child.session_id, tokens=1)
        check_holds(self.log)
        return self.log.inbox.receipts.tasks.records[key].effects

    def test_a_timed_out_command_needs_a_person_even_after_a_rerun(self):
        push = {"command": "git push", "timeout_seconds": 1}
        stopped = push, "completed", {"is_error": True, "failure": "command_timeout"}
        for later in ((), ((push | {"timeout_seconds": 90}, "completed", {}),),
                      ((push | {"timeout_seconds": 90}, "completed", {"is_error": True, "failure": "command_failed"}),)):
            effect, = self.audited(stopped, *later)
            self.assertIn("timed out at owner record 3", effect)
        self.assertEqual(len(self.audited(stopped, stopped)), 2)
        # Only a command that really started can have done something.
        self.assertEqual(self.audited((push, "completed", {"is_error": True, "failure": "sandbox_startup_failed"})), ())

    def test_the_audit_includes_children_of_the_owner(self):
        done = {"command": "make"}, "completed", {}
        self.assertEqual(self.audited(done, nested=[done]), ())
        for step in (({"command": "make"}, None, {}), ({"command": "make"}, "completed", {"outcome": "unknown"}),
                     ({"command": "make"}, "completed", {"is_error": True, "failure": "command_timeout"})):
            for link in ("subagent.linked", "subagent.background_started"):
                effect, = self.audited(done, nested=[step], link=link)
                self.assertRegex(effect, "^Child [0-9a-f]{8}: ")

    def test_corrections_reach_every_later_owner(self):
        box, tasks = self.log.inbox, self.log.inbox.receipts.tasks

        def steer(text, turn):
            box.enqueue("steer", text)
            box.commit(box.pending(), turn=turn)

        def prompt(text, turn):
            self.log.append("reply.finished", answer="ok", tokens=1, stop_reason="end_turn")
            self.log.append("user.message", turn=turn, text=text, typed=text)

        def assign(revision, proposal):
            model = Session(reply("stopped"))
            result, = self.batch(self.registry(model), assignment(revision=revision, proposal=proposal, reason="next"))
            self.assertFalse(result.is_error, result.text)
            return model.conversations[0].messages[0].text

        def retire(revision, generation):
            self.batch(self.registry(), decision("retire", revision, proposal=f"retire{generation}",
                                                 generation=generation, reason="No effects found"))

        steer("Before the first owner", 2)
        self.assertEqual(assign(0, "one").count("Before the first owner"), 1)
        steer("While it worked", 3)
        self.assertLess(tasks.records["files"].claim.messages, len(tasks.records["files"].messages))
        retire(1, 1)
        steer("Between two owners", 4)
        prompt("Now the second prompt", 5)
        steer("To the second prompt", 6)
        said = ("Before the first owner", "While it worked", "Between two owners", "Now the second prompt")
        second = assign(2, "two")
        self.assertEqual([second.count(text) for text in (*said, "To the second prompt")], [1] * 5)
        retire(3, 2)
        prompt("Unrelated question", 7)
        steer("About the question only", 8)
        self.assertNotIn("About the question only", str(tasks.records["files"].messages))
        third = assign(4, "three")
        for text in (*said, "To the second prompt", "Unrelated question", "About the question only"):
            self.assertEqual(third.count(text), 1, text)
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks, tasks)

    def interactive(self, text):
        """A session with a prompt instead of a one-shot task."""
        from wippen.core.events import EventLog

        self.log = self.enterContext(EventLog(self.root / "logs"))
        self.log.append("session.started", task=None, interactive=True, **background.STARTED)
        self.log.append("user.message", turn=1, text=text, typed=text)

    def reload(self):
        self.log.inbox.receipts = restore(self.log.path, background.STARTED).receipts
        return self.log.inbox.receipts.tasks

    def test_a_successor_after_a_rewind_reads_the_messages_in_their_order(self):
        self.interactive("The request")
        box = self.log.inbox

        def steer(text, turn):
            box.enqueue("steer", text)
            box.commit(box.pending(), turn=turn)

        def assign(number):
            model = Session(reply("stopped"))
            self.batch(self.registry(model), assignment(revision=2 * number - 2, proposal=f"assign{number}", reason="next"))
            self.batch(self.registry(), decision("retire", 2 * number - 1, proposal=f"retire{number}", generation=number,
                                                 reason="No effects found"))
            return model.conversations[0].messages[0].text

        assign(1)
        steer("Use red", 2)
        self.log.append("reply.finished", answer="ok", tokens=1, stop_reason="end_turn")
        self.log.append("user.message", turn=3, text="Use blue", typed="Use blue")
        second_input = self.log.sequence
        steer("Include tests", 4)
        said = ("The request", "Use red", "Use blue", "Include tests")
        for number in (2, 3):
            with self.subTest(number=number):
                brief = assign(number)
                self.assertEqual([brief.count(text) for text in said], [1] * 4)
                self.assertEqual(sorted(said, key=brief.index), list(said))
            self.log.append("reply.finished", answer="ok", tokens=1, stop_reason="end_turn")
            if number == 2:
                self.log.append("conversation.rewound", input_sequence=second_input)
                self.reload()

    def test_a_correction_blocks_an_owner_from_an_older_log(self):
        def claim(number, revision):
            # Written before a claim recorded its input and the user's messages.
            self.log.inbox.receipts.tasks.apply(
                self.log, "files", f"claim{number}", "claim", revision, request="Inspect A", seconds=90,
                input_revision=self.log.inbox.receipts.revision, owner=str(number) * 32, reason="next")
            self.log.inbox.receipts.tasks.apply(self.log, "files", f"report{number}", "deliver", revision + 1,
                                                generation=number, owner=str(number) * 32, evidence=evidence())

        def steer(text, turn):
            self.log.inbox.enqueue("steer", text)
            self.log.inbox.commit(self.log.inbox.pending(), turn=turn)

        def settle(revision, generation):
            result, = self.batch(self.registry(), decision("settle", revision, generation=generation, outcome="ok",
                                                           proposal=f"settle{revision}"))
            self.assertTrue(result.is_error, result.text)
            return result

        self.interactive("Inspect A")
        steer("Known to the first owner", 2)
        claim(1, 0)
        self.assertEqual(self.reload().records["files"].claim.messages, 1)
        steer("Include B", 3)
        self.log.append("reply.finished", answer="ok", tokens=1, stop_reason="end_turn")
        self.reload()
        self.assertRegex(settle(2, 1).text, "^Unsettled.*corrected the request")
        # An older successor under a later prompt was never told what the user had said before.
        self.batch(self.registry(), decision("retire", 3, reason="No effects found"))
        self.log.append("user.message", turn=4, text="Go on", typed="Go on")
        claim(2, 4)
        self.reload()
        self.assertRegex(settle(6, 2).text, "^Unsettled.*older log does not show")

    def test_a_tracked_review_reads_the_request_once(self):
        for tracked in (True, False):
            model = Session(reply("done"))
            call = assignment()
            arguments = {**call.arguments, "review": True}
            if not tracked:
                del arguments["assignment"]
            self.batch(self.registry(model), ToolCall("review", "run_subagent", arguments))
            brief = model.conversations[0].messages[0].text
            self.assertEqual(brief.count("\nParent\n"), 1, brief)
            self.assertIn("Then compare the original request with the parent brief.", brief)

    def test_a_correction_marks_only_work_of_its_own_input_stale(self):
        box, tasks = self.log.inbox, self.log.inbox.receipts.tasks
        self.batch(self.registry(self.worker(evidence())), assignment())
        self.batch(self.registry(), decision("settle", outcome="ok"))
        self.log.append("user.message", turn=5, text="Next", typed="Next")
        box.enqueue("steer", "About the next prompt")
        box.commit(box.pending(), turn=6)
        self.assertFalse(tasks.records["files"].stale)

    def test_a_report_counts_what_its_owner_had_seen_by_then(self):
        from wippen.core.events import EventLog
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        path = self.root / "X.md"  # Recorded in lower case where the file system ignores case.
        (self.root / "other").write_text("Unrelated")
        look = reply(calls=(ToolCall("look", "read_file", {"path": "other"}),))
        report = evidence(artifacts=[{"path": "./X.md"}])
        text = "task-report " + json.dumps(dict(id="files", generation=1, proposal="item", evidence=report))

        def read(key, content=None):
            def step(*_):
                if content is not None:
                    path.write_text(content)
                return reply(calls=(ToolCall(key, "read_file", {"path": "X.md"}),))
            return step

        def send(key, target=None):
            return reply(calls=(ToolCall(key, "send_message", dict(target=target or self.log.session_id, text=text)),))

        peer = self.enterContext(EventLog(self.log.path.parent))
        peer.append("session.started", task="Peer", **background.STARTED)
        self.enterContext(self.log.agents.child(peer.agents))

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        for index, (steps, revision, accepted) in enumerate((
            ((read("a", "one"), send("r")), 2, True),
            ((read("a", "one"), send("r"), send("again")), 2, True),
            ((read("a", "one"), send("r"), read("b", "two")), 2, False),
            # The owner looked again and stands by the same report. The lead has to decide anew.
            ((read("a", "one"), send("r"), read("b", "two"), send("again")), 3, True),
            ((read("a", "one"), send("r"), read("b", "two"), send("s"), read("c", "one"), send("t")), 4, True),
            # A file that the report does not name changes nothing.
            ((read("a", "one"), send("r"), look, send("again")), 2, True),
            ((read("a", "one"), look, send("r"), read("b", "two"), send("again")), 3, True),
            # What it told a sibling is not evidence for the lead.
            ((read("a", "one"), send("r"), read("b", "two"), send("peer", peer.session_id)), 2, False),
            ((send("r"), read("a", "one")), 2, False),
        )):
            with self.subTest(index=index):
                self.log.inbox.receipts.tasks.records.clear()
                self.log.inbox.receipts.tasks.reports.clear()
                owner = self.subagent(Session(*steps, reply("done")), teams=True, read_tools=lambda: registry(*AGENT_TOOLS))
                tools = registry(owner, *lead_tools(True))
                self.batch(tools, assignment(proposal=f"assign{index}"))
                self.log.inbox.record_reports()
                self.assertEqual(self.log.inbox.receipts.tasks.records["files"].revision, revision)
                result, = self.batch(tools, decision("settle", revision, proposal=f"settle{index}", outcome="ok"))
                self.assertEqual(result.is_error, not accepted, result.text)

    @skipIf(sys.platform == "win32", "Creating a link needs a privilege on Windows.")
    def test_a_link_to_another_file_needs_a_new_report(self):
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        for name in ("a", "b"):
            (self.root / name).write_text("The same words")
        link = self.root / "x"
        link.symlink_to("a")

        def read(path):
            return reply(calls=(ToolCall(path, "read_file", {"path": path}),))

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        def send(*_):
            return reply(calls=(ToolCall("send", "send_message", dict(
                target=self.log.session_id, text="task-report " + json.dumps(dict(
                    id="files", generation=1, proposal="item", evidence=evidence(artifacts=[{"path": "x"}]))))),))

        # The owner also knew the other file, but not as the one it reports.
        owner = Session(read("b"), read("x"), send, reply("done"))
        tools = registry(self.subagent(owner, teams=True, read_tools=lambda: registry(*AGENT_TOOLS)), *lead_tools(True))
        self.batch(tools, assignment())
        link.unlink()
        link.symlink_to("b")
        result, = self.batch(tools, decision("settle", outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Artifact 1 now leads to another file")
        link.unlink()
        link.symlink_to("a")
        result, = self.batch(tools, decision("settle", 3, proposal="again", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    @skipIf(sys.platform == "win32", "Creating a link needs a privilege on Windows.")
    def test_an_explicit_digest_does_not_hide_a_change_of_directory_target(self):
        from hashlib import sha256
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        for name in ("a", "b"):
            (self.root / name).mkdir()
            (self.root / name / "notes").write_bytes(b"same")
        link = self.root / "work"
        link.symlink_to("a", target_is_directory=True)
        digest = sha256(b"same").hexdigest()
        report = evidence(artifacts=[dict(path="./work/notes", sha256=digest)])
        text = "task-report " + json.dumps(dict(id="files", generation=1, proposal="item", evidence=report))
        read = reply(calls=tuple(ToolCall(key, "read_file", {"path": path})
                                 for key, path in (("r", "work/notes"), ("other", "b/notes"))))
        send = reply(calls=(ToolCall("send", "send_message", dict(target=self.log.session_id, text=text)),))

        def switch(*_):
            link.unlink()
            link.symlink_to("b", target_is_directory=True)
            return read

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        worker = Session(read, send, switch, send, reply("done"))
        tools = registry(self.subagent(worker, teams=True, read_tools=lambda: registry(*AGENT_TOOLS)), *lead_tools(True))
        self.batch(tools, assignment())
        self.log.inbox.record_reports()
        self.assertEqual(self.reload().records["files"].revision, 3)
        link.unlink()
        link.symlink_to("a", target_is_directory=True)
        result, = self.batch(tools, decision("settle", 3, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Artifact 1 now leads to another file")
        link.unlink()
        link.symlink_to("b", target_is_directory=True)
        result, = self.batch(tools, decision("settle", 4, proposal="retry", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_a_report_that_its_owner_never_logged_proves_no_version(self):
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        (self.root / "x").write_text("one")
        owner = Session(reply(calls=(ToolCall("a", "read_file", {"path": "x"}),)), reply("done"))
        tools = builtin_registry(Workspace(self.root), self.log, extra_tools=(
            self.subagent(owner, teams=True, read_tools=lambda: builtin_registry(Workspace(self.root), self.log)[0]),
            *lead_tools(True)))[0]
        self.batch(tools, assignment())
        # Messages from before their ID named the record have a random one.
        self.log.inbox.enqueue("mail", "task-report " + json.dumps(dict(
            id="files", generation=1, proposal="item", evidence=evidence(artifacts=[{"path": "x"}]))),
            sender=self.log.inbox.receipts.tasks.records["files"].claim.owner)
        self.log.inbox.record_reports()
        result, = self.batch(tools, decision("settle", outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Artifact 1 has no digest")

    def test_a_reused_report_id_with_new_content_is_a_new_report(self):
        self.batch(self.registry(Session(reply("done"))), assignment())
        box, tasks = self.log.inbox, self.log.inbox.receipts.tasks
        owner = tasks.records["files"].claim.owner

        def mail(**fields):
            report = dict(id="files", generation=1, proposal="item", evidence=evidence(**fields))
            box.enqueue("mail", "task-report " + json.dumps(report), sender=owner)
            box.record_reports()
            return tasks.records["files"]

        self.assertEqual(mail().revision, 2)
        self.assertEqual(mail().revision, 2)
        held = mail(effects=["receipt"])
        self.assertEqual((held.revision, held.effects), (3, ("receipt",)))
        self.assertEqual(mail(effects=["receipt"]), held)
        tasks.apply(self.log, "files", "human/1", "resolve", 3, effect="receipt", decision="applied", proof="r-1")
        # The owner may have done it again since a person looked.
        again = mail(effects=["receipt"])
        self.assertEqual((again.revision, again.effects), (5, ("receipt",)))
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks, tasks)

    def test_a_worker_cannot_hide_a_failed_check_by_omitting_the_proposal(self):
        self.batch(self.registry(self.worker(evidence())), assignment())
        box = self.log.inbox
        owner = box.receipts.tasks.records["files"].claim.owner
        for index, fields in enumerate(({}, {"proposal": " "}), 1):
            failed = evidence()
            failed["checks"][0].update(status="failed", reason=f"attempt {index}")
            report = dict(id="files", generation=1, evidence=failed, **fields)
            number = box.enqueue("mail", "task-report " + json.dumps(report), sender=owner)
            box.discard(number)
            task = self.reload().records["files"]
            self.assertEqual((task.revision, task.delivery), (2 + index, failed))
        result, = self.batch(self.registry(), decision("settle", 4, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")

    def test_a_report_that_cannot_be_read_does_not_leave_an_earlier_success_in_place(self):
        failed = evidence()
        failed["checks"][0]["status"] = "failed"
        fields = dict(id="files", generation=1, proposal="again", evidence=failed)
        text = json.dumps(fields)
        cases = [text[:-3], text + "\nThe check failed.", f"```json\n{text}\n```", "[]", "", ": " + text] + [
            json.dumps({key: value for key, value in fields.items() if key != name}) for name in ("id", "generation", "evidence")
        ] + [json.dumps(fields | change) for change in (
            {"id": 1}, {"id": "other"}, {"generation": "1"}, {"generation": True}, {"generation": 2}, {"evidence": {}},
            {"evidence": "failed"}, *({"evidence": failed | {"effects": value}} for value in ("none", None, [""], [{}])),
        )]
        flat = json.dumps({"id": "files", "generation": 1} | failed)
        cases = [text, f"Here it is: {text}", f"My report:\ntask-report {flat}", f"**Task-Report** {flat}",
                 *("task-report " + case for case in cases)]
        self.batch(self.registry(self.worker(evidence())), assignment())
        box = self.log.inbox
        owner = box.receipts.tasks.records["files"].claim.owner
        for revision, case in enumerate(cases, 3):
            with self.subTest(case):
                box.discard(box.enqueue("mail", case, sender=owner))
                task = self.reload().records["files"]
                self.assertEqual((task.revision, task.delivery["text"]), (revision, case))
                self.assertEqual(task.effects, ())
        result, = self.batch(self.registry(), decision("settle", revision, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*last report could not be read. Expected effects")
        # Other mail of the owner is no report, and nobody else can speak for it.
        for sender, words in ((owner, "The task-report follows."), (owner, "task-reports: none"), ("c" * 32, "task-report ?")):
            box.enqueue("mail", words, sender=sender)
        # White space around a report is no reason to refuse it.
        for index, words in enumerate(("task-report\n%s\n", " task-report%s"), 1):
            report = json.dumps(fields | {"evidence": evidence(observations=str(index))})
            box.enqueue("mail", words % report, sender=owner)
            box.record_reports()
            self.assertEqual(box.receipts.tasks.records["files"].revision, revision + 1 + index)
        result, = self.batch(self.registry(), decision("settle", revision + 3, proposal="again", outcome="ok"))
        self.assertFalse(result.is_error, result.text)
        self.assertEqual(self.reload().records["files"].outcome, "ok")

    def test_a_former_owner_that_cannot_be_read_does_not_disturb_its_successor(self):
        self.batch(self.registry(self.worker(evidence())), assignment())
        former = self.log.inbox.receipts.tasks.records["files"].claim.owner
        self.log.inbox.record_reports()
        result, = self.batch(self.registry(), decision("handoff", 2, proposal="pass"))
        self.assertFalse(result.is_error, result.text)
        self.batch(self.registry(Session(reply("done"))), assignment(revision=3, proposal="second", reason="next"))
        current = self.log.inbox.receipts.tasks.records["files"].claim.owner
        report = json.dumps(dict(id="files", generation=2, evidence=evidence()))
        self.log.inbox.enqueue("mail", "task-report " + report, sender=current)
        # It names the current generation, which is not its own.
        report = json.dumps(dict(id="files", generation=2, evidence=evidence(observations="mine")))
        self.log.inbox.enqueue("mail", "task-report " + report, sender=former)
        self.log.inbox.record_reports()
        task = self.reload().records["files"]
        self.assertEqual((task.delivery, len(task.late), task.late[0]["generation"]), (evidence(), 1, 1))
        self.assertIn("It names task files, generation 2.", task.late[0]["evidence"]["unreadable"])

    def test_a_worker_learns_at_once_that_its_report_cannot_be_read(self):
        good = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence()))
        wrong = "task-report " + json.dumps(dict(id="files", generation=2, evidence=evidence()))
        twice = good.replace('"checks": ', '"checks": [], "checks": ')
        elsewhere = good.replace('"status": ', '"effects": [], "status": ')
        words = [good + " Done.", wrong, twice, elsewhere, "Almost there.", good]
        worker = Session(*(self.send(text) for text in words), reply("done"))
        self.batch(self.registry(worker), assignment())
        self.assertEqual([row.text for row in self.log.inbox.pending()], words)
        first, second, third, fourth, *others = self.results()
        self.assertIn("cannot read this report. Expected one JSON object after task-report and no other text. Send", first["text"])
        self.assertIn("cannot read this report. It names task files, generation 2. Send", second["text"])
        self.assertIn("cannot read this report. Use each field only once. Send", third["text"])
        self.assertIn("cannot read this report. Expected effects once, inside evidence", fourth["text"])
        self.assertEqual([row["text"] for row in others], [f"Queued message #{n}. Delivery is pending." for n in (5, 6)])
        result, = self.batch(self.registry(), decision("settle", 6, outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_only_the_report_of_an_owner_to_its_lead_follows_the_protocol(self):
        from wippen.core.events import EventLog

        words = ["task-report.md is ready", "task-report-v2 is in docs", "./task-report is old", "task-reports: none",
                 ".task-report is the output file", "task-report/ is empty",
                 r"task-report\notes.txt is ready", r".\task-report is empty", "task-report\\ is a folder",
                 r"task-report\n.txt changed", r"task-report\.gitignore changed", r"task-report\1\logs copied",
                 "I checked the column 'evidence': all rows are populated.", 'The field "evidence": see the docs.',
                 "The task-report follows.", "task-report missing. Send it again."]
        sibling = self.enterContext(EventLog(self.log.path.parent))
        sibling.append("session.started", task="Peer", **background.STARTED)
        self.enterContext(self.log.agents.child(sibling.agents))
        for teams, call, peer, count in (
            (False, ToolCall("c", "run_subagent", dict(task="Check", access="read")), self.log, len(words)),
            (True, ToolCall("d", "run_subagent", dict(task="Check", access="read")), self.log, len(words)),
            (True, assignment(id="other", proposal="other"), sibling, len(words)),
            (True, assignment(), self.log, len(words) - 1),
        ):
            with self.subTest(teams=teams, call=call.id, sibling=peer is sibling):
                before = len(peer.inbox.pending())
                worker = Session(*(self.send(text, peer.session_id) for text in words), reply("done"))
                result, = self.batch(self.registry(worker, teams=teams), call)
                self.assertFalse(result.is_error, result.text)
                self.assertEqual([row.text for row in peer.inbox.pending()][before:], words)
                self.assertEqual(sum("cannot read" not in row["text"] for row in self.results()), count)
        self.batch(self.registry(), decision("inspect"))
        records = self.log.inbox.receipts.tasks.records
        self.assertIsNone(records["other"].delivery)
        self.assertEqual(records["files"].delivery["text"], words[-1])

    def test_a_report_that_never_arrives_does_not_leave_an_earlier_success_in_place(self):
        from wippen.core.inbox import MAX_PENDING, InboxError
        from wippen.repl.team_view import resolve

        failed = evidence(effects=["receipt"])
        failed["checks"][0]["status"] = "failed"

        def text(key, said):
            return "task-report " + json.dumps(dict(id=key, generation=1, evidence=said))

        def full(*_):
            for index in range(MAX_PENDING):
                try:
                    self.log.inbox.enqueue("mail", "note", sender="c" * 32)
                except InboxError:
                    break

        def send_to_self(key):
            def step(*_):
                owner = self.log.inbox.receipts.tasks.records[key].claim.owner
                return self.send(text(key, failed), owner)
            return step

        cases = {
            "too long": lambda key: self.send(text(key, failed | {"observations": "x" * 9000})),
            "unknown target": lambda key: self.send(text(key, failed), "d" * 32),
            "self": send_to_self,
            "inbox full": lambda key: lambda *_: full() or self.send(text(key, failed)),
            "wrong field": lambda key: reply(calls=(ToolCall("s", "send_message", dict(
                target=self.log.session_id, message=text(key, failed))),)),
            "empty text": lambda key: reply(calls=(ToolCall("s", "send_message", dict(
                target=self.log.session_id, text="", message=text(key, failed))),)),
            "broken arguments": lambda key: reply(calls=(ToolCall("s", "send_message", None),)),
            "turn limit": lambda key: self.send(text(key, failed)),
        }
        for name, last in cases.items():
            with self.subTest(name):
                key = name.replace(" ", "_")
                worker = Session(self.send(text(key, evidence())), last(key), reply("done"))
                limit = 2 if name == "turn limit" else None
                tools = ToolRegistry((self.subagent(worker, teams=True, max_turns=limit), *lead_tools(True)))
                self.batch(tools, assignment(id=key, proposal=key))
                self.assertTrue(self.results()[-1]["is_error"])
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                self.assertEqual(task.delivery["unreadable"], "It never reached the lead.")
                known = name != "broken arguments"
                self.assertEqual((task.revision, task.effects), (3, ("receipt",) if known else ()))
                if known:
                    resolve(self.log, f"{key} 3 1 not-applied Looked it up")
                result, = self.batch(self.registry(), decision("settle", 4 if known else 3, id=key, proposal=key + "s", outcome="ok"))
                self.assertRegex(result.text, "^Unsettled.*could not be read. It never reached the lead.")
                for row in self.log.inbox.pending():
                    self.log.inbox.discard(row.sequence)

    def report_in_many_forms(self, corrected):
        failed = evidence(effects=["receipt"])
        failed["checks"][0]["status"] = "failed"
        for index, form in enumerate((
            # A line break and quotes that the model escaped once too often, or another kind of quote.
            lambda text, _: dict(text="task-report\\n" + json.dumps(text)[1:-1]),
            lambda _, report: dict(text="task-report\\n\\n" + json.dumps(report | report.pop("evidence"))),
            lambda text, _: dict(text=json.dumps("task-report " + text)),
            lambda _, report: dict(text="task-report\\n" + json.dumps(report | report.pop("evidence"))),
            lambda text, _: dict(text=json.dumps(text)[1:-1]),
            lambda _, report: dict(text=repr(report)),
            lambda text, _: dict(text="task-report " + json.dumps(text)),
            # Wrong arguments, which the tool refuses.
            lambda _, report: dict(text=report),
            lambda _, report: dict(text={"report": report}),
            lambda _, report: report,
            lambda text, _: dict(content=text),
            lambda text, _: dict(text="See details.", details=text),
            lambda text, _: dict(text=text.replace('["receipt"]', "[]"), message=text),
            lambda text, _: dict(text=[text]),
            lambda text, _: dict(text=[{"type": "text", "text": "task-report " + text}]),
            lambda text, _: dict(text=text.replace('["receipt"]', "[]"), effects=["receipt"]),
        )):
            with self.subTest(index):
                key = f"files{index}"
                report = dict(id=key, generation=1, evidence=failed)
                said = {"target": self.log.session_id, **form(json.dumps(report), report)}
                good = self.send("task-report " + json.dumps(dict(id=key, generation=1, evidence=evidence())))
                steps = [good, reply(calls=(ToolCall("s", "send_message", said),))]
                worker = Session(*(reversed(steps) if corrected else steps), reply("done"))
                self.batch(self.registry(worker), assignment(id=key, proposal=key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                self.assertEqual("unreadable" in task.delivery, not corrected)
                self.assertEqual(task.effects, ("receipt",))

    def test_a_failure_counts_however_the_worker_wrote_it(self):
        self.report_in_many_forms(corrected=False)

    def test_a_correction_keeps_the_effects_however_the_worker_wrote_them(self):
        self.report_in_many_forms(corrected=True)

    def test_a_writer_cannot_clear_a_list_by_resending_after_a_format_error(self):
        for key, effects in (("pending", ["receipt"]), ("clear", []), ("wrapped", ["receipt"]), ("comma", ["receipt"])):
            with self.subTest(key):
                good = dict(id=key, generation=1, evidence=evidence())
                first = json.dumps(good | {"evidence": evidence(effects=effects)})
                if key == "wrapped":
                    text = json.dumps({"data": first})
                elif key == "comma":
                    text = first.replace('["receipt"]', '["receipt",]')
                else:
                    text = json.dumps(first)
                worker = Session(self.send("task-report " + text),
                                 self.send("task-report " + json.dumps(good)), reply("done"))
                call = assignment(id=key, proposal=key)
                write = lambda: (background.read_file_tool(self.root), *AGENT_TOOLS)
                tools = ToolRegistry((self.subagent(worker, teams=True, write=write), *lead_tools(True)))
                self.batch(tools, replace(call, arguments=call.arguments | {"access": "write"}))
                result, = self.batch(self.registry(), decision("settle", 3, id=key, proposal=key + "s", outcome="ok"))
                task = self.reload().records[key]
                self.assertEqual(task.effects, tuple(effects))
                self.assertEqual(result.is_error, bool(effects))
                self.assertEqual(task.outcome, None if effects else "ok")

    def test_the_ledger_keeps_no_more_of_an_unsent_report_than_a_message_holds(self):
        from wippen.core.inbox import MAX_BYTES

        for key, said, effects in (("long", dict(observations="x" * 100_000, effects=["receipt"]), "receipt"),
                                   ("wide", dict(observations="界" * 8000, effects=["receipt"]), "receipt"),
                                   ("many", dict(effects=["x" * 100_000]), "The report lists more uncertain effects"),
                                   ("wide_many", dict(effects=["界" * 2800]), "The report lists more uncertain effects")):
            with self.subTest(key):
                report = "task-report " + json.dumps(dict(id=key, generation=1, evidence=evidence(**said)), ensure_ascii=False)
                self.batch(self.registry(Session(self.send(report), reply("done"))), assignment(id=key, proposal=key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                kept = task.delivery["text"]
                self.assertTrue(report.startswith(kept))
                self.assertIn(len(kept.encode()), range(MAX_BYTES - 2, MAX_BYTES + 1))
                effect, = task.effects
                self.assertIn(effects, effect)
                self.assertLess(len(effect), 100)

    def test_other_calls_that_fail_say_nothing_about_the_task(self):
        from wippen.core.events import EventLog

        sibling = self.enterContext(EventLog(self.log.path.parent))
        sibling.append("session.started", task="Peer", **background.STARTED)
        report = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence()))
        notes = [dict(message="Checking the docs."), dict(content="Checking the docs."), {}, dict(text=None), dict(text=5),
                 dict(text={"note": "Checking the docs."}), dict(text="Checking the docs.", priority=2)]
        worker = Session(self.send(report), self.send("note " * 2000), self.send(report, sibling.session_id),
                         *(reply(calls=(ToolCall("s", "send_message", {"target": self.log.session_id, **note}),)) for note in notes),
                         reply(calls=(ToolCall("r", "read_file", {"path": "task-report missing"}),)), reply("done"))
        self.batch(self.registry(worker), assignment())
        self.assertEqual([row["is_error"] for row in self.results()], [False] + [True] * (len(notes) + 3))
        result, = self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_a_report_that_arrived_counts_once_even_if_the_owner_journal_does_not_show_it(self):
        report = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence()))
        box = self.log.inbox
        # The tool reported an error, or an older version chose the message ID.
        for key, change in (("unsure", patch.object(box, "_sync_directory", side_effect=OSError)),
                            ("older", patch("wippen.tools.agent_messages.message_id", return_value="e" * 32))):
            with self.subTest(key):
                worker = Session(self.send(report.replace("files", key)), reply("done"))
                with change:
                    self.batch(self.registry(worker), assignment(id=key, proposal=key))
                self.assertEqual(self.results()[0]["is_error"], key == "unsure")
                result, = self.batch(self.registry(), decision("settle", id=key, proposal=key + "s", outcome="ok"))
                self.assertFalse(result.is_error, result.text)

    def test_mail_that_arrives_while_the_owner_stops_comes_before_an_unsent_report(self):
        def text(status, **said):
            check = dict(criterion="config", conditions="fresh", status=status, reason="read back")
            return "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence(checks=[check], **said)))

        worker = Session(self.send(text("passed")), self.send(text("failed", observations="x" * 9000)), reply("done"))
        self.batch(self.registry(worker), assignment())
        box = self.log.inbox
        record, calls = box.record_reports, []

        def late(rows=None):
            # The first look at the queue is just too early.
            calls.append(rows)
            return record([] if len(calls) == 1 else rows)

        with patch.object(box, "record_reports", late):
            self.batch(self.registry(), decision("inspect"))
        task = self.reload().records["files"]
        self.assertEqual((task.revision, task.delivery["unreadable"], task.gaps), (3, "It never reached the lead.", ()))

    def test_a_report_that_cannot_be_recorded_is_an_error(self):
        long = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence(observations="x" * 9000)))
        self.batch(self.registry(Session(self.send(long), reply("done"))), assignment())
        with patch.object(self.log, "append", side_effect=OSError("disk full")), self.assertRaisesRegex(OSError, "disk full"):
            check_holds(self.log)

    def test_a_report_that_arrives_later_replaces_one_that_did_not(self):
        report = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence()))
        long = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence(observations="x" * 9000)))
        held = long.replace('"effects": []', '"effects": ["receipt"]')
        for key, first, effects in (("files", long, ()), ("held", held, ("receipt",))):
            with self.subTest(key):
                words = [text.replace('"files"', f'"{key}"') for text in (first, report)]
                worker = Session(*(self.send(text) for text in words), reply("done"))
                self.batch(self.registry(worker), assignment(id=key, proposal=key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                self.assertEqual((task.delivery, task.effects, len(task.late)), (evidence(), effects, len(effects)))
                # Looking again finds nothing new.
                self.batch(self.registry(), decision("inspect", id=key))
                self.assertEqual(self.reload().records[key], task)

    def test_a_report_keeps_its_uncertain_effects_when_nobody_can_read_the_rest(self):
        held = evidence(effects=["receipt"])
        fields = dict(id="files", generation=1, evidence=held)
        for index, (words, effects) in enumerate((
            (json.dumps({"report": fields}), ("receipt",)),
            (json.dumps(fields | {"evidence": evidence(), "effects": ["receipt"]}), ("receipt",)),
            (json.dumps(fields | {"effects": ["second"]}), ("receipt", "second")),
            (json.dumps(fields | {"id": "typo"}), ("receipt",)), (json.dumps(fields | {"generation": 2}), ("receipt",)),
            (json.dumps(fields) + " Done.", ("receipt",)), (json.dumps({"generation": 1} | held), ("receipt",)),
            (json.dumps(fields | {"evidence": held | {"effects": ["receipt", {"name": "x"}, {}, " "]}}), ("receipt", '{"name": "x"}')),
            (json.dumps(fields)[:-1], ("receipt",)), ("{files} " + json.dumps(fields), ("receipt",)),
            (json.dumps({"data": {"report": fields}}), ("receipt",)), (json.dumps([fields]), ("receipt",)),
            (json.dumps(fields)[:-2] + ', "effects": []}}', ("receipt",)),
            (json.dumps({"effects": "none"} | fields), ("receipt",)),
            (json.dumps(fields).split('"receipt"')[0], ()), (json.dumps(fields | {"evidence": held | {"effects": "receipt"}}), ()),
        )):
            with self.subTest(words):
                key = f"files{index}"
                words = words.replace('"id": "files"', f'"id": "{key}"')
                good = json.dumps(dict(id=key, generation=1, evidence=evidence()))
                worker = Session(self.send("task-report " + words), self.send("task-report " + good), reply("done"))
                self.batch(self.registry(worker), assignment(id=key, proposal=key))
                result, = self.batch(self.registry(), decision("settle", 3, id=key, proposal=key + "s", outcome="ok"))
                task = self.reload().records[key]
                self.assertEqual((task.effects, result.is_error, task.outcome), (effects, bool(effects), None if effects else "ok"))

    def test_a_person_checks_a_writer_whose_last_report_hides_its_effects(self):
        for access, words, effects in (("write", '{"id":"files"', 1), ("write", '{"evidence":{"effects":[]}}', 0),
                                       ("read", '{"id":"files"', 0),
                                       ("write", '{"id":"files","generation":1,"evidence":{"covered":"all"}}', 1),
                                       ("write", '{"evidence":{"effects":[]},"effects":"receipt"}', 1),
                                       ("write", '{"evidence":{"effects":[]},"effects":["rec', 1)):
            with self.subTest(access=access, words=words):
                key = f"files{len(self.log.inbox.receipts.tasks.records)}"
                words = words.replace('"id":"files"', f'"id":"{key}"')
                call = assignment(id=key, proposal=key)
                call = replace(call, arguments=call.arguments | {"access": access})
                worker = Session(self.send("task-report " + words), reply("done"))
                write = lambda: (background.read_file_tool(self.root), *AGENT_TOOLS)
                tools = ToolRegistry((self.subagent(worker, teams=True, write=write), *lead_tools(True)))
                result, = self.batch(tools, call)
                self.assertFalse(result.is_error, result.text)
                result, = self.batch(self.registry(), decision("retire", 2, id=key, proposal=key + "r", reason="Stopped"))
                task = self.reload().records[key]
                self.assertEqual((len(task.effects), result.is_error), (effects, bool(effects)))

    def test_discard_cannot_remove_a_report_that_arrived_after_the_snapshot(self):
        from wippen.core.inbox import InboxError

        self.batch(self.registry(self.worker(evidence())), assignment())
        box = self.log.inbox
        first, = box.pending()
        pending = box.pending
        failed = evidence()
        failed["checks"][0]["status"] = "failed"
        report = dict(id="files", generation=1, proposal="again", evidence=failed)

        def concurrent_send():
            rows = pending()
            number = box.enqueue("mail", "task-report " + json.dumps(report), sender=first.sender)
            self.assertEqual(number, first.sequence + 1)
            return rows

        with patch.object(box, "pending", concurrent_send), self.assertRaisesRegex(InboxError, "No pending message"):
            box.discard(first.sequence + 1)
        self.assertEqual(len(box.pending()), 2)
        self.reload()
        result, = self.batch(self.registry(), decision("settle", 3, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")

    def test_the_last_of_several_reports_counts(self):
        self.batch(self.registry(Session(reply("done"))), assignment())
        box = self.log.inbox
        owner = box.receipts.tasks.records["files"].claim.owner

        def mail(status):
            check = dict(criterion="smoke test", conditions="fresh", status=status, reason="ran it")
            report = dict(id="files", generation=1, proposal="item", evidence=evidence(checks=[check]))
            box.enqueue("mail", "task-report " + json.dumps(report), sender=owner)

        # All of it is still waiting for the model, so every look sees every message again.
        for status, revision in (("failed", 2), ("passed", 3), ("passed", 3), ("failed", 4)):
            mail(status)
            box.record_reports()
            task = self.reload().records["files"]
            box.record_reports()
            self.assertEqual((task.revision, task.delivery["checks"][0]["status"]), (revision, status))
            self.assertEqual(self.log.inbox.receipts.tasks.records["files"], task)
        # A person can discard mail that the ledger already knows. The next report still follows it.
        for status, revision in (("passed", 5), ("failed", 6)):
            box.discard(box.pending()[-1].sequence)
            mail(status)
            box.record_reports()
            task = box.receipts.tasks.records["files"]
            self.assertEqual((task.revision, task.delivery["checks"][0]["status"]), (revision, status))
        result, = self.batch(self.registry(), decision("settle", 6, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")
        # A former owner that repeats itself is no news either.
        self.batch(self.registry(), decision("retire", 7, reason="Stopped"))
        mail("failed")
        box.record_reports()
        self.assertEqual(self.reload().records["files"].revision, 8)
        mail("passed")
        box.record_reports()
        task = self.reload().records["files"]
        self.assertEqual((task.revision, len(task.late), task.delivery), (9, 1, None))
        # The same words from the next owner are its own report.
        self.batch(self.registry(Session(reply("done"))), assignment(revision=9, proposal="second", reason="Continue"))
        owner = self.log.inbox.receipts.tasks.records["files"].claim.owner
        check = dict(criterion="smoke test", conditions="fresh", status="passed", reason="ran it")
        report = dict(id="files", generation=2, proposal="item", evidence=evidence(checks=[check]))
        self.log.inbox.enqueue("mail", "task-report " + json.dumps(report), sender=owner)
        self.log.inbox.record_reports()
        task = self.log.inbox.receipts.tasks.records["files"]
        self.assertEqual((task.revision, task.delivery), (11, report["evidence"]))

    def test_a_reported_name_stands_for_the_file_that_its_owner_opened_by_it(self):
        from wippen.core.events import EventLog
        from wippen.core.inbox import message_id
        from wippen.core.task_effects import reported_files

        def full(name):
            return str(self.root / name)

        with EventLog(self.root) as log:
            log.append("session.started", task="Work", **background.STARTED | {"workdir": str(self.root)})

            def read(name, target, digit):
                call = dict(turn=1, call_id=f"r{log.sequence}")
                log.append("tool.started", **call, name="read_file", arguments={"path": name})
                log.append("tool.finished", **call, status="completed",
                           file_version={"path": full(target), "sha256": digit * 64})

            def send():
                log.append("tool.started", turn=1, call_id="s", name="send_message", arguments={})
                return message_id(log.session_id, log.sequence)

            read("b", "b", "2")
            read("link", "a", "1")
            read("README.md", "readme.md", "3")
            first = send()
            read("link", "b", "2")
            read("a", "a", "4")
            second = send()
        # Not reported yet when the messages were sent.
        with EventLog.reopen(log.path, log.session_id, log.sequence, log.path.stat().st_size, version=log.version) as log:
            read("late", "late", "5")
        unknown = (None, None)
        for name, before, after in (
            ("link", (full("a"), "1" * 64), (full("b"), "2" * 64)),
            ("./link", (full("a"), "1" * 64), (full("b"), "2" * 64)),
            (full("a"), (full("a"), "1" * 64), (full("a"), "4" * 64)),
            ("README.md", (full("readme.md"), "3" * 64), (full("readme.md"), "3" * 64)),
            ("late", unknown, unknown), ("other", unknown, unknown), (None, unknown, unknown),
        ):
            with self.subTest(name):
                self.assertEqual([reported_files(log.path, log.session_id, message, {"artifacts": [{"path": name}]})
                                  for message in (first, second)], [[before], [after]])
        for artifacts, expected in (
            ([{"path": "link", "sha256": "9" * 64}, "link", {}], [(full("a"), None), unknown, unknown]),
            (None, []), ([], []),
        ):
            self.assertEqual(reported_files(log.path, log.session_id, first, {"artifacts": artifacts}), expected)
        self.assertEqual(reported_files(log.path, log.session_id, "0" * 32, {"artifacts": [{"path": "a"}]}), [unknown])

    def test_an_older_log_that_left_out_reports_never_ends_on_an_earlier_one(self):
        def build(*reports, discard=False, read=0):
            """Mail as an older version recorded it: only the first report under each proposal ID."""
            tasks = self.log.inbox.receipts.tasks
            key = f"files{len(tasks.records)}"
            result, = self.batch(self.registry(Session(reply("done"))), assignment(id=key, proposal=key))
            self.assertFalse(result.is_error, result.text)
            owner, used = tasks.records[key].claim.owner, set()
            for proposal, status in reports:
                check = dict(criterion="startup", conditions="fresh", status=status, reason=status)
                report = evidence(checks=[check], effects=["receipt"] if proposal == "held" else [])
                self.log.inbox.enqueue("mail", "task-report " + json.dumps(
                    dict(id=key, generation=1, proposal=proposal, evidence=report)), sender=owner)
                row = self.log.inbox.pending()[-1]
                if proposal not in used:
                    tasks.apply(self.log, key, f"owner/{owner}/{proposal}", "deliver", tasks.records[key].revision,
                                owner=owner, generation=1, evidence=report, message=row.id)
                used.add(proposal)
            with patch.object(self.log.inbox, "record_reports"):
                if discard:
                    self.log.inbox.discard(self.log.inbox.pending()[-1].sequence)
                if read:
                    self.log.inbox.commit(self.log.inbox.pending()[:read], turn=1)
            for _ in range(2):
                self.reload()
                self.log.inbox.record_reports()
            task = self.log.inbox.receipts.tasks.records[key]
            self.assertEqual(self.reload().records[key], task)
            result, = self.batch(self.registry(), decision("settle", task.revision, id=key, proposal="settle" + key,
                                                           outcome="ok"))
            for row in self.log.inbox.pending():
                self.log.append("inbox.discarded", id=row.id, sequence=row.sequence)
            return task, result

        first, passed, failed = ("retry", "failed"), ("retry", "passed"), ("final", "failed")
        for reports in ((first, passed, failed), (first, passed, passed, failed),
                        # The second one says the same as the last.
                        (("retry", "unchecked"), first, passed, failed)):
            with self.subTest(reports):
                task, result = build(*reports)
                self.assertEqual((task.delivery["checks"][0]["status"], len(task.late)), ("failed", len(reports) - 2))
                self.assertRegex(result.text, "^Unsettled.*Check 1 failed")
        # The one that was left out is the last.
        task, result = build(("retry", "passed"), ("final", "passed"), first)
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")
        task, result = build(first, failed, passed)
        self.assertFalse(result.is_error, result.text)
        # The model has already read what the older version recorded last.
        task, result = build(first, ("final", "passed"), first, read=2)
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")
        # Nothing shows any more where the discarded one stood.
        for reports in ((first, passed, failed), (first, passed, passed, failed),
                        (("retry", "unchecked"), first, passed, failed)):
            with self.subTest(reports, discarded=True):
                task, result = build(*reports, discard=True)
                self.assertIsNone(task.delivery)
                self.assertEqual(len(task.late), len(reports) - 1)
                self.assertRegex(result.text, "not delivered evidence. An older log does not show")
        task, _ = build(("held", "passed"), ("held", "failed"), failed)
        self.assertEqual(task.effects, ("receipt",))

    def test_an_older_log_does_not_count_its_pending_report_twice(self):
        self.batch(self.registry(Session(reply("done"))), assignment())
        box, tasks = self.log.inbox, self.log.inbox.receipts.tasks
        owner = tasks.records["files"].claim.owner
        report = evidence(effects=["receipt missing"])
        box.enqueue("mail", "task-report " + json.dumps(dict(id="files", generation=1, proposal="item", evidence=report)),
                    sender=owner)
        pending, = box.pending()
        # An older version named the record after the worker's proposal.
        tasks.apply(self.log, "files", f"owner/{owner}/item", "deliver", 1, owner=owner, generation=1, evidence=report,
                    message=pending.id)
        tasks.apply(self.log, "files", "human/1", "resolve", 2, effect="receipt missing", decision="applied", proof="r-1")
        before = self.reload().records["files"]
        self.log.inbox.record_reports()
        self.assertEqual(self.log.inbox.receipts.tasks.records["files"], before)
        self.assertEqual((before.revision, before.effects), (3, ()))

    def test_an_unconfirmed_message_is_not_sent_again(self):
        from wippen.core.events import EventLog

        peer = self.enterContext(EventLog(self.log.path.parent))
        peer.append("session.started", task="Peer", **background.STARTED)
        self.enterContext(self.log.agents.child(peer.agents))
        send = ToolCall("send", "send_message", dict(target=peer.session_id, text="Hello"))
        with patch.object(peer.inbox, "_sync_directory", side_effect=OSError("sync")):
            result, = self.batch(self.registry(), send)
        self.assertTrue(result.is_error)
        self.assertRegex(result.text, "Message #1 is visible.*adds a second message")
        self.assertEqual(len(peer.inbox.pending()), 1)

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
