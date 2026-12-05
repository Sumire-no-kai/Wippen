import json
import os
import unittest
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from wippen.config import ConfigError, load_config
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval
from wippen.safety.policy import PermissionPolicy, Rule
from wippen.tools.builtins import builtin_registry, workspace_read_tools, workspace_registry
from wippen.tools.extensions import SkillCatalog
from wippen.tools.workspace import Workspace, WorkspaceRoot, open_parent


class PermissionTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.work = self.root / "project"
        self.work.mkdir()
        self.context = Workspace(self.work)
        self.log = EventLog(self.root / "logs")
        self.log.__enter__()
        self.addCleanup(self.log.__exit__, None, None, None)

    def registry(self, mode="default", rules=()):
        registry, _ = builtin_registry(self.context, self.log, policy=PermissionPolicy(mode, rules))
        return registry

    def test_priority_is_independent_of_order_and_mandatory_review_rejects_yes(self):
        action = "write_file"
        rules = tuple(Rule(action, effect) for effect in ("allow", "ask", "deny"))
        for order in permutations(rules):
            policy = PermissionPolicy("auto-accept-edits", order)
            self.assertEqual(policy.decide(action, read_only=False, needs_human=True).effect, "deny")
        ask = PermissionPolicy("auto-accept-edits", rules[:2])
        self.assertEqual(ask.decide(action, read_only=False).effect, "ask")
        self.assertEqual(ask.decide(action, read_only=False, needs_human=True).effect, "human")
        call = ToolCall("one", action, {"path": "out", "text": "hello"})
        registry = self.registry("auto-accept-edits")
        for approval in (ToolApproval(True, "--yes"), ToolApproval(True, "user", scope="remembered_session")):
            self.assertTrue(registry.execute(call, needs_human=True, approve=lambda c: approval).is_error)
        self.assertFalse((self.work / "out").exists())
        self.assertFalse(registry.execute(call, needs_human=True, approve=lambda c: ToolApproval(True, "user", scope="once")).is_error)

    def test_plan_and_auto_edits_have_independent_shell_defaults(self):
        call = ToolCall("one", "write_file", {"path": "out", "text": "hello"})
        prompt = Mock(return_value=ToolApproval(True, "--yes"))
        planned = self.registry("plan", (Rule("write_file", "allow"),))
        self.assertTrue(planned.execute(call, approve=prompt).is_error)
        prompt.assert_not_called()
        self.assertFalse(self.registry("auto-accept-edits").execute(call).is_error)
        shell = ToolCall("sh", "run_command", {"command": "echo ready"})
        self.assertTrue(self.registry("auto-accept-edits").execute(shell).is_error)

    def test_read_only_root_wins_over_an_allow_rule_and_an_alias(self):
        reference = self.work / "reference"
        reference.mkdir()
        self.context.add_root(WorkspaceRoot.from_path(reference))
        (self.work / "alias").symlink_to(reference, target_is_directory=True)
        prompt = Mock(return_value=ToolApproval(True, "--yes"))
        registry = self.registry(rules=(Rule("write_file", "allow", self.work),))
        for spelling in ("reference/file", "alias/file"):
            result = registry.execute(ToolCall("r", "write_file", {"path": spelling, "text": "x"}), approve=prompt)
            self.assertRegex(result.text, "read-only|reparse point")
        self.assertFalse((reference / "file").exists())
        prompt.assert_not_called()

    def test_a_read_only_parent_root_leaves_the_primary_root_writable(self):
        reference = self.work / "reference"
        reference.mkdir()
        self.context = Workspace(self.work, (self.root, reference))
        registry = self.registry("auto-accept-edits")
        self.assertFalse(registry.execute(ToolCall("in", "write_file", {"path": "inside", "text": "fixture"})).is_error)
        for path in (self.root / "outside", reference / "file"):
            result = registry.execute(ToolCall("out", "write_file", {"path": str(path), "text": "fixture"}))
            self.assertIn("read-only", result.text)
        if os.name == "nt":
            return
        shell = registry.execute(ToolCall("sh", "run_command", {"command": "true"}),
                                 approve=lambda _: ToolApproval(True, "--yes"))
        self.assertFalse(shell.is_error)

    @unittest.skipIf(os.name == "nt", "Windows refuses reparse paths before approval")
    def test_changing_an_alias_or_scope_during_approval_denies_the_original_call(self):
        first = self.work / "first"
        second = self.work / "second"
        for path in (first, second):
            path.write_text("before")
        alias = self.work / "alias"
        alias.symlink_to(first)

        def retarget(proposal):
            self.assertEqual(proposal.arguments["path"], str(first))
            alias.unlink()
            alias.symlink_to(second)
            return ToolApproval(True, "user", scope="once")

        def narrow(proposal):
            self.context.add_root(WorkspaceRoot.from_path(self.root))
            return ToolApproval(True, "user", scope="once")

        call = ToolCall("original", "write_file", {"path": "alias", "text": "after"})
        for approver in (retarget, narrow):
            result = self.registry().execute(call, approve=approver)
            self.assertEqual(result.call_id, call.id)
            self.assertTrue(result.is_error)
        self.assertEqual([path.read_text() for path in (first, second)], ["before", "before"])

    @unittest.skipIf(os.name == "nt", "Windows holds the directory without delete sharing")
    def test_rename_during_write_keeps_new_contents_and_cleanup_inside_checked_directory(self):
        parent = self.work / "parent"
        parent.mkdir()
        saved = self.work / "old-parent"
        other = self.root / "other"
        other.mkdir()

        def rename(_):
            parent.rename(saved)
            parent.symlink_to(other, target_is_directory=True)

        with patch("wippen.tools.file_tools.os.fsync", side_effect=rename):
            result = self.registry("auto-accept-edits").execute(
                ToolCall("one", "write_file", {"path": "parent/new", "text": "payload"}))
        self.assertTrue(result.is_error)
        self.assertEqual(list(saved.iterdir()), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_unattended_restricted_reads_keep_both_ids_and_do_not_prompt_workers(self):
        file = self.work / "fixture"
        file.write_text("private fixture content")
        registry = self.registry(rules=(Rule("read_file", "ask", self.work),))
        self.assertFalse(registry.can_run_concurrently("read_file"))
        calls = [ToolCall(key, "read_file", {"path": file.name}) for key in ("a", "b")]
        batch = execute_tool_batch(calls, registry, self.log, 1)
        self.assertEqual([(r.call_id, r.is_error) for r in batch.results], [("a", True), ("b", True)])
        events = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        for name in ("tool.approval", "tool.finished"):
            self.assertEqual([r["data"]["call_id"] for r in events if r["event"] == name], ["a", "b"])

    def test_a_restricted_child_registry_keeps_its_parent_read_rule(self):
        data = self.work / "sample"
        data.write_text("kept out")
        child = self.context.snapshot()
        policy = PermissionPolicy(rules=(Rule("read_file", "deny", data),))
        registry = workspace_registry(child, workspace_read_tools(child, bound_paths=True), policy)
        result = registry.restrict({"read_file"}).execute(ToolCall("one", "read_file", {"path": data.name}))
        self.assertTrue(result.is_error)
        self.assertNotIn("kept out", result.text)

    def test_config_only_accepts_narrowing_project_rules(self):
        xdg = self.root / "settings"
        user = xdg / "wippen"
        user.mkdir(parents=True)
        project = self.work / ".wippen"
        project.mkdir()
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            (user / "config.json").write_text(json.dumps({"permission_mode": "auto-accept-edits",
                "permission_rules": [{"action": "write_file", "effect": "allow"}]}))
            (project / "config.json").write_text(json.dumps({"private_paths": ["../private"],
                "permission_rules": [{"action": "write_file", "resource": "../fixtures", "effect": "deny"}]}))
            settings = load_config(self.work, {})
            self.assertEqual(settings.private_paths, (self.work / "private",))
            self.assertEqual(settings.policy.decide("write_file", read_only=False, resource=self.work / "fixtures" / "a").effect, "deny")
            self.assertEqual(settings.policy.decide("write_file", read_only=False, resource=self.work / "other").effect, "allow")
            for invalid in ({"permission_mode": "default"}, {"permission_rules": [{"action": "write_file", "effect": "allow"}]},
                            {"permission_rules": [{"action": "search_files", "effect": "deny", "resource": "../file"}]}):
                (project / "config.json").write_text(json.dumps(invalid))
                with self.assertRaises(ConfigError):
                    load_config(self.work, {})

    def test_skill_resource_obeys_the_same_file_rule_as_its_physical_path(self):
        bundle = self.work / ".wippen" / "skills" / "demo"
        bundle.mkdir(parents=True)
        (bundle / "SKILL.md").write_text("---\nname: demo\ndescription: A demo\n---\nbody")
        secret = bundle / "data"
        secret.write_text("private fixture content")
        (bundle / "alias").symlink_to(secret)
        skills = SkillCatalog([bundle.parent])
        registry, _ = builtin_registry(self.context, self.log, wrap_read_tool=skills.wrap_tools,
                                       resolve_skill=skills.bind_resource,
                                       policy=PermissionPolicy(rules=(Rule("read_file", "deny", secret),)))
        for path in ("skill:demo/alias", str(secret)):
            result = registry.execute(ToolCall("id", "read_file", {"path": path}))
            self.assertTrue(result.is_error)
            self.assertNotIn("private fixture content", result.text)

    def test_git_metadata_and_harness_state_have_specific_boundaries(self):
        # A nonstandard administrative directory also models a linked worktree's common directory.
        admin = self.work / "admin"
        (admin / "objects").mkdir(parents=True)
        (admin / "hooks").mkdir()
        (admin / "HEAD").write_text("ref: refs/heads/main")
        (self.work / ".wippen").mkdir()
        policy_file = self.work / "settings"
        policy_file.write_text("{}")
        (self.work / ".wippen" / "config.json").symlink_to(policy_file)
        registry = self.registry("auto-accept-edits")
        for name in ("admin/config", "admin/config.worktree", "admin/hooks/check", ".wippen/session", "settings"):
            self.assertTrue(registry.execute(ToolCall("id", "write_file", {"path": name, "text": "x"})).is_error)
        self.assertFalse(registry.execute(ToolCall("id", "write_file", {"path": "admin/index", "text": "fixture"})).is_error)

    def test_file_tools_leave_git_metadata_to_approved_commands(self):
        heads = self.work / ".git" / "refs" / "heads"
        heads.mkdir(parents=True)
        head = self.work / ".git" / "HEAD"
        head.write_text("ref: refs/heads/main\n")
        prompt = Mock(return_value=ToolApproval(True, "--yes"))
        for mode in ("default", "auto-accept-edits"):
            registry = self.registry(mode)
            for name in (".git/HEAD", ".git/refs/heads/main", ".git/index"):
                result = registry.execute(ToolCall("id", "write_file", {"path": name, "text": "x"}), approve=prompt)
                self.assertTrue(result.is_error)
        prompt.assert_not_called()
        self.assertEqual(head.read_text(), "ref: refs/heads/main\n")
        self.assertEqual(list(heads.iterdir()), [])

    def test_credentials_behind_a_symlinked_parent_stay_private(self):
        home = self.root / "home"
        home.mkdir()
        dotfiles = self.work / "dotfiles"
        (dotfiles / "gh").mkdir(parents=True)
        (dotfiles / "gh" / "hosts.yml").write_text("fixture token")
        (home / ".config").symlink_to(dotfiles, target_is_directory=True)
        with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            self.context = Workspace(self.work)
        registry = self.registry()
        result = registry.execute(ToolCall("id", "read_file", {"path": "dotfiles/gh/hosts.yml"}))
        self.assertTrue(result.is_error)
        self.assertNotIn("fixture token", result.text)
        search = registry.execute(ToolCall("s", "search_files", {"mode": "regex", "pattern": "fixture token"}))
        self.assertEqual(search.text, "No matches.")

    def test_linked_worktree_protects_the_physical_target_of_its_common_config(self):
        admin = self.root / "admin"
        common = self.root / "common"
        admin.mkdir()
        common.mkdir()
        (self.work / ".git").write_text("gitdir: ../admin\n")
        (admin / "commondir").write_text("../common\n")
        actual = self.work / "linked-settings"
        actual.write_text("original")
        (common / "config").symlink_to(actual)
        result = self.registry("auto-accept-edits").execute(
            ToolCall("git", "write_file", {"path": actual.name, "text": "changed"}))
        self.assertTrue(result.is_error)
        self.assertEqual(actual.read_text(), "original")

    def test_file_replaced_at_the_same_name_during_approval_needs_a_new_decision(self):
        path = self.work / "notes"
        path.write_text("old")

        def replace_file(_):
            other = self.work / "other"
            other.write_text("new version")
            other.replace(path)
            return ToolApproval(True, "user", scope="once")

        result = self.registry().execute(ToolCall("a", "write_file", {"path": "notes", "text": "proposal"}), approve=replace_file)
        self.assertTrue(result.is_error)
        self.assertEqual(path.read_text(), "new version")

    def test_private_files_are_omitted_from_search_and_parallel_denials_are_logged(self):
        secret = self.work / "private"
        secret.write_text("private marker")
        alias = self.work / "alias"
        alias.symlink_to(secret)
        self.context.private_paths += (secret,)
        registry = self.registry()
        calls = (ToolCall("a", "read_file", {"path": alias.name}),
                 ToolCall("b", "search_files", {"mode": "regex", "pattern": "private marker"}))
        result = execute_tool_batch(calls, registry, self.log, 1)
        self.assertTrue(result.results[0].is_error)
        self.assertEqual(result.results[1].text, "No matches.")
        events = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        decisions = [e["data"] for e in events if e["event"] == "tool.approval"]
        self.assertEqual([(d["call_id"], d["by"], d["approved"]) for d in decisions], [("a", "policy", False)])

    def test_case_alias_inherits_read_only_on_a_case_insensitive_volume(self):
        reference = self.work / "Reference"
        reference.mkdir()
        alias = self.work / "REFERENCE"
        self.context.add_root(WorkspaceRoot.from_path(reference))
        if not alias.exists():
            # Positive control on case-sensitive volumes: a distinct ordinary directory stays writable.
            alias.mkdir()
        result = self.registry("auto-accept-edits").execute(ToolCall("id", "write_file", {"path": "REFERENCE/out", "text": "fixture"}))
        self.assertEqual(result.is_error, reference.samefile(alias))


    def test_resuming_older_roots_preserves_a_current_nested_read_only_ceiling(self):
        reference = self.work / "reference"
        reference.mkdir()
        self.context = Workspace(self.work, (reference,))
        # This historical recording predates the additional read-only grant.
        self.context.reset_additional_roots(())
        result = self.registry("auto-accept-edits").execute(
            ToolCall("resume", "write_file", {"path": "reference/file", "text": "changed"}))
        self.assertTrue(result.is_error)
        self.assertIn("read-only", result.text)

    @unittest.skipIf(os.name == "nt", "requires POSIX execute-only directory modes")
    def test_file_tools_need_only_search_permission_on_ancestors(self):
        gate = self.root / "gate"
        inner = gate / "inner"
        inner.mkdir(parents=True)
        (inner / "notes").write_text("fixture content")
        gate.chmod(0o111)
        self.addCleanup(gate.chmod, 0o755)
        self.context = Workspace(inner)
        registry = self.registry("auto-accept-edits")
        read = registry.execute(ToolCall("r", "read_file", {"path": "notes"}))
        self.assertFalse(read.is_error, read.text)
        self.assertIn("fixture content", read.text)
        self.assertFalse(registry.execute(ToolCall("w", "write_file", {"path": "new", "text": "written"})).is_error)
        self.assertEqual((inner / "new").read_text(), "written")

    @unittest.skipIf(os.name == "nt", "tests POSIX open_parent; Windows has a junction fixture")
    def test_directory_handles_refuse_a_symlinked_component(self):
        real = self.work / "real"
        real.mkdir()
        (self.work / "link").symlink_to(real, target_is_directory=True)
        with self.assertRaises(OSError), open_parent(self.work / "link" / "file"):
            pass

    def test_a_missing_path_is_a_tool_error_without_an_approval_record(self):
        prompt = Mock(return_value=ToolApproval(True, "--yes"))
        calls = [
            ToolCall("r", "read_file", {"path": "missing"}),
            ToolCall("e", "edit_file", {"path": "missing", "old_text": "a", "new_text": "b"}),
            ToolCall("w", "write_file", {"path": "absent/new", "text": "x"}),
            ToolCall("c", "run_command", {"command": "true", "cwd": "absent"}),
        ]
        batch = execute_tool_batch(calls, self.registry(), self.log, 1, approve=prompt)
        self.assertEqual([(r.call_id, r.is_error) for r in batch.results], [(c.id, True) for c in calls])
        prompt.assert_not_called()
        events = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        self.assertEqual([e for e in events if e["event"] == "tool.approval"], [])
