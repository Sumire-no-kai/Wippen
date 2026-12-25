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
from wippen.tools.agent_messages import AGENT_TOOLS, REPORT_TASK, lead_tools
from wippen.tools.subagents import CHILD_EXECUTION


def checks(status, reason="read back"):
    return [dict(criterion="config", conditions="fresh start", status=status, reason=reason)]


def evidence(**overrides):
    return dict(covered="all", observations="found", artifacts=[], effects=[], next="finish",
                checks=checks("passed")) | overrides


def report(arguments):
    """One reply in which a worker calls the report tool with these arguments."""
    return reply(calls=(ToolCall("report", "report_task", arguments),))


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
        return Session(report(evidence), reply("Short report"))

    def arrive(self, sender=None, **overrides):
        """A report of the current owner, or of an earlier one, that is waiting in the lead's inbox."""
        tasks = self.log.inbox.receipts.tasks
        sender = sender or tasks.records["files"].claim.owner
        key, generation = tasks.owned(sender)
        text = json.dumps(dict(id=key, generation=generation, evidence=evidence(**overrides)))
        return self.log.inbox.enqueue("report", text, sender=sender)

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

    def test_a_message_never_changes_a_task(self):
        result, = self.batch(self.registry(teams=False), assignment())
        self.assertTrue(result.is_error)
        self.assertFalse(self.log.inbox.receipts.tasks.records)
        # The text was a report before the lead had a tool for it.
        text = "task-report " + json.dumps(dict(id="files", generation=1, evidence=evidence()))
        worker = Session(self.send(text), self.send(json.dumps(evidence(effects=["receipt"]))), reply("done"))
        self.batch(self.registry(worker), assignment())
        box = self.log.inbox
        box.enqueue("report", json.dumps(dict(id="files", generation=1, evidence=evidence())), sender="b" * 32)
        result, = self.batch(self.registry(), decision("settle", 1, outcome="ok"))
        self.assertIn("has not delivered evidence", result.text)
        box.commit(box.pending(), turn=2)
        task = self.reload().records["files"]
        self.assertEqual((task.revision, task.delivery, task.effects), (1, None, ()))

    def test_only_the_owner_of_a_tracked_task_can_report(self):
        for teams in (False, True):
            untracked = ToolCall("c", "run_subagent", dict(task="Check", access="read"))
            self.batch(self.registry(self.worker(evidence()), teams=teams), untracked)
            self.assertEqual([row["text"] for row in self.results()], ["Unknown tool: report_task."])
            result, = self.batch(self.registry(teams=teams), ToolCall("r", "report_task", evidence()))
            self.assertEqual(result.text, "Unknown tool: report_task.")
        result, = self.batch(ToolRegistry((REPORT_TASK,)), ToolCall("r", "report_task", evidence()))
        self.assertEqual(result.text, "Only the owner of a tracked task can report on it.")
        self.batch(self.registry(self.worker(evidence())), assignment())
        self.assertEqual([row["text"] for row in self.results()], ["Queued report #1. Delivery is pending."])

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

    def test_refused_report_arguments_survive_the_protocol_decoder(self):
        import test_gemini_interactions as gemini
        import test_tool_loading as loading

        def stream(protocol, arguments, terminal):
            if terminal == "malformed":
                return loading.anthropic_stream({"type": "tool_use", "id": "rep", "name": "report_task", "input": {}},
                                                "tool_use", partial_json='{"covered": "x",, "effects": ["receipt"]}')
            if protocol == "anthropic":
                return loading.messages_call("" if terminal else "rep", "report_task", arguments)
            if protocol == "openai":
                item = loading.response_call("rep", "report_task", arguments)
                batch = [item, loading.response_call("rep", "read_file", {})] if terminal else [item]
                return loading.sse(loading.terminal(batch))
            if protocol == "chat-completions":
                calls = [loading.chat_call(0, "rep", "report_task", arguments)]
                return loading.chat_stream(loading.chat_chunk({"tool_calls": calls}),
                                           loading.chat_chunk(finish="length" if terminal else "tool_calls"),
                                           loading.chat_chunk(usage=loading.CHAT_USAGE))
            end = gemini.completed("requires_action")
            if terminal == "failed":
                end = gemini.event("interaction.completed", interaction={"status": "failed", "error": {"code": "INVALID_ARGUMENT"}})
            elif terminal == "partial":
                end = gemini.completed("incomplete")
            return gemini.stream(gemini.start(0, "function_call", id="rep", name="report_task", arguments={}),
                                 gemini.delta(0, "arguments_delta", arguments=json.dumps(arguments)),
                                 gemini.stop(0), end)

        failed = evidence(checks=checks("failed"), effects=["receipt"])
        for protocol in HISTORY:
            cases = [([failed], None, True), (json.dumps(failed), None, True),
                     ([failed | {"effects": []}], None, False), (failed, "failed", True)]
            if protocol == "gemini":
                cases.append(([failed], "partial", True))
            if protocol == "anthropic":  # Its SDK stops in the middle of the stream.
                cases.append((None, "malformed", False))
            for index, (arguments, terminal, correct) in enumerate(cases):
                with self.subTest(protocol, index=index, terminal=terminal):
                    client, prototype = adapter(protocol, lambda _: stream(protocol, arguments, terminal))
                    self.addCleanup(client.close)
                    model = type(prototype)(client, prototype._model, "Report", 512, tools=(REPORT_TASK.definition,))

                    def send(*_):
                        turn = model.prepare(Conversation.start("Report"), allow_tools=True)
                        return turn.send(lambda: None, lambda _: None)

                    key = f"{protocol}{index}"
                    correction = [report(evidence())] if correct else []
                    worker = Session(report(evidence()), send, *correction, reply("done"))
                    result, = self.batch(self.registry(worker), assignment(id=key, proposal=key))
                    # Chat can pair bad arguments with a tool error and go on.
                    self.assertEqual(result.is_error, protocol != "chat-completions" or terminal is not None, result.text)
                    self.batch(self.registry(), decision("inspect", id=key))
                    task = self.reload().records[key]
                    if correct:
                        self.assertEqual(task.effects, ("receipt",))
                    else:
                        self.assertIn("unreadable", task.delivery)
                    result, = self.batch(self.registry(), decision("settle", task.revision, id=key,
                                                                   proposal=key + "done", outcome="ok"))
                    self.assertTrue(result.is_error)
                    # Free the task slot for the next case.
                    tasks = self.log.inbox.receipts.tasks
                    if task.effects:
                        tasks.apply(self.log, key, key + "/resolve", "resolve", task.revision,
                                    effect="receipt", decision="applied", proof="Seen")
                    tasks.apply(self.log, key, key + "/drop", "drop", tasks.records[key].revision, reason="Checked")

    def test_a_refused_batch_counts_each_of_its_reports_and_no_other_call(self):
        import test_tool_loading as loading

        cases = (("report_task", evidence(effects=["receipt"]), evidence(), ("receipt",)),
                 ("read_file", {"path": "a"}, {"effects": ["receipt"]}, ()))
        for name, first, second, effects in cases:
            with self.subTest(name):
                # Two calls with one ID make the adapter refuse the batch.
                batch = [loading.response_call("same", name, arguments) for arguments in (first, second)]
                client, prototype = adapter("openai", lambda _: loading.sse(loading.terminal(batch)))
                self.addCleanup(client.close)
                model = type(prototype)(client, prototype._model, "Report", 512, tools=(REPORT_TASK.definition,))

                def send(*_):
                    return model.prepare(Conversation.start("Report"), allow_tools=True).send(lambda: None, lambda _: None)

                self.batch(self.registry(Session(report(evidence()), send)), assignment(id=name, proposal=name))
                self.batch(self.registry(), decision("inspect", id=name))
                task = self.reload().records[name]
                self.assertEqual(task.effects, effects)
                result, = self.batch(self.registry(), decision("settle", task.revision, id=name, proposal=name + "-done",
                                                               outcome="ok"))
                self.assertEqual(result.is_error, bool(effects), result.text)

    def test_a_partial_batch_preserves_the_order_of_complete_and_omitted_reports(self):
        import test_gemini_interactions as gemini

        for partial_last in (False, True):
            with self.subTest(partial_last=partial_last):
                events = []
                arguments = [evidence(), [{"covered": "partial"}]]
                if not partial_last:
                    arguments.reverse()
                for i, value in enumerate(arguments):
                    events.extend((
                        gemini.start(i, "function_call", id=f"call{i}", name="report_task", arguments={}),
                        gemini.delta(i, "arguments_delta", arguments=json.dumps(value)), gemini.stop(i),
                    ))
                client, prototype = adapter("gemini", lambda _: gemini.stream(*events, gemini.completed("incomplete")))
                self.addCleanup(client.close)
                model = type(prototype)(client, prototype._model, "Report", 512, tools=(REPORT_TASK.definition,))

                def send(*_):
                    return model.prepare(Conversation.start("Report"), allow_tools=True).send(lambda: None, lambda _: None)

                key = f"writer{partial_last}"
                self.batch(self.writer(Session(report(evidence()), send)), self.writing(key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                self.assertIn("unreadable", task.delivery)
                self.assertEqual(bool(task.effects), partial_last)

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
        for _ in range(2):
            self.arrive(checks=[])
        result, = self.batch(self.registry(), decision("settle", outcome="first"))
        self.assertIn("Stale", result.text)
        result, = self.batch(self.registry(), decision("settle", 3, proposal="later", outcome="second"))
        self.assertIn("No checks", result.text)
        self.assertIsNone(self.log.inbox.receipts.tasks.records["files"].outcome)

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
        worker = Session(
            reply(calls=tuple(ToolCall(name, "read_file", {"path": name}) for name in ("read", "changed"))),
            report(evidence(artifacts=[{"path": name} for name in ("read", "changed", "unread")])), reply("done"))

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
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        path = self.root / "X.md"  # Recorded in lower case where the file system ignores case.
        (self.root / "other").write_text("Unrelated")
        look = reply(calls=(ToolCall("look", "read_file", {"path": "other"}),))
        send = report(evidence(artifacts=[{"path": "./X.md"}]))

        def read(key, content=None):
            def step(*_):
                if content is not None:
                    path.write_text(content)
                return reply(calls=(ToolCall(key, "read_file", {"path": "X.md"}),))
            return step

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        for index, (steps, revision, accepted) in enumerate((
            ((read("a", "one"), send), 2, True),
            ((read("a", "one"), send, send), 2, True),
            ((read("a", "one"), send, read("b", "two")), 2, False),
            # The owner looked again and stands by the same report. The lead has to decide anew.
            ((read("a", "one"), send, read("b", "two"), send), 3, True),
            ((read("a", "one"), send, read("b", "two"), send, read("c", "one"), send), 4, True),
            # A file that the report does not name changes nothing.
            ((read("a", "one"), send, look, send), 2, True),
            ((read("a", "one"), look, send, read("b", "two"), send), 3, True),
            ((send, read("a", "one")), 2, False),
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

        # The owner also knew the other file, but not as the one it reports.
        broken_mail = reply(calls=(ToolCall("bad", "send_message", None),))
        owner = Session(read("b"), read("x"), broken_mail, report(evidence(artifacts=[{"path": "x"}])), reply("done"))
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
        send = report(evidence(artifacts=[dict(path="./work/notes", sha256=digest)]))
        read = reply(calls=tuple(ToolCall(key, "read_file", {"path": path})
                                 for key, path in (("r", "work/notes"), ("other", "b/notes"))))

        def switch(*_):
            link.unlink()
            link.symlink_to("b", target_is_directory=True)
            return read

        def registry(*extra):
            return builtin_registry(Workspace(self.root), self.log, extra_tools=extra)[0]

        worker = Session(read, report(None), send, switch, send, reply("done"))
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
        self.arrive(artifacts=[{"path": "x"}])
        self.log.inbox.record_reports()
        result, = self.batch(tools, decision("settle", outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Artifact 1 has no digest")

    def test_only_an_unchanged_report_needs_no_new_decision(self):
        self.batch(self.registry(Session(reply("done"))), assignment())
        tasks = self.log.inbox.receipts.tasks

        def arrived(**fields):
            self.arrive(**fields)
            self.log.inbox.record_reports()
            return tasks.records["files"]

        self.assertEqual(arrived().revision, 2)
        self.assertEqual(arrived().revision, 2)
        held = arrived(effects=["receipt"])
        self.assertEqual((held.revision, held.effects), (3, ("receipt",)))
        self.assertEqual(arrived(effects=["receipt"]), held)
        tasks.apply(self.log, "files", "human/1", "resolve", 3, effect="receipt", decision="applied", proof="r-1")
        # The owner may have done it again since a person looked.
        again = arrived(effects=["receipt"])
        self.assertEqual((again.revision, again.effects), (5, ("receipt",)))
        self.assertEqual(restore(self.log.path, background.STARTED).receipts.tasks, tasks)

    def test_discarding_a_report_does_not_withdraw_it(self):
        self.batch(self.registry(self.worker(evidence())), assignment())
        for revision in (3, 4):
            failed = checks("failed", f"attempt {revision}")
            self.log.inbox.discard(self.arrive(checks=failed))
            task = self.reload().records["files"]
            self.assertEqual((task.revision, task.delivery), (revision, evidence(checks=failed)))
        result, = self.batch(self.registry(), decision("settle", 4, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")

    def test_a_worker_learns_at_once_what_is_wrong_with_its_report(self):
        good = evidence()
        wrong = [({name: value for name, value in good.items() if name != "effects"}, "report_task requires an array effects"),
                 (good | {"id": "files"}, "'id' was unexpected"), (good | {"covered": " "}, "does not match"),
                 (good | {"effects": "none"}, "is not of type 'array'"), (good | {"effects": [""]}, "does not match"),
                 (good | {"checks": []}, "should be non-empty"), (good | {"checks": checks("done")}, "is not one of"),
                 (good | {"checks": [{"criterion": "config", "status": "passed"}]}, "report_task requires a string conditions"),
                 (good | {"artifacts": ["a.txt"]}, "is not of type 'object'"), (good | {"artifacts": [{}]}, "requires a string path"),
                 (good | {"artifacts": [{"path": "a", "note": "b"}]}, "'note' was unexpected"),
                 (good | {"artifacts": [{"path": "a", "sha256": "A" * 64}]}, "does not match"),
                 (good | {"artifacts": [{"path": "a", "sha256": "a" * 64 + "\n"}]}, "too long"),
                 (good | {"observations": "x" * 9000}, "up to 8 KiB"), (None, "must be a JSON object")]
        worker = Session(*(report(arguments) for arguments, _ in wrong), report(good), reply("done"))
        self.batch(self.registry(worker), assignment())
        *refused, accepted = self.results()
        for row, (_, words) in zip(refused, wrong, strict=True):
            self.assertTrue(row["is_error"])
            self.assertIn(words, row["text"])
        self.assertEqual((accepted["is_error"], len(self.log.inbox.pending())), (False, 1))
        result, = self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_a_report_that_never_arrives_does_not_leave_an_earlier_success_in_place(self):
        from wippen.core.inbox import MAX_PENDING, InboxError
        from wippen.repl.team_view import resolve

        failed = evidence(effects=["receipt"], checks=checks("failed"))

        def full(*_):
            for index in range(MAX_PENDING):
                try:
                    self.log.inbox.enqueue("mail", "note", sender="c" * 32)
                except InboxError:
                    break
            return report(failed)

        def stopped(*_):
            interrupted = patch.object(self.log.inbox, "enqueue", side_effect=KeyboardInterrupt)
            interrupted.start()
            self.addCleanup(interrupted.stop)
            return report(failed)

        cases = {
            "too long": report(failed | {"observations": "x" * 9000}),
            "inbox full": full,
            "missing field": report({name: value for name, value in failed.items() if name != "next"}),
            "broken arguments": report(None),
            "turn limit": report(failed),
            "cancelled": stopped,
        }
        for name, last in cases.items():
            with self.subTest(name):
                key = name.replace(" ", "_")
                worker = Session(report(evidence()), last, reply("done"))
                limit = 2 if name == "turn limit" else None
                tools = ToolRegistry((self.subagent(worker, teams=True, max_turns=limit), *lead_tools(True)))
                self.batch(tools, assignment(id=key, proposal=key))
                patch.stopall()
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

    def test_a_refused_report_keeps_its_effects_wherever_they_stand(self):
        held = evidence(effects=["receipt"], checks=checks("failed"))
        rest = {name: value for name, value in held.items() if name != "effects"}
        receipt = ("receipt",)
        cases = [
            (held | {"id": "files"}, receipt), ({"effects": ["receipt"]}, receipt),
            ({"evidence": held}, receipt), ({"report": {"evidence": held}}, receipt), ({"reports": [held]}, receipt),
            (rest | {"next": {"effects": ["receipt"]}}, receipt), (evidence() | {"extra": {"effects": ["receipt"]}}, receipt),
            # The list, or all of it, as JSON text.
            (rest | {"effects": '["receipt"]'}, receipt), ({"evidence": json.dumps(held)}, receipt),
            ({"evidence": json.dumps({"report": json.dumps(held)})}, receipt),
            ({"effects": held}, receipt), ({"effects": json.dumps(held)}, receipt),
            ({"evidence": json.dumps(json.dumps(held))}, receipt),
            (rest | {"effects": json.dumps(json.dumps(["receipt"]))}, receipt),
            (rest | {"effects": json.dumps(["x\ud800"])}, ("x\ufffd",)),
            (rest | {"effects": [" receipt ", {"name": "x"}, {}, " ", None]}, ("receipt", '{"name": "x"}')),
            (rest | {"effects": ["first"], "more": {"effects": ["second"]}}, ("first", "second")),
            (rest | {"effects": "none", "more": {"effects": ["receipt"]}}, receipt),
            # These hold no list.
            (rest, ()), (rest | {"effects": "receipt"}, ()), (rest | {"effects": None}, ()), (rest | {"effects": "["}, ()),
            (rest | {"next": '"effects": ["receipt"]'}, ()), (rest | {"effects": "[" * 100_000}, ()), (None, ()),
        ]
        for index, (arguments, effects) in enumerate(cases):
            for corrected in (False, True):
                with self.subTest(index=index, corrected=corrected):
                    key = f"files{index}{corrected}"
                    steps = [report(evidence()), report(arguments)]
                    worker = Session(*(reversed(steps) if corrected else steps), reply("done"))
                    self.batch(self.registry(worker), assignment(id=key, proposal=key))
                    self.batch(self.registry(), decision("inspect", id=key))
                    task = self.reload().records[key]
                    self.assertEqual((task.effects, "unreadable" in task.delivery), (effects, not corrected))
                    result, = self.batch(self.registry(), decision(
                        "settle", task.revision, id=key, proposal=key + "s", outcome="ok"))
                    self.assertEqual(result.is_error, bool(effects) or not corrected, result.text)
                    if result.is_error:  # Make room for the next case.
                        tasks = self.log.inbox.receipts.tasks
                        for number, effect in enumerate(effects):
                            tasks.apply(self.log, key, f"{key}/{number}", "resolve", tasks.records[key].revision,
                                        effect=effect, decision="applied", proof="Seen")
                        tasks.apply(self.log, key, key + "/drop", "drop", tasks.records[key].revision, reason="Checked")

    def test_a_writer_cannot_clear_a_list_with_its_next_report(self):
        for key, effects in (("pending", ["receipt"]), ("clear", []), ("missing", None)):
            with self.subTest(key):
                refused = evidence(effects=effects, id=key)
                worker = Session(report(refused), report(evidence()), reply("done"))
                result, = self.batch(self.writer(worker), self.writing(key))
                self.assertFalse(result.is_error, result.text)
                result, = self.batch(self.registry(), decision("settle", 3 if effects else 2, id=key, proposal=key + "s", outcome="ok"))
                task = self.reload().records[key]
                self.assertEqual((task.effects, task.outcome), (tuple(effects or ()), None if effects else "ok"))

    def test_the_ledger_keeps_no_more_of_an_unsent_report_than_a_message_holds(self):
        from wippen.core.inbox import MAX_BYTES

        for key, said, effects in (("long", dict(observations="x" * 100_000, effects=["receipt"]), "receipt"),
                                   ("wide", dict(observations="界" * 8000, effects=["receipt"]), "receipt"),
                                   ("many", dict(effects=["x" * 100_000]), "The report lists more uncertain effects"),
                                   ("wide_many", dict(effects=["界" * 2800]), "The report lists more uncertain effects")):
            with self.subTest(key):
                arguments = evidence(**said)
                self.batch(self.registry(self.worker(arguments)), assignment(id=key, proposal=key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                kept = task.delivery["text"]
                self.assertTrue(json.dumps(arguments, ensure_ascii=False).startswith(kept))
                self.assertIn(len(kept.encode()), range(MAX_BYTES - 2, MAX_BYTES + 1))
                effect, = task.effects
                self.assertIn(effects, effect)
                self.assertLess(len(effect), 100)

    def test_other_calls_that_fail_say_nothing_about_the_task(self):
        text = json.dumps(evidence(effects=["receipt"], checks=checks("failed")))
        worker = Session(report(evidence()), self.send("note " * 2000), self.send(text, "d" * 32),
                         reply(calls=(ToolCall("s", "send_message", {"report_task": text}),)),
                         reply(calls=(ToolCall("r", "read_file", {"path": "report_task", "effects": ["receipt"]}),)), reply("done"))
        self.batch(self.registry(worker), assignment())
        self.assertEqual([row["is_error"] for row in self.results()], [False] + [True] * 4)
        result, = self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_a_report_that_arrived_counts_even_if_its_tool_reported_an_error(self):
        with patch.object(self.log.inbox, "_sync_directory", side_effect=OSError):
            self.batch(self.registry(self.worker(evidence())), assignment())
        self.assertTrue(self.results()[0]["is_error"])
        result, = self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

    def test_a_report_that_arrives_while_the_owner_stops_comes_before_an_unsent_one(self):
        worker = Session(report(evidence()), report(evidence(checks=checks("failed"), observations="x" * 9000)), reply("done"))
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

    def test_a_missing_owner_journal_cannot_confirm_an_earlier_success(self):
        worker = Session(report(evidence()), report(evidence(checks=checks("failed"), observations="x" * 9000)), reply("done"))
        self.batch(self.registry(worker), assignment())
        self.log.inbox.record_reports()
        owner = self.reload().records["files"].claim.owner
        journal = self.log.path.with_name(owner + ".jsonl")
        moved = journal.rename(journal.with_suffix(".saved"))
        result, = self.batch(self.registry(), decision("settle", outcome="accepted"))
        self.assertTrue(result.is_error, result.text)
        self.assertIn("journal", result.text)
        # Nor does a journal that belongs to another lead.
        journal.write_text(moved.read_text().replace(self.log.session_id, "0" * 32))
        result, = self.batch(self.registry(), decision("settle", proposal="again", outcome="accepted"))
        self.assertIn("journal", result.text)
        moved.replace(journal)
        self.batch(self.registry(), decision("inspect"))
        self.assertIn("unreadable", self.reload().records["files"].delivery)

    def test_a_failed_writer_audit_keeps_the_reports_it_could_read(self):
        failed = evidence(effects=["receipt"], observations="x" * 9000)
        worker = Session(report(evidence()), report(failed), reply("done"))
        self.batch(self.writer(worker), self.writing("files"))
        with patch("wippen.core.task_effects._uncertain", side_effect=OSError("missing nested journal")):
            self.batch(self.registry(), decision("inspect"))
        task = self.reload().records["files"]
        self.assertIn("receipt", task.effects)
        self.assertIn("unreadable", task.delivery)
        self.assertTrue(any("journal" in effect for effect in task.effects))

    def test_a_report_that_cannot_be_recorded_is_an_error(self):
        self.batch(self.registry(self.worker(evidence(observations="x" * 9000))), assignment())
        with patch.object(self.log, "append", side_effect=OSError("disk full")), self.assertRaisesRegex(OSError, "disk full"):
            check_holds(self.log)

    def test_a_report_that_arrives_later_replaces_one_that_did_not(self):
        for key, effects in (("files", ()), ("held", ("receipt",))):
            with self.subTest(key):
                long = evidence(observations="x" * 9000, effects=list(effects))
                worker = Session(report(long), report(evidence()), reply("done"))
                self.batch(self.registry(worker), assignment(id=key, proposal=key))
                self.batch(self.registry(), decision("inspect", id=key))
                task = self.reload().records[key]
                self.assertEqual((task.delivery, task.effects, len(task.late)), (evidence(), effects, len(effects)))
                # Looking again finds nothing new.
                self.batch(self.registry(), decision("inspect", id=key))
                self.assertEqual(self.reload().records[key], task)

    def writer(self, worker):
        write = lambda: (background.read_file_tool(self.root), *AGENT_TOOLS)
        return ToolRegistry((self.subagent(worker, teams=True, write=write), *lead_tools(True)))

    def writing(self, key):
        call = assignment(id=key, proposal=key)
        return replace(call, arguments=call.arguments | {"access": "write"})

    def test_a_person_checks_a_writer_whose_last_report_hides_its_effects(self):
        nothing = evidence(id="files")
        for index, (write, arguments, holds) in enumerate((
            (True, None, 1), (False, None, 0), (True, nothing, 0), (True, nothing | {"effects": "[]"}, 0),
            (True, {"covered": "all"}, 1), (True, nothing | {"effects": "none"}, 1),
            (True, nothing | {"more": {"effects": "receipt"}}, 1),
        )):
            with self.subTest(index):
                key = f"files{index}"
                call = self.writing(key) if write else assignment(id=key, proposal=key)
                result, = self.batch(self.writer(self.worker(arguments)), call)
                self.assertFalse(result.is_error, result.text)
                result, = self.batch(self.registry(), decision("retire", 2, id=key, proposal=key + "r", reason="Stopped"))
                task = self.reload().records[key]
                self.assertEqual((len(task.effects), result.is_error), (holds, bool(holds)))

    def test_discard_cannot_remove_a_report_that_arrived_after_the_snapshot(self):
        from wippen.core.inbox import InboxError

        self.batch(self.registry(self.worker(evidence())), assignment())
        box = self.log.inbox
        first, = box.pending()
        pending = box.pending

        def concurrent_send():
            rows = pending()
            number = self.arrive(checks=checks("failed"))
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
        former = box.receipts.tasks.records["files"].claim.owner

        def arrived(status, sender=former):
            self.arrive(sender, checks=checks(status))
            box.record_reports()
            return box.receipts.tasks.records["files"]

        # All of it is still waiting for the model, so every look sees every report again.
        for status, revision in (("failed", 2), ("passed", 3), ("passed", 3), ("failed", 4)):
            task = arrived(status)
            self.assertEqual((task.revision, task.delivery["checks"][0]["status"]), (revision, status))
            box.record_reports()
            self.assertEqual(box.receipts.tasks.records["files"], task)
            self.assertEqual(self.reload().records["files"], task)
        # A person can discard one that the ledger already knows. The next report still follows it.
        for status, revision in (("passed", 5), ("failed", 6)):
            box.discard(box.pending()[-1].sequence)
            task = arrived(status)
            self.assertEqual((task.revision, task.delivery["checks"][0]["status"]), (revision, status))
        result, = self.batch(self.registry(), decision("settle", 6, outcome="ok"))
        self.assertRegex(result.text, "^Unsettled.*Check 1 failed")
        # A former owner that repeats itself is no news either.
        self.batch(self.registry(), decision("retire", 7, reason="Stopped"))
        self.assertEqual(arrived("failed").revision, 8)
        task = arrived("passed")
        self.assertEqual((task.revision, len(task.late), task.delivery), (9, 1, None))
        # The same words from the next owner are its own report.
        self.batch(self.registry(Session(reply("done"))), assignment(revision=9, proposal="second", reason="Continue"))
        task = arrived("passed", box.receipts.tasks.records["files"].claim.owner)
        self.assertEqual((task.revision, task.delivery), (11, evidence()))
        # A late one cannot replace it.
        task = arrived("failed", former)
        self.assertEqual((task.revision, len(task.late), task.delivery), (12, 2, evidence()))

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
                log.append("tool.started", turn=1, call_id="s", name="report_task", arguments={})
                return message_id(log.session_id, log.sequence)

            read("b", "b", "2")
            read("link", "a", "1")
            read("README.md", "readme.md", "3")
            first = send()
            log.append("tool.started", turn=1, call_id="bad", name="send_message", arguments=None)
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

    def test_a_recorded_text_report_still_counts_but_a_pending_one_is_a_message(self):
        self.batch(self.registry(Session(reply("done"))), assignment())
        box, tasks = self.log.inbox, self.log.inbox.receipts.tasks
        owner = tasks.records["files"].claim.owner
        text = "task-report " + json.dumps(dict(id="files", generation=1, proposal="item", evidence=evidence()))
        for _ in range(2):
            box.enqueue("mail", text, sender=owner)
        # An older version recorded the first one like this.
        tasks.apply(self.log, "files", f"owner/{box.pending()[0].id}", "deliver", 1, owner=owner, generation=1,
                    evidence=evidence(), message=box.pending()[0].id, sequence=1)
        before = self.reload().records["files"]
        self.log.inbox.record_reports()
        self.assertEqual(self.log.inbox.receipts.tasks.records["files"], before)
        result, = self.batch(self.registry(), decision("settle", outcome="ok"))
        self.assertFalse(result.is_error, result.text)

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
