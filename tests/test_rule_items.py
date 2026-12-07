"""Exercise personal rule stores and their replay boundary without a provider."""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from wippen.core.events import EventLog
from wippen.core.rule_items import FileRules, Item, RuleError, check_caps, project_identity
from wippen.core.sessions import restore
from wippen.safety.policy import PermissionPolicy, Rule


def instruction(identifier, text):
    return {"id": identifier, "kind": "instruction", "text": text, "added_at": "2026-12-07T00:00:00Z"}


class RuleItemsTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch).resolve()
        self.config = self.root / "config"
        self.work = self.root / "work"
        self.work.mkdir()

    def load(self, workdir=None):
        return FileRules.load(self.config, workdir or self.work)

    def test_both_scopes_and_private_roundtrip(self):
        initial = self.load()
        first = Item.parse(instruction("a", "All projects") | {"future": 1})
        second = Item.parse(instruction("b", "Project only"))
        initial.all.write((first,))
        initial.project.write((second,), project=self.work)
        saved = self.load()
        self.assertEqual(saved.items, (first, second))
        self.assertEqual(saved.project.data["project"], str(self.work))
        self.assertIn("All projects:\n- [a] All projects", saved.prompt())
        self.assertIn("This project, me only:\n- [b] Project only", saved.prompt())
        if os.name != "nt":
            self.assertEqual(saved.project.path.stat().st_mode & 0o777, 0o600)
        saved.all.path.write_text(json.dumps(saved.all.data | {"future_top": [1]}), encoding="utf-8")
        self.load().all.write((first, second))
        self.assertEqual(json.loads(saved.all.path.read_text(encoding="utf-8"))["future_top"], [1])

    def test_linked_worktree_and_subdirectories_share_rules(self):
        main_git = self.work / ".git"
        admin = main_git / "worktrees" / "linked"
        admin.mkdir(parents=True)
        linked = self.root / "linked"
        nested = linked / "src"
        nested.mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        (admin / "commondir").write_text("../..\n", encoding="utf-8")
        # Git records the worktree's .git file in the administrative directory.
        (admin / "gitdir").write_text(f"{linked / '.git'}\n", encoding="utf-8")
        self.assertEqual(project_identity(nested), main_git)
        self.assertEqual(self.load(nested).project.path, self.load().project.path)

    def test_git_pointers_must_link_back_to_their_work_tree(self):
        # Layouts as Git 2.55 writes them, checked on 2026-12-07: a linked
        # worktree's administrative directory names its .git file in gitdir
        # (relative with worktree.useRelativePaths), and a submodule's Git
        # directory names its work tree in core.worktree.
        main_git = self.work / ".git"
        relative = self.root / "relative"
        relative.mkdir()
        admin = main_git / "worktrees" / "relative"
        admin.mkdir(parents=True)
        (relative / ".git").write_text("gitdir: ../work/.git/worktrees/relative\n", encoding="utf-8")
        (admin / "commondir").write_text("../..\n", encoding="utf-8")
        (admin / "gitdir").write_text("../../../../relative/.git\n", encoding="utf-8")
        self.assertEqual(project_identity(relative), main_git)
        module = main_git / "modules" / "lib"
        module.mkdir(parents=True)
        (module / "config").write_text("[core]\n\tbare = false\n\tworktree = ../../../lib\n"
                                       '[remote "origin"]\n\turl = https://example.invalid/lib\n', encoding="utf-8")
        submodule = self.work / "lib"
        submodule.mkdir()
        (submodule / ".git").write_text("gitdir: ../.git/modules/lib\n", encoding="utf-8")
        self.assertEqual(project_identity(submodule), module)

        other = self.root / "other"
        (other / ".git" / "worktrees" / "real").mkdir(parents=True)
        (other / ".git" / "worktrees" / "real" / "commondir").write_text("../..\n", encoding="utf-8")
        (other / ".git" / "worktrees" / "real" / "gitdir").write_text(f"{self.root / 'real' / '.git'}\n", encoding="utf-8")
        fake = self.root / "download" / "fake-admin"
        fake.mkdir(parents=True)
        (fake / "commondir").write_text(f"{other / '.git'}\n", encoding="utf-8")
        (fake / "gitdir").write_text("../.git\n", encoding="utf-8")
        spoofed = self.root / "download"
        for target, reason in (
            (self.root / "missing", "missing Git directory"),
            (other / ".git", "does not link back"),  # A hand-made pointer to another repository.
            (other / ".git" / "worktrees" / "real", "does not link back"),  # Another worktree's directory.
            (fake, "does not link back"),  # A self-consistent directory outside the common directory.
            (module, "does not link back"),  # Another work tree's submodule directory.
        ):
            with self.subTest(target=target.name):
                (spoofed / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
                with self.assertRaisesRegex(RuleError, f"{re.escape(str(spoofed / '.git'))}.*{reason}"):
                    project_identity(spoofed)
        (spoofed / ".git").unlink()
        (spoofed / ".git").mkdir()
        (spoofed / ".git" / "commondir").write_text(f"{other / '.git'}\n", encoding="utf-8")
        with self.assertRaisesRegex(RuleError, "commondir"):
            project_identity(spoofed)

    def test_undecodable_git_pointers_are_reported_as_rule_errors(self):
        # The CLI reports rule errors at startup; any other exception is a traceback.
        (self.work / ".git").write_bytes(b"gitdir: \xff\n")
        with self.assertRaisesRegex(RuleError, "Invalid Git directory pointer"):
            project_identity(self.work)
        admin = self.root / "admin"
        admin.mkdir()
        (admin / "commondir").write_bytes(b"\xff\n")
        (self.work / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        with self.assertRaisesRegex(RuleError, "Invalid common Git directory pointer"):
            project_identity(self.work)

    def test_caps_and_malformed_files(self):
        items = tuple(Item.parse(instruction(f"r{i}", "a" * 1000)) for i in range(10))
        check_caps(items)
        with self.assertRaisesRegex(RuleError, "10,001/10,000"):
            check_caps((*items, Item.parse(instruction("extra", "z"))))
        with self.assertRaisesRegex(RuleError, "1,000 characters per instruction"):
            check_caps((Item.parse(instruction("long", "x" * 1001)),))
        files = self.load()
        files.all.write(items[:7])
        files.project.write(items[7:] + (Item.parse(instruction("extra", "z")),))
        with self.assertRaisesRegex(RuleError, "10,001/10,000"):
            self.load()
        files.all.path.write_text('{"items":[{"kind":"instruction"}]}', encoding="utf-8")
        with self.assertRaisesRegex(RuleError, "Cannot load rules from .*rules.json"):
            self.load()

    def test_deny_beats_an_allow(self):
        item = Item.parse(instruction("safe", "") | {
            "kind": "restriction", "rule": {"action": "write_file", "effect": "deny", "resource": "migrations"},
        })
        self.load().all.write((item,))
        policy = self.load().policy(PermissionPolicy(rules=(Rule("write_file", "allow"),)), self.work)
        decision = policy.decide("write_file", read_only=False, resource=self.work / "migrations" / "schema.sql")
        self.assertEqual(decision.effect, "deny")

    def test_resume_keeps_prefix_and_replays_exact_notice_once(self):
        first = Item.parse(instruction("a", "Original"))
        self.load().all.write((first,))
        before = self.load()
        started = {"task": None, "workdir": str(self.work), "system": "stable" + before.prompt(),
                   "rules": before.record()}
        with EventLog(self.root / "logs") as log:
            log.append("session.started", **started)
            self.assertEqual(log.version, 6)
            saved = restore(log.path, started)
            self.assertIsNone(before.change_message(saved.rules))
            before.all.write((Item.parse(instruction("b", "Updated")),))
            after = self.load()
            notice = after.change_message(saved.rules)
            self.assertIn("Updated", notice)
            log.append("rules.changed", rules=after.record(), message=notice)
            saved = restore(log.path, started)
            self.assertEqual(saved.started["system"], started["system"])
            self.assertEqual([message.text for message in saved.pending], [notice])
            self.assertIsNone(after.change_message(saved.rules))

    def test_slash_commands_and_chat_replay(self):
        from types import SimpleNamespace
        from wippen.core.rule_items import SessionRules
        from wippen.repl.rules_commands import connect_rules
        from wippen.tools.builtins import builtin_registry
        from wippen.tools.workspace import Workspace

        commands, notices, errors, messages = [], [], [], []
        state = SessionRules(self.config, self.work, PermissionPolicy())
        connect_rules(SimpleNamespace(add_command=commands.append), state)
        (self.work / "private.txt").write_text("fixture")
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task=None, workdir=str(self.work))
            registry, _ = builtin_registry(Workspace(self.work), log, policy=lambda: state.policy)
            session = SimpleNamespace(log=log, add_message=messages.append, forget_tool_approvals=lambda: None,
                                      tool_names=frozenset(tool.name for tool in registry.definitions),
                                      display=SimpleNamespace(notice=notices.append, error=errors.append))
            command = commands[0].run
            for args in ("add Keep this chat rule", "add all Keep this global rule", "add project Keep this local rule",
                         "ask write_file project", "deny read_file private.txt chat", ""):
                command(session, args)
            self.assertEqual(errors, [])
            self.assertTrue(any("5 rules" in notice for notice in notices))
            self.assertTrue({"all", "project", "chat"} <= {scope for scope, items in state.by_scope() if items})
            self.assertFalse(any(tool.name == "rules" for tool in registry.definitions))
            result = state.policy.decide("read_file", read_only=True, resource=self.work / "private.txt")
            self.assertEqual(result.effect, "deny")
            command(session, f"remove {state.chat[-1].id}")
            self.assertEqual(state.policy.decide("read_file", read_only=True, resource=self.work / "private.txt").effect,
                             "allow")
            command(session, "add " + "x" * 1001)
            self.assertIn("Current size:", errors[-1])
            restored = restore(log.path, {"workdir": str(self.work)})
            self.assertEqual(restored.pending, tuple(messages))
            self.assertEqual(restored.chat_rules, state.chat)

    def test_chat_instruction_survives_three_compactions_and_resume(self):
        from test_compaction import ScriptedSession
        from wippen.core.compaction import compact_context
        from wippen.core.context import CompactedTurn
        from wippen.core.messages import Conversation, UserMessage

        rule = instruction("chat", "Ask before deleting.")
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Initial task.")
            log.append("rules.changed", rules={}, chat_rules=[rule], message=rule["text"])
            previous = Conversation.start(UserMessage("Initial task."))
            session = ScriptedSession()
            for turn in range(1, 4):
                compacted = session.compact()
                result = compact_context(session, previous, log, turn=turn, trigger="user", before=900,
                                         allowed_input=800, allow_tools=True, budget=None, recount=False,
                                         operation=lambda: CompactedTurn(compacted.prepared,
                                                                         Conversation("Handoff", ()), None, 0, "end_turn"))
                self.assertIn("Ask before deleting.", result.conversation.messages[-1].text)
                previous = result.conversation
            restored = restore(log.path, {})
            self.assertEqual(restored.conversation.messages, previous.messages)
            self.assertEqual([item.record for item in restored.chat_rules], [rule])

    def test_adding_for_all_projects_keeps_every_stored_project_within_the_cap(self):
        from types import SimpleNamespace
        from wippen.core.rule_items import SessionRules
        from wippen.repl.rules_commands import connect_rules

        def run(workdir, *arguments):
            commands, errors = [], []
            state = SessionRules(self.config, workdir, PermissionPolicy())
            connect_rules(SimpleNamespace(add_command=commands.append), state)
            with EventLog(self.root / "logs") as log:
                log.append("session.started", task=None, workdir=str(workdir))
                session = SimpleNamespace(log=log, add_message=lambda _: None, forget_tool_approvals=lambda: None,
                                          tool_names=frozenset(),
                                          display=SimpleNamespace(notice=lambda _: None, error=errors.append))
                for args in arguments:
                    commands[0].run(session, args)
            return errors

        other = self.root / "other"
        other.mkdir()
        self.assertEqual(run(self.work, *[f"add project {'p' * 1000}"] * 6), [])
        errors = run(other, *[f"add all {'a' * 1000}"] * 5)
        # Only the fifth global item would push the first project past the cap.
        self.assertEqual(len(errors), 1)
        self.assertIn(str(self.work), errors[0])
        self.assertEqual(len(self.load().items), 10)

    def test_resume_over_the_cap_reports_it_without_leaving_the_repl(self):
        import io
        from dataclasses import replace
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from prompt_toolkit.output.plain_text import PlainTextOutput
        from test_repl import MockAnthropic, settings, sse
        from wippen.core.rule_items import SessionRules
        from wippen.repl.rules_commands import connect_rules
        from wippen.repl.session import Repl

        rules = SessionRules(self.config, self.work, PermissionPolicy())
        mock = MockAnthropic(sse("end_turn", text="Hi."))
        base = settings(mock, self.root)

        def prepare(restored):
            # The CLI applies the current files and the restored conversation items here.
            rules.reload(restored.chat_rules if restored is not None else ())
            return mock.session(), base.registry, base.started

        def repl(keyboard, shown):
            session = Repl(replace(base, prepare_session=prepare, rules=rules), input=keyboard, output=DummyOutput(),
                           display_output=PlainTextOutput(shown))
            connect_rules(session, rules)
            return session

        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            session = repl(keyboard, shown)
            session._open_session()
            try:
                session.run_command("/rules add " + "c" * 1000)
                session.send("Hello.")
                earlier = session.log.session_id
                session.run_command("/new")
                current = session.log.session_id
                # Another session fills the files after that conversation rule was added.
                self.load().all.write(tuple(Item.parse(instruction(f"a{i}", "a" * 950)) for i in range(10)))
                session.run_command(f"/resume {earlier[:8]}")
                self.assertEqual(session.log.session_id, current)
                self.assertIn("10,500/10,000", shown.getvalue())
            finally:
                session._close_session()
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text("/exit\r")
            self.assertEqual(repl(keyboard, shown).run(resume=earlier[:8]), 0)
        self.assertIn("10,500/10,000", shown.getvalue())
        self.assertIn("Starting a new session.", shown.getvalue())

    def test_file_rule_changes_since_start_survive_compactions_and_resume(self):
        from types import SimpleNamespace
        from test_compaction import ScriptedSession
        from wippen.core.compaction import compact_context
        from wippen.core.context import CompactedTurn
        from wippen.core.messages import Conversation, UserMessage
        from wippen.core.rule_items import SessionRules
        from wippen.repl.rules_commands import connect_rules

        self.load().all.write((Item.parse(instruction("old", "Use spaces.")),))
        commands = []
        state = SessionRules(self.config, self.work, PermissionPolicy())
        connect_rules(SimpleNamespace(add_command=commands.append), state)
        with EventLog(self.root / "logs") as log:
            # The system prompt holds the file instructions of the start.
            log.append("session.started", task="Initial task.", system="stable" + state.files.prompt(),
                       rules=state.files.record())
            session = SimpleNamespace(log=log, add_message=lambda _: None, forget_tool_approvals=lambda: None,
                                      tool_names=frozenset(),
                                      display=SimpleNamespace(notice=lambda _: None, error=self.fail))
            commands[0].run(session, "remove old")
            commands[0].run(session, "add project Use tabs.")
            commands[0].run(session, "add Ask before deleting.")
            previous = Conversation.start(UserMessage("Initial task."))
            scripted = ScriptedSession()
            for turn in range(1, 4):
                compacted = scripted.compact()
                result = compact_context(scripted, previous, log, turn=turn, trigger="user", before=900,
                                         allowed_input=800, allow_tools=True, budget=None, recount=False,
                                         operation=lambda: CompactedTurn(compacted.prepared,
                                                                         Conversation("Handoff", ()), None, 0, "end_turn"))
                note = result.conversation.messages[-1].text
                self.assertIn("This project, me only:\n- [", note)
                self.assertIn("] Use tabs.", note)
                self.assertIn("[old]", note.split("removed", 1)[1])
                self.assertIn("Ask before deleting.", note)
                self.assertNotIn("Use spaces.", note)
                previous = result.conversation
            self.assertEqual(restore(log.path, {}).conversation.messages, previous.messages)

    def test_resume_and_child_notices_record_the_file_text_compaction_restates(self):
        import io
        from contextlib import contextmanager
        from dataclasses import replace
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from prompt_toolkit.output.plain_text import PlainTextOutput
        from test_repl import MockAnthropic, settings, sse
        from test_subagents import Session, reply
        from wippen.core.compaction_user_context import recorded_events
        from wippen.core.context import ContextLimits
        from wippen.core.messages import ToolCall
        from wippen.core.rule_items import SessionRules, restated_rules
        from wippen.core.tool_batches import execute_tool_batch
        from wippen.core.tool_registry import ToolRegistry
        from wippen.repl.session import Repl
        from wippen.tools.file_tools import read_file_tool
        from wippen.tools.subagents import SubagentTool

        self.load().all.write((Item.parse(instruction("old", "Use spaces.")),))
        rules = SessionRules(self.config, self.work, PermissionPolicy())
        mock = MockAnthropic(sse("end_turn", text="Hi."))
        base = settings(mock, self.root)

        def prepare(restored):
            rules.reload(restored.chat_rules if restored is not None else ())
            return mock.session(), base.registry, base.started | {"rules": rules.files.record()}

        with create_pipe_input() as keyboard:
            session = Repl(replace(base, prepare_session=prepare, rules=rules), input=keyboard, output=DummyOutput(),
                           display_output=PlainTextOutput(io.StringIO()))
            session._open_session()
            try:
                session.send("Hello.")
                earlier = session.log
                session.run_command("/new")
                self.load().all.write((Item.parse(instruction("new", "Use tabs.")),))
                session.run_command(f"/resume {earlier.session_id[:8]}")
                self.assertEqual(session.log.session_id, earlier.session_id)
                note = restated_rules(recorded_events(session.log.path))
            finally:
                session._close_session()
        self.assertIn("All projects:\n- [new] Use tabs.", note)
        self.assertIn("[old]", note)

        # A resumed child records the current files beside its notice in the same way.
        sessions = iter((Session(reply("First.")), Session(reply("Second."))))

        def snapshot():
            files = self.load()
            return {"rules": files.record(), "system": "Fixture" + files.prompt(), "chat_rules": []}, files

        @contextmanager
        def factory(definitions, prompt=None):
            yield next(sessions)

        tool = SubagentTool(factory, lambda: ToolRegistry((read_file_tool(self.work),)), workdir=self.work, log_dir=self.root / "children",
                            model="fixture", provider="fixture", system="Fixture", context_limits=ContextLimits(1_000),
                            rule_snapshot=snapshot, select_access=True)
        with EventLog(self.root / "children") as parent:
            parent.append("session.started", task="Delegate.")
            first, = execute_tool_batch((ToolCall("first", tool.definition.name, {"task": "First task.", "access": "read"}),),
                                        ToolRegistry((tool,)), parent, 1).results
            child = first.text.rsplit("Child session ID: ", 1)[1]
            self.load().all.write((Item.parse(instruction("newer", "Use four spaces.")),))
            follow, = execute_tool_batch((ToolCall("follow", tool.definition.name, {"task": "Follow up.", "access": "read", "session_id": child}),),
                                         ToolRegistry((tool,)), parent, 2).results
            self.assertFalse(follow.is_error, follow.text)
        note = restated_rules(recorded_events(self.root / "children" / f"{child}.jsonl"))
        self.assertIn("All projects:\n- [newer] Use four spaces.", note)
        self.assertIn("[new]", note)

    def test_restrictions_must_name_a_known_action(self):
        import io
        from dataclasses import replace
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from prompt_toolkit.output.plain_text import PlainTextOutput
        from test_repl import MockAnthropic, settings
        from wippen.core.rule_items import SessionRules
        from wippen.repl.rules_commands import connect_rules
        from wippen.repl.session import Repl

        rules = SessionRules(self.config, self.work, PermissionPolicy())
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            session = Repl(replace(settings(MockAnthropic(), self.root), rules=rules), input=keyboard,
                           output=DummyOutput(), display_output=PlainTextOutput(shown))
            connect_rules(session, rules)
            session._open_session()
            try:
                # A typo would otherwise be stored as a restriction that never matches.
                session.run_command("/rules deny reed_file all")
                self.assertIn("No tool is named reed_file. Use one of:", shown.getvalue())
                self.assertIn("read_file", shown.getvalue().rsplit("Use one of:", 1)[1])
                self.assertEqual(rules.files.items, ())
                # A known permission action without a loaded tool is still valid.
                session.run_command("/rules ask run_command chat")
                # MCP tools differ by project and connect later, so their names only warn.
                session.run_command("/rules deny mcp__tracker__delete_issue project")
            finally:
                session._close_session()
        self.assertEqual([item.record["rule"]["action"] for item in rules.chat], ["run_command"])
        self.assertEqual([item.record["rule"]["action"] for item in self.load().project.items],
                         ["mcp__tracker__delete_issue"])
        self.assertIn("No loaded tool is named mcp__tracker__delete_issue", shown.getvalue())
