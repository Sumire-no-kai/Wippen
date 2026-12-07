"""Exercise personal rule stores and their replay boundary without a provider."""

import json
import os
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
        self.assertEqual(project_identity(nested), main_git)
        self.assertEqual(self.load(nested).project.path, self.load().project.path)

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
