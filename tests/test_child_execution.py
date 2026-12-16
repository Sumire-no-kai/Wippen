"""Check tree-wide admission and cancellation without paid model requests."""

from contextlib import ExitStack, contextmanager
from decimal import Decimal
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread, get_ident
from time import monotonic, sleep
import unittest

from test_subagents import Session, entries, make_tool, reply
from wippen.core.context import ContextLimits
from wippen.core.cost import SharedCostAllowance
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import ToolFailureStreak, execute_tool_batch, plan_tool_groups
from wippen.core.tool_registry import Tool, ToolApproval, ToolContext, ToolDefinition, ToolError, ToolRegistry
from wippen.tools.builtins import builtin_registry
from wippen.tools.child_limits import ChildTree, WorkspaceWrite
from wippen.tools.file_tools import read_file_tool
from wippen.tools.subagents import CHILD_EXECUTION, SubagentTool
from wippen.tools.workspace import Workspace, WorkspaceRoot


class ChildExecutionTests(unittest.TestCase):
    def test_skipped_duplicate_reads_do_not_trigger_the_repeated_failure_limit(self):
        seen = []

        def investigate(args):
            seen.append(args["task"])
            return args["task"]

        calls = tuple(ToolCall(str(i), "run_subagent", {"task": task, "access": "read"})
                      for i, task in enumerate(["same"] * 6 + ["distinct"]))
        registry = ToolRegistry((Tool(CHILD_EXECUTION, investigate),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            batch = execute_tool_batch(calls, registry, log, 1, failure_streak=ToolFailureStreak())
            self.assertFalse(batch.stopped_after_repetition)
            self.assertEqual(seen, ["same", "distinct"])
            self.assertEqual([r.call_id for r in batch.results], [call.id for call in calls])
            self.assertEqual(sum(r.is_error for r in batch.results), 5)

    def test_duplicate_reviews_are_distinct_from_ordinary_investigations(self):
        read = {"task": "Check the defaults", "access": "read"}
        calls = tuple(ToolCall(str(i), "run_subagent", {**read, **extra})
                      for i, extra in enumerate(({}, {"review": True}, {"review": False}, {"review": True})))
        registry = ToolRegistry((Tool(CHILD_EXECUTION, lambda args: "checked"),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            batch = execute_tool_batch(calls, registry, log, 1)
            self.assertEqual([r.is_error for r in batch.results], [False, False, True, True])

    def test_followups_and_background_calls_are_never_coalesced(self):
        read = {"task": "Review changes", "access": "read"}
        calls = tuple(ToolCall(str(i), "run_subagent", {**read, **extra})
                      for i, extra in enumerate(({}, {"session_id": "a" * 32},
                                                 {"background": True}, {"background": True}, {})))
        registry = ToolRegistry((Tool(CHILD_EXECUTION, lambda args: "checked"),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            batch = execute_tool_batch(calls, registry, log, 1)
            self.assertEqual([r.text for r in batch.results], ["checked"] * len(calls))

    def test_foreground_writers_are_barriers_and_reads_remain_parallel(self):
        calls = tuple(ToolCall(str(i), "run_subagent", {"access": access, "task": task})
                      for i, (access, task) in enumerate((
                          ("write", "first"), ("write", "second"), ("read", "A"), ("read", "B"),
                          ("read", "A"), ("write", "third"), ("read", "A"),
                      )))
        seen = []

        def planner(proposed, eligible):
            groups = plan_tool_groups(proposed, eligible)
            self.assertEqual(groups, ((0,), (1,), (2, 3, 4), (5,), (6,)))
            return groups

        def record(args):
            seen.append(args["task"])
            return args["task"]

        registry = ToolRegistry((Tool(CHILD_EXECUTION, record),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            batch = execute_tool_batch(calls, registry, log, 1, planner=planner)
            self.assertEqual(seen[:2], ["first", "second"])
            self.assertCountEqual(seen[2:4], ["A", "B"])
            self.assertEqual(seen[4:], ["third", "A"])
            self.assertEqual([r.call_id for r in batch.results], [call.id for call in calls])
            self.assertEqual([r.call_id for r in batch.results if r.is_error], ["4"])
            self.assertIn("Duplicate", batch.results[4].text)
            seen.clear()
            stopped = execute_tool_batch(calls[:2], registry, log, 2, should_cancel=lambda: bool(seen))
            self.assertTrue(stopped.cancelled)
            self.assertEqual(seen, ["first"])
            self.assertEqual(len(stopped.results), 2)

    def test_child_slots_are_shared_by_depth_and_release_on_exit(self):
        tree = ChildTree(max_depth=2, max_concurrent=2)
        with tree.child(1), tree.child(2):
            with self.assertRaisesRegex(ToolError, "limit is reached"), tree.child(1):
                self.fail("A third descendant was admitted.")
        with tree.child(2):
            with self.assertRaisesRegex(ToolError, "depth limit"), tree.child(3):
                self.fail("An over-depth descendant was admitted.")

    def test_child_budget_divides_by_batch_count_not_the_slot_default(self):
        for count in (1, 3):
            with self.subTest(count=count), TemporaryDirectory() as tmp:
                root = Path(tmp)
                log = EventLog(root / "logs")
                tree = ChildTree(max_depth=2, max_concurrent=6)

                @contextmanager
                def factory(_):
                    yield Session(reply("Done.", tokens=1))

                tool = SubagentTool(
                    factory, lambda: (read_file_tool(root),), workdir=root, log_dir=root / "logs",
                    model="fixture", provider="fixture", system="Fixture", context_limits=ContextLimits(100),
                    tree=tree, price=lambda *_, **__: Decimal("0.01"),
                )
                calls = tuple(ToolCall(str(i), tool.definition.name, {"task": "Read."}) for i in range(count))
                with log:
                    result = execute_tool_batch(calls, ToolRegistry((tool,)), log, 1, available_tokens=600,
                                                cost_allowance=SharedCostAllowance(Decimal("1.20")))
                self.assertTrue(all(not item.is_error for item in result.results), result.results)
                children = [entries(path)[0]["data"] for path in (root / "logs").glob("*.jsonl") if path != log.path]
                self.assertEqual(len(children), count)
                for data in children:
                    self.assertEqual(data["token_budget"], 600 // count)
                    self.assertEqual(Decimal(data["max_cost"]), Decimal("1.20") / count)

    def test_user_can_configure_above_the_trial_limits(self):
        tree = ChildTree(max_depth=3, max_concurrent=9)
        with ExitStack() as active:
            for _ in range(9):
                active.enter_context(tree.child(3))
            with self.assertRaisesRegex(ToolError, "limit is reached"), tree.child(1):
                self.fail("The configured pool admitted a tenth descendant.")

    def test_child_write_approval_runs_on_main_thread_and_respects_workspace_scope(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work, reference = root / "work", root / "reference"
            work.mkdir()
            reference.mkdir()
            workspace = Workspace(work)
            workspace.add_root(WorkspaceRoot.from_path(reference))
            tree = ChildTree(max_depth=2, max_concurrent=6)
            parent_threads = []
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(workspace, log, tree=tree)

            @contextmanager
            def factory(definitions):
                if any(tool.name == "write_file" for tool in definitions):
                    yield Session(reply(calls=(
                        ToolCall("ok", "write_file", {"path": "allowed.txt", "text": "written"}),
                        ToolCall("denied", "write_file", {"path": str(reference / "denied.txt"), "text": "blocked"}),
                    )), reply("Write turn complete."))
                else:
                    yield Session(reply("Read turn complete."))

            delegate = SubagentTool(
                factory, lambda: registry, workdir=work, log_dir=root / "logs", model="fixture",
                provider="fixture", system="Fixture", context_limits=ContextLimits(100),
                tree=tree, select_access=True, write_tools=lambda: registry,
            )

            def approve(call):
                parent_threads.append((get_ident(), call.id))
                return ToolApproval(True, "user")

            with log:
                batch = execute_tool_batch((
                    ToolCall("writer", "run_subagent", {"task": "Make a fixture file.", "access": "write"}),
                    ToolCall("reader", "run_subagent", {"task": "Read the fixture.", "access": "read"}),
                ), ToolRegistry((delegate,)), log, 1, approve=approve)
            self.assertEqual([result.text.splitlines()[0] for result in batch.results], ["Write turn complete.", "Read turn complete."])
            self.assertEqual(parent_threads, [(get_ident(), "ok")])
            self.assertEqual((work / "allowed.txt").read_text(), "written")
            self.assertFalse((reference / "denied.txt").exists())
            children = [entries(path) for path in (root / "logs").glob("*.jsonl") if path != log.path]
            writer, = [rows for rows in children if rows[0]["data"]["child_workspace_write"]]
            self.assertEqual([(row["data"]["call_id"], row["data"]["approved"]) for row in writer
                              if row["event"] == "tool.approval"], [("ok", True), ("denied", False)])

    def test_nested_write_returns_to_the_primary_approval_callback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree = ChildTree(max_depth=2, max_concurrent=6)
            log = EventLog(root / "logs")
            config = dict(workdir=root, log_dir=root / "logs", model="fixture", provider="fixture",
                          system="Fixture", context_limits=ContextLimits(100), tree=tree, select_access=True)

            @contextmanager
            def grandchild(_):
                yield Session(reply(calls=(ToolCall("edit", "write_file", {"path": "nested.txt", "text": "nested"}),)),
                              reply("Nested operation complete."))

            inner_registry, _ = builtin_registry(Workspace(root), log, tree=tree)
            nested = SubagentTool(grandchild, lambda: inner_registry, write_tools=lambda: inner_registry,
                                  depth=2, **config)
            outer_registry, _ = builtin_registry(Workspace(root), log, tree=tree, extra_tools=(nested,))

            @contextmanager
            def child(_):
                yield Session(reply(calls=(ToolCall("inner", "run_subagent", {"task": "Write.", "access": "write"}),)),
                              reply("Child complete."))

            outer = SubagentTool(child, lambda: outer_registry, write_tools=lambda: outer_registry, **config)
            approved = []

            def approve(call):
                approved.append((call.id, get_ident()))
                return ToolApproval(True, "user")

            with log:
                batch = execute_tool_batch((ToolCall("outer", "run_subagent", {"task": "Delegate.", "access": "write"}),),
                                           ToolRegistry((outer,)), log, 1, approve=approve)
            self.assertEqual(batch.results[0].text.splitlines()[0], "Child complete.")
            self.assertEqual(approved, [("edit", get_ident())])
            self.assertEqual((root / "nested.txt").read_text(), "nested")
            levels = sorted(rows[0]["data"]["child_depth"] for path in (root / "logs").glob("*.jsonl")
                            if path != log.path and (rows := entries(path)))
            self.assertEqual(levels, [1, 2])

    def test_a_read_only_parent_cannot_grant_write_access(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            @contextmanager
            def unused(_):
                self.fail("The child got a model client with unapproved write access.")
                yield

            child = SubagentTool(unused, lambda: (), workdir=root, log_dir=root, model="fixture",
                                 provider="fixture", system="Fixture", context_limits=ContextLimits(100),
                                 select_access=True, depth=2, tree=ChildTree(max_depth=2, max_concurrent=6))
            result = ToolRegistry((child,)).execute(
                ToolCall("run", "run_subagent", {"task": "Write a file.", "access": "write"}),
                context=ToolContext("parent", 1, lambda: False, lambda *_: True),
            )
            self.assertTrue(result.is_error)
            self.assertIn("cannot grant", result.text)

    def test_child_slot_survives_cancellation_until_client_closes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            closing, closed, cancel = Event(), Event(), Event()
            tree = ChildTree(max_depth=2, max_concurrent=1)

            @contextmanager
            def client(_):
                try:
                    yield Session(reply("Done."))
                finally:
                    closing.set()
                    closed.wait(2)

            delegate = make_tool(root, client, tree=tree)
            context = ToolContext("parent", 1, cancel.is_set, lambda *_: True)
            call = ToolCall("delegate", delegate.definition.name, {"task": "Read the fixture."})
            worker_results = []
            registry = ToolRegistry((delegate,))
            worker = Thread(target=lambda: worker_results.append(registry.execute(call, context=context)))
            worker.start()
            try:
                self.assertTrue(closing.wait(1))
                cancel.set()
                with self.assertRaisesRegex(ToolError, "limit is reached"), tree.child(1):
                    self.fail("The cancelled child still owns its client.")
            finally:
                closed.set()
                worker.join()
            self.assertTrue(worker_results[0].is_error)
            with tree.child(1):
                pass

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1"
                         and sys.platform in {"darwin", "linux"}, "requires a native sandbox")
    def test_native_read_only_root_is_enforced_by_file_tools_shell_and_child(self):
        """Write to the primary root and refuse the read-only root through each entry point.

        The parent's file tools and shell and a write-capable child's file tools
        and shell each make a control write in the primary root and a write in
        the read-only root. Only shell processes have a private temporary
        directory, so the shells also write there before the refused write.
        That a child with narrower grants keeps them is covered by
        test_child_write_approval_runs_on_main_thread_and_respects_workspace_scope,
        test_a_read_only_parent_cannot_grant_write_access and
        test_native_write_child_runs_only_after_primary_approval: a read child
        gets neither write tools nor a shell.
        """
        from wippen.tools.workspace import WorkspaceRoot

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            reference = root / "reference"
            reference.mkdir()
            workspace = Workspace(root)
            workspace.add_root(WorkspaceRoot.from_path(reference))
            tree = ChildTree(max_depth=2, max_concurrent=6)
            log = EventLog(root / "logs")
            primary, _ = builtin_registry(workspace, log, tree=tree, offline_shell=True)
            child_tools, _ = builtin_registry(workspace.snapshot(), log, tree=tree, offline_shell=True, child_shell=True)

            def calls(prefix):
                def write(label, path):
                    return ToolCall(f"{prefix}-{label}", "write_file", {"path": path, "text": "fixture"})
                # Each step runs only if the one before it succeeded, so the
                # output shows that the controls passed before the refusal.
                shell = (
                    f'printf allowed > {prefix}-shell && touch "$TMPDIR/control" && echo private temp written && '
                    f'printf forbidden > reference/{prefix}-shell'
                )
                return (
                    write("file", prefix + "-file"),
                    write("reference", "reference/" + prefix + "-file"),
                    ToolCall(prefix + "-shell", "run_command", {"command": shell}),
                )

            @contextmanager
            def factory(_):
                yield Session(reply(calls=calls("child")), reply("Completed fixture."))

            child = SubagentTool(
                factory, lambda: child_tools, workdir=root, log_dir=root / "logs", model="fixture",
                provider="fixture", system="Fixture", context_limits=ContextLimits(100), tree=tree,
                select_access=True, write_tools=lambda: child_tools, allow_commands=True,
            )
            approve = lambda _: ToolApproval(True, "user")
            with log:
                batch = execute_tool_batch((*calls("parent"), ToolCall(
                    "delegate", "run_subagent", {"task": "Check writes.", "access": "write"},
                )), primary.with_tools((child,)), log, 1, approve=approve)

            def assert_refused_after_controls(text, prefix):
                self.assertFalse(text.startswith("Exit code: 0\n"), text)
                self.assertIn("private temp written", text)
                # macOS reports "Operation not permitted" and Linux "Read-only
                # file system", in both cases naming the read-only path.
                self.assertIn(f"reference/{prefix}-shell", text)
                self.assertTrue(any(reason in text for reason in ("Operation not permitted", "Read-only file system")),
                                text)

            self.assertFalse(batch.results[0].is_error)
            self.assertIn("read-only workspace directory", batch.results[1].text)
            assert_refused_after_controls(batch.results[2].text, "parent")
            self.assertFalse(batch.results[-1].is_error)
            child_path = next(path for path in (root / "logs").glob("*.jsonl") if path != log.path)
            results = {event["data"]["call_id"]: event["data"] for event in entries(child_path)
                       if event["event"] == "tool.finished"}
            self.assertFalse(results["child-file"]["is_error"])
            self.assertIn("read-only workspace directory", results["child-reference"]["text"])
            assert_refused_after_controls(results["child-shell"]["text"], "child")
            for prefix in ("parent", "child"):
                self.assertEqual((root / f"{prefix}-file").read_text(), "fixture")
                self.assertEqual((root / f"{prefix}-shell").read_text(), "allowed")
            self.assertEqual(list(reference.iterdir()), [])

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1"
                         and sys.platform in {"darwin", "linux"}, "requires a native sandbox")
    def test_native_sibling_cannot_reuse_another_childs_network_grant(self):
        """Check that a child reaches only what its own broker session admits.

        Production child shells are offline, so no production path gives a
        child a broker yet. This fixture injects them: the first child shares
        the parent's NetworkSession, whose preapproved entry admits the local
        origin, and the second gets a separate NetworkSession with no entries,
        standing in for a narrower scope. Both run through SubagentTool, a
        child registry and the confined shell, one after the other because
        write-capable children share the writer lease. The second child cannot
        reach the origin the first child's session admits, and no invocation
        reaches an unlisted private service. The fixture does not exercise one
        session serving siblings with different scopes: remembered interactive
        grants are keyed by workspace scope, but through the registry a local
        origin is admitted only by a preapproved entry, which every scope shares.
        """
        from shlex import join
        from test_managed_shell import origin
        from wippen.safety.managed_network import NetworkSession
        from wippen.safety.outbound_policy import Destination

        with TemporaryDirectory() as tmp, origin() as (port, requests), origin() as (other, rejected):
            root = Path(tmp).resolve()
            workspace = Workspace(root)
            log = EventLog(root / "logs")
            tree = ChildTree(max_depth=2, max_concurrent=6)
            broker = NetworkSession(preapproved={Destination("127.0.0.1", port)})
            self.addCleanup(broker.close)
            parent_tools, _ = builtin_registry(workspace, log, tree=tree, offline_shell=True, network=broker)
            narrower = NetworkSession()
            self.addCleanup(narrower.close)
            child_registries = iter(
                builtin_registry(workspace.snapshot(), log, tree=tree, offline_shell=True,
                                 child_shell=True, network=network)[0]
                for network in (broker, narrower)
            )
            names = iter(("child-a", "child-b"))
            code = """
import sys
from urllib.request import urlopen
from urllib.error import URLError

mode, allowed, other = sys.argv[1:]
if mode in ("parent", "child-a"):
    assert urlopen(f'http://127.0.0.1:{allowed}/approved-{mode}', timeout=2).read() == b'managed response'
else:
    try:
        urlopen(f'http://127.0.0.1:{allowed}/{mode}', timeout=2).close()
    except URLError:
        pass
    else:
        raise AssertionError("another invocation grant was exposed")
try:
    urlopen(f'http://127.0.0.1:{other}/{mode}', timeout=2).close()
except URLError:
    pass
else:
    raise AssertionError('unapproved private service was reachable')
"""
            def tool_call(mode):
                command = join([sys.executable, "-c", code, mode, str(port), str(other)])
                return ToolCall(mode, "run_command", {"command": command})

            @contextmanager
            def factory(_):
                yield Session(reply(calls=(tool_call(next(names)),)), reply("Completed fixture."))

            child = SubagentTool(
                factory, lambda: next(child_registries), workdir=root, log_dir=root / "logs", model="fixture",
                provider="fixture", system="Fixture", context_limits=ContextLimits(100), tree=tree,
                select_access=True, write_tools=lambda: next(child_registries), allow_commands=True,
            )
            approve = lambda _: ToolApproval(True, "user")
            registry = parent_tools.with_tools((child,))
            with log:
                batch = execute_tool_batch((tool_call("parent"),), registry, log, 1, approve=approve)
                # Write-capable children share one writer lease. Each sibling
                # must actually reach its shell for the network check to count.
                for turn, name in enumerate(("one", "two"), 2):
                    call = ToolCall(name, "run_subagent", {"task": "Check network.", "access": "write"})
                    result = execute_tool_batch((call,), registry, log, turn, approve=approve)
                    self.assertFalse(result.results[0].is_error)
            self.assertTrue(batch.results[0].text.startswith("Exit code: 0\n"), batch.results[0].text)
            replies = [row["data"]["text"] for path in (root / "logs").glob("*.jsonl") if path != log.path
                       for row in entries(path) if row["event"] == "tool.finished"]
            self.assertEqual(replies, ["Exit code: 0\n", "Exit code: 0\n"])
            self.assertEqual(requests, ["/approved-parent", "/approved-child-a"])
            self.assertEqual(rejected, [])

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1"
                         and sys.platform in {"darwin", "linux"}, "requires a native sandbox")
    def test_native_write_child_runs_only_after_primary_approval(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tree = ChildTree(max_depth=2, max_concurrent=6)
            log = EventLog(root / "logs")
            registry, _ = builtin_registry(Workspace(root), log, tree=tree, offline_shell=True, child_shell=True)
            approved = []

            @contextmanager
            def factory(definitions):
                shell = next((tool for tool in definitions if tool.name == "run_command"), None)
                if shell is None:
                    yield Session(reply("Read only."))
                    return
                self.assertIn("confined and offline", shell.description)
                yield Session(reply(calls=(ToolCall("command", "run_command", {"command": "printf once > ran"}),)),
                              reply("Shell finished."))

            child = SubagentTool(factory, lambda: registry, workdir=root, log_dir=root / "logs", model="fixture",
                                 provider="fixture", system="Fixture", context_limits=ContextLimits(100), tree=tree,
                                 select_access=True, write_tools=lambda: registry, allow_commands=True)

            def approve(call):
                self.assertFalse((root / "ran").exists())
                approved.append((call.id, get_ident()))
                return ToolApproval(True, "user")

            with log:
                result = execute_tool_batch((
                    ToolCall("reader", "run_subagent", {"task": "Read.", "access": "read"}),
                    ToolCall("writer", "run_subagent", {"task": "Write a marker.", "access": "write"}),
                ), ToolRegistry((child,)), log, 1, approve=approve)
            self.assertEqual([item.text.splitlines()[0] for item in result.results], ["Read only.", "Shell finished."])
            self.assertEqual(approved, [("command", get_ident())])
            self.assertEqual((root / "ran").read_text(), "once")

    @unittest.skipUnless(os.environ.get("WIPPEN_TEST_SANDBOX") == "1"
                         and sys.platform in {"darwin", "linux"}, "requires a native sandbox")
    def test_native_cancelled_child_shell_stops_before_releasing_lease(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tree = ChildTree(max_depth=2, max_concurrent=6)
            cancelled = Event()
            registry, _ = builtin_registry(Workspace(root), EventLog(root / "logs"), tree=tree,
                                           offline_shell=True, child_shell=True)
            context = ToolContext("child", 1, cancelled.is_set, lambda *_: True)
            call = ToolCall("test", "run_command", {"command": "touch started; sleep 8; touch late"})
            finished = []

            def run():
                try:
                    registry.execute(call, approve=lambda _: ToolApproval(True, "user"), context=context)
                except KeyboardInterrupt:
                    finished.append(True)

            thread = Thread(target=run)
            thread.start()
            try:
                deadline = monotonic() + 3
                while not (root / "started").exists() and monotonic() < deadline:
                    sleep(.02)
                self.assertTrue((root / "started").exists())
                with self.assertRaisesRegex(ToolError, "already writing"), tree.write(lambda: False):
                    self.fail("The shell should retain the writer lease.")
            finally:
                cancelled.set()
                thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(finished, [True])
            self.assertFalse((root / "late").exists())
            with tree.write(lambda: False):
                pass

    def test_cancelled_writer_keeps_lease_until_handler_exits(self):
        started, cancelled, finish = Event(), Event(), Event()
        tree = ChildTree(max_depth=2, max_concurrent=6)

        def handler(_):
            started.set()
            finish.wait(2)
            return "stopped"

        definition = ToolDefinition("write_file", "Write fixture", {"type": "object"}, read_only=False)
        resource = WorkspaceWrite(Tool(definition, handler), tree)
        context = ToolContext("child", 1, cancelled.is_set, lambda *_: True)
        call = ToolCall("child-write", "write_file", {})
        thread = Thread(target=resource.invoke, args=(call, context))
        thread.start()
        try:
            self.assertTrue(started.wait(1))
            cancelled.set()
            with self.assertRaisesRegex(ToolError, "already writing"), tree.write(lambda: False):
                self.fail("Cancellation released the lease while the handler was still running.")
        finally:
            finish.set()
            thread.join()
        with tree.write(lambda: False):
            pass
