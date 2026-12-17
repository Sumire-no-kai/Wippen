"""Exercise durable child ownership and continuation with fixture models."""

from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_subagents import Session, entries, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.loop import run
from wippen.core.messages import Conversation, ToolCall
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolContext, ToolRegistry
from wippen.tools.builtins import builtin_registry
from wippen.tools.child_limits import ChildTree
from wippen.tools.subagents import SubagentTool
from wippen.tools.workspace import Workspace


def started(root):
    return {"workdir": str(root), "provider": "fixture", "model": "fixture", "system": "Fixture"}


class ChildFollowupTests(unittest.TestCase):
    def tool(self, root, log, factory):
        tree = ChildTree(max_depth=2, max_concurrent=6)
        registry, _ = builtin_registry(Workspace(root), log, tree=tree, offline_shell=True)
        return SubagentTool(
            factory, lambda: registry, workdir=root, log_dir=log.path.parent, model="fixture",
            provider="fixture", system="Fixture", context_limits=ContextLimits(100),
            select_access=True, write_tools=lambda: registry, tree=tree, price=lambda *_, **__: Decimal("0.01"),
        )

    def test_independent_review_starts_fresh_read_only_and_replays_the_exact_task(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            child = Session(reply("Missing evidence."))
            declarations = []

            @contextmanager
            def factory(definitions):
                declarations.append({tool.name for tool in definitions})
                yield child

            with EventLog(root / "logs") as log:
                registry = ToolRegistry((self.tool(root, log, factory),))
                reports = []
                original = "  Check the default.\nAlso verify the cold start.  "
                log.append("session.started", task=original + "\n\nReferenced file content", typed=original, **started(root))
                context = ToolContext(log.session_id, 1, lambda: False, lambda *args: reports.append(args) or True,
                                      agents=log.agents)
                read = {"task": "Check the default behavior.", "access": "read", "review": True}
                for extra in ({"access": "write"}, {"session_id": "a" * 32}, {"access": "write", "background": True}):
                    result = registry.execute(ToolCall("bad", "run_subagent", {**read, **extra}), context=context)
                    self.assertTrue(result.is_error)
                    self.assertIn("fresh session", result.text)
                self.assertFalse(reports)
                result = registry.execute(ToolCall("ok", "run_subagent", read), context=context)
                self.assertFalse(result.is_error, result.text)
                self.assertEqual(declarations, [{"read_file", "search_files"}])
                task = child.conversations[0].messages[0].text
                self.assertIn("counterexample", task)
                self.assertIn(original, task)
                self.assertNotIn("Referenced file content", task)
                self.assertIn("requirement that the brief leaves out", task)
                self.assertIn("Parent brief", task)
                self.assertIn("no permissions", task)
                self.assertEqual(restore(log.path, started(root)).receipts.instructions.original, original)
                self.assertTrue(task.endswith(read["task"]))
                path = log.path.parent / f"{reports[0][0]}.jsonl"
                restored = restore(path, started(root), require_finished=True)
                self.assertEqual(restored.conversation.messages[0].text, task)
                self.assertEqual(dict(restored.cost.parts)["review"].known_usd, Decimal("0.01"))

    def test_resumed_review_uses_the_second_task_and_keeps_corrections(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            child = Session(reply("Scope checked."))

            @contextmanager
            def factory(definitions):
                yield child

            with EventLog(root / "logs") as parent:
                parent.append("session.started", task=None, interactive=True, **started(root))
                parent.append("user.message", turn=1, text="Unrelated")
                parent.append("reply.finished", answer="OK", tokens=1)
                long = "Second task " + "é" * 5000 + "TAIL"
                parent.append("user.message", turn=2, text=long, typed=long)
                parent.inbox.enqueue("steer", "Preserve this correction")
                parent.inbox.commit(parent.inbox.pending(), new_input=False, turn=2)
                parent.append("reply.finished", answer="OK", tokens=1)
            saved = restore(parent.path, started(root))
            with EventLog.reopen(parent.path, saved.session_id, saved.sequence, saved.read_size) as log:
                log.inbox.receipts = saved.receipts
                registry = ToolRegistry((self.tool(root, log, factory),))
                context = ToolContext(log.session_id, 3, lambda: False, lambda *_: True, agents=log.agents)
                call = ToolCall("review", "run_subagent", {"task": "Inspect", "access": "read", "review": True})
                result = registry.execute(call, context=context)
                self.assertFalse(result.is_error, result.text)
                task = child.conversations[0].messages[0].text
                self.assertIn("Second task", task)
                self.assertIn("truncated", task)
                self.assertIn("Preserve this correction", task)
                self.assertNotIn("TAIL", task)
                self.assertNotIn("Unrelated", task)
                self.assertNotIn("\ufffd", task)

    def test_followup_after_parent_resume_restores_child_and_charges_only_new_work(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            parent = EventLog(root / "logs")
            initial = Session(reply("First child answer.", tokens=5))
            follow = Session(reply(calls=(ToolCall("blocked", "write_file", {"path": "blocked.txt", "text": "unsafe"}),),
                                   tokens=2), reply("Second child answer.", tokens=3))
            sessions = iter((initial, follow))
            declarations = []

            @contextmanager
            def factory(definitions):
                declarations.append({tool.name for tool in definitions})
                yield next(sessions)

            registry = ToolRegistry((self.tool(root, parent, factory),))
            params = started(root)
            with parent:
                parent.append("session.started", task="Delegate.", **params)
                result = run(
                    Session(reply(calls=(ToolCall("first", "run_subagent", {"task": "First task.", "access": "write"}),)),
                            reply("Parent answer.")), parent, root, conversation=Conversation.start("Delegate."),
                    first_turn=1, context_limits=ContextLimits(100), max_turns=None, token_budget=None,
                    on_text=lambda _: None, registry=registry,
                )
                parent.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
            previous = restore(parent.path, params)
            first_link, = [row["data"] for row in entries(parent.path) if row["event"] == "subagent.linked"]
            child_id = first_link["child_session_id"]
            self.assertIn(child_id, result.conversation.messages[-2].results[0].text)
            reopened = EventLog.reopen(previous.path, previous.session_id, previous.sequence, previous.read_size,
                                       version=previous.version, cost=previous.cost)
            with reopened:
                reopened.append("session.resumed", after_sequence=previous.sequence, **params)
                continued = execute_tool_batch((
                    ToolCall("follow", "run_subagent", {"task": "Follow-up task.", "access": "read", "session_id": child_id}),
                ), registry, reopened, previous.last_turn + 1)
            self.assertEqual(continued.results[0].text, f"Second child answer.\n\nChild session ID: {child_id}")
            first, answer, grant = [m.text for m in follow.conversations[0].messages]
            self.assertEqual((first, answer), ("First task.", "First child answer."))
            self.assertIn("read-only", grant)
            self.assertIn("read_file", grant)
            self.assertNotIn("write_file", grant)
            self.assertTrue(grant.endswith("\n\nFollow-up task."))
            self.assertIn("write_file", declarations[0])
            self.assertNotIn("write_file", declarations[1])
            self.assertFalse((root / "blocked.txt").exists())
            links = [row["data"] for row in entries(parent.path) if row["event"] == "subagent.linked"]
            self.assertEqual([(row["child_session_id"], row["tokens"], row["cost"]["total_usd"]) for row in links],
                             [(child_id, 5, "0.01"), (child_id, 5, "0.02")])
            child_log = parent.path.parent / f"{child_id}.jsonl"
            self.assertEqual([row["event"] for row in entries(child_log)].count("session.resumed"), 1)
            self.assertEqual([row["data"]["text"] for row in entries(child_log)
                              if row["event"] == "user.message"][-1], grant)
            self.assertEqual(restore(child_log, params).tokens, 10)

    def test_resumed_writer_keeps_versions_from_parallel_child_reads(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "notes.txt"
            target.write_text("original", encoding="utf-8")
            (root / "other.txt").write_text("another file", encoding="utf-8")
            parent = EventLog(root / "logs")
            read = ToolCall("read", "read_file", {"path": target.name})
            other = ToolCall("other", "read_file", {"path": "other.txt"})
            write = ToolCall("write", "write_file", {"path": target.name, "text": "replacement"})
            initial = Session(reply(calls=(read, other)), reply("Read both files."))
            follow = Session(reply(calls=(write,)), reply("Tried to write."))
            sessions = iter((initial, follow))

            @contextmanager
            def factory(_):
                yield next(sessions)

            registry = ToolRegistry((self.tool(root, parent, factory),))

            def execute(call_id, task, turn, **arguments):
                return execute_tool_batch(
                    (ToolCall(call_id, "run_subagent", {"task": task, "access": "write", **arguments}),),
                    registry, parent, turn, approve=lambda _: ToolApproval(True, "user"),
                ).results[0]

            with parent:
                parent.append("session.started", task="Delegate.", **started(root))
                first = execute("first", "Read both files.", 1)
                self.assertFalse(first.is_error, first.text)
                first_link, = [row["data"] for row in entries(parent.path) if row["event"] == "subagent.linked"]
                child_id = first_link["child_session_id"]
                child_log = parent.path.parent / f"{child_id}.jsonl"
                observations = restore(child_log, started(root)).file_versions
                self.assertEqual(set(observations), {str(target), str(root / "other.txt")})
                self.assertEqual(parent.file_versions, {})

                target.write_text("outside change", encoding="utf-8")
                continued = execute("follow", "Replace the notes.", 2, session_id=child_id)
                self.assertFalse(continued.is_error, continued.text)

            stale = follow.conversations[-1].messages[-1].results[0]
            self.assertTrue(stale.is_error, stale.text)
            self.assertIn("Read it again", stale.text)
            self.assertEqual(target.read_text(), "outside change")
            self.assertEqual(restore(child_log, started(root)).file_versions, observations)

    def test_refuses_unowned_and_running_children_before_model_startup(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            parent = EventLog(root / "logs")
            child = EventLog(root / "logs")

            @contextmanager
            def factory(_):
                self.fail("A refused follow-up opened a model client.")
                yield

            registry = ToolRegistry((self.tool(root, parent, factory),))
            arguments = {"task": "Follow up.", "access": "read", "session_id": child.session_id}
            context = ToolContext(parent.session_id, 1, lambda: False, lambda *_: True)
            with parent, child:
                child.append("session.started", task="Read.", parent_session_id=parent.session_id, **started(root))
                parent.append("session.started", task="Delegate.", **started(root))
                result = registry.execute(ToolCall("unowned", "run_subagent", arguments), context=context)
                self.assertIn("did not start", result.text)
                parent.append("subagent.linked", child_session_id=child.session_id, call_id="initial", turn=1, tokens=None)
                result = registry.execute(ToolCall("active", "run_subagent", arguments), context=context)
                self.assertIn("still running", result.text)
