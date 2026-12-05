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
from wippen.core.tool_registry import ToolContext, ToolRegistry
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
            self.assertEqual([m.text for m in follow.conversations[0].messages],
                             ["First task.", "First child answer.", "Follow-up task."])
            self.assertIn("write_file", declarations[0])
            self.assertNotIn("write_file", declarations[1])
            self.assertFalse((root / "blocked.txt").exists())
            links = [row["data"] for row in entries(parent.path) if row["event"] == "subagent.linked"]
            self.assertEqual([(row["child_session_id"], row["tokens"], row["cost"]["total_usd"]) for row in links],
                             [(child_id, 5, "0.01"), (child_id, 5, "0.02")])
            child_log = parent.path.parent / f"{child_id}.jsonl"
            self.assertEqual([row["event"] for row in entries(child_log)].count("session.resumed"), 1)
            self.assertEqual(restore(child_log, params).tokens, 10)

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
