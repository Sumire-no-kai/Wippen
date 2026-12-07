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
