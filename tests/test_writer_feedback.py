"""Check the replay boundary and the message delivered to simulated child models."""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bench.writer_feedback import BUSY, analyse, competing_launch
from test_subagents import Session, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch, plan_tool_groups
from wippen.core.tool_registry import ToolApproval, ToolRegistry
from wippen.tools.builtins import builtin_registry
from wippen.tools.child_limits import ChildTree
from wippen.tools.subagents import SubagentTool
from wippen.tools.workspace import Workspace


def event(kind, **data):
    return dict(event=kind, data=data)


class WriterFeedbackTests(unittest.TestCase):
    def test_only_the_first_tool_on_the_next_model_turn_is_a_response(self):
        def attempt(key, turn):
            return [
                event("tool.started", call_id=key, name="edit_file", turn=turn, arguments={}),
                event("tool.finished", call_id=key, status="completed", text=BUSY, is_error=True),
            ]

        counts = Counter()
        rows = [*attempt("first", 1), *attempt("second", 1),
                event("model.started", turn=2), event("model.started", turn=3), *attempt("later", 3)]
        self.assertEqual(analyse(rows, counts), 3)
        self.assertEqual(counts["next: no tool"], 2)
        self.assertEqual(counts["no further request"], 1)
        counts.clear()
        analyse([*attempt("a", 1), event("model.started", turn=2), *attempt("b", 2)], counts)
        self.assertEqual(counts["next: same edit busy"], 1)

    def test_other_turns_readers_and_background_launches_do_not_count_as_foreground_siblings(self):
        def launch(key, turn=1, access="write", background=False):
            return event("tool.started", name="run_subagent", turn=turn, call_id=key,
                         arguments=dict(access=access, background=background))

        start = dict(parent_turn=1, parent_call_id="a")
        rows = [launch("a"), launch("b", 2), launch("c", access="read"), launch("d", background=True)]
        self.assertFalse(competing_launch(start, rows))
        self.assertTrue(competing_launch(start, rows + [launch("e")]))

    def test_foreground_batches_and_an_independently_held_lease(self):
        with TemporaryDirectory() as tmp, EventLog(Path(tmp) / "logs") as log:
            root = Path(tmp)
            tree = ChildTree(max_depth=1, max_concurrent=2)
            registry, _ = builtin_registry(Workspace(root), log, tree=tree)
            sessions = []

            @contextmanager
            def factory(definitions):
                self.assertNotIn("wait", {d.name for d in definitions})
                name = f"child-{len(sessions)}.txt"
                (root / name).write_text("before", encoding="utf-8")
                edit = ToolCall("edit", "edit_file", dict(path=name, old_text="before", new_text="after"))
                child = Session(reply(calls=(edit,)), reply("Finished."))
                sessions.append(child)
                yield child

            delegate = SubagentTool(
                factory, lambda: registry, write_tools=lambda: registry, tree=tree, select_access=True,
                workdir=root, log_dir=root / "logs", model="fixture", provider="fixture",
                system="Fixture", context_limits=ContextLimits(100),
            )
            tools = ToolRegistry((delegate,))

            def schedule(calls, eligible):
                groups = plan_tool_groups(calls, eligible)
                self.assertEqual(groups, tuple((i,) for i in range(len(calls))))
                return groups

            def dispatch(turn, size):
                calls = tuple(ToolCall(f"{turn}-{i}", "run_subagent", dict(task=f"Edit {i}", access="write"))
                              for i in range(size))
                batch = execute_tool_batch(calls, tools, log, turn, planner=schedule,
                                           approve=lambda _: ToolApproval(True, "user"))
                self.assertFalse(any(r.is_error for r in batch.results))
                return [s.conversations[1].messages[-1].results[0] for s in sessions[-size:]]

            self.assertFalse(any(r.is_error for r in dispatch(1, 2)))
            with tree.write(lambda: False):
                busy, = dispatch(2, 1)
                self.assertTrue(busy.is_error)
                self.assertEqual(busy.text, BUSY)
                self.assertEqual((root / "child-2.txt").read_text(encoding="utf-8"), "before")
            self.assertFalse(dispatch(3, 1)[0].is_error)
