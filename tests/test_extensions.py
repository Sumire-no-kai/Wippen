import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from catalog_fixture import cli_main
from wippen import cli
from wippen.config import ConfigError, load_config
from wippen.tools.extensions import CommandCatalog, ExtensionError, SkillCatalog
from wippen.core.loop import RunResult
from wippen.core.messages import Conversation, ToolCall
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.file_tools import read_file_tool
from wippen.tools.workspace import TEXT_LIMIT


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.user = self.root / "config" / "wippen"
        self.workdir = self.root / "workspace"
        self.project = self.workdir / ".wippen"
        self.user.mkdir(parents=True)
        self.project.mkdir(parents=True)
        environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.user.parent)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def write(self, directory, name, text):
        file = directory / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def skill(self, layer, name, description, body):
        return self.write(layer / "skills" / name, "SKILL.md", f"---\nname: {name}\n{description}\n---\n{body}")

    def registry(self, catalog):
        return ToolRegistry(catalog.wrap_tools(read_file_tool(self.workdir)))

    def test_discovery_does_not_send_the_body_and_activation_keeps_schema_stable(self):
        self.skill(self.user, "inspect", "description: User metadata", "User instructions")
        skill = self.skill(self.project, "inspect", "description: |\n  Project metadata\n  second line", "Project body")
        self.write(skill.parent, "references/note.md", "Reference content")
        self.write(self.workdir, "notes.md", "Workspace file")
        registry = self.registry(SkillCatalog(load_config(self.workdir, {}).skill_dirs))
        initial = registry.definitions
        self.assertEqual([item.name for item in initial], ["read_file", "use_skill"])
        self.assertIn("Project metadata\nsecond line", initial[1].description)
        self.assertNotIn("User metadata", initial[1].description)
        self.assertNotIn("Project body", initial[1].description)
        self.assertNotIn("Reference content", initial[1].description)

        reference = ToolCall("ref", "read_file", {"path": "skill:inspect/references/note.md"})
        result = registry.execute(ToolCall("skill", "use_skill", {"name": "inspect"}))
        self.assertFalse(result.is_error)
        self.assertIn("Project body", result.text)
        self.assertEqual(registry.execute(reference).text, "Reference content")
        self.assertEqual(registry.execute(ToolCall("file", "read_file", {"path": "notes.md"})).text, "Workspace file")
        self.assertEqual(initial, registry.definitions)

    def test_skill_instructions_page_by_text_characters_and_cannot_leave_bundle(self):
        skill = self.skill(self.project, "inspect", "description: 快速检查", "界" * TEXT_LIMIT + "tail")
        outside = self.write(self.root, "outside.md", "private")
        (skill.parent / "link.md").symlink_to(outside)
        self.write(skill.parent, ".env", "test-secret")
        registry = self.registry(SkillCatalog(load_config(self.workdir, {}).skill_dirs))
        first = registry.execute(ToolCall("first", "use_skill", {"name": "inspect"}))
        header = skill.read_text(encoding="utf-8").index("界")
        self.assertIn(f"offset={header + TEXT_LIMIT}", first.text)
        second = registry.execute(ToolCall("next", "read_file", {
            "path": "skill:inspect/SKILL.md", "offset": header + TEXT_LIMIT,
        }))
        self.assertEqual(second.text, "tail")
        for name in ("../../../../../outside.md", "link.md", ".env", str(outside)):
            result = registry.execute(ToolCall("bad", "read_file", {"path": f"skill:inspect/{name}"}))
            self.assertTrue(result.is_error, name)
            self.assertNotIn("test-secret", result.text)

    def test_invalid_skill_metadata_does_not_disrupt_valid_neighbors(self):
        self.skill(self.project, "wrong-name", "description: good", "unused").write_text(
            "---\nname: mismatched\ndescription: good\n---\nunused", encoding="utf-8",
        )
        self.skill(self.project, "tagged", "description: !unknown wippen-test", "unused")
        self.skill(self.project, "invalid-date", "description: good\nmetadata: 2026-99-99", "unused")
        self.skill(self.project, "oversized", "description: " + "x" * TEXT_LIMIT, "unused")
        self.skill(self.project, "usable", "description: good", "loaded")
        catalog = SkillCatalog(load_config(self.workdir, {}).skill_dirs)
        self.assertEqual(len(catalog.diagnostics), 4)
        registry = self.registry(catalog)
        self.assertEqual(registry.definitions[1].parameters["properties"]["name"]["enum"], ["usable"])

    def test_discovery_does_not_follow_a_skill_link_into_an_environment_directory(self):
        skills = self.project / "skills"
        page = self.write(
            skills / ".env.local" / "inspect", "SKILL.md",
            "---\nname: inspect\ndescription: private fixture metadata\n---\nPrivate fixture body.",
        )
        (skills / "inspect").symlink_to(page.parent, target_is_directory=True)
        catalog = SkillCatalog(load_config(self.workdir, {}).skill_dirs)
        registry = self.registry(catalog)
        self.assertEqual([tool.name for tool in registry.definitions], ["read_file"])
        self.assertIn("Environment files are private.", catalog.diagnostics)

    def test_commands_expand_arguments_literally_and_restrict_symlinks(self):
        self.write(self.user / "commands", "check.md", "Read $ARGUMENTS")
        self.write(self.project / "commands", "check.md", "Review $ARGUMENTS\nReport on $ARGUMENTS.")
        outside = self.write(self.root, "outside.md", "private")
        (self.project / "commands" / "external.md").symlink_to(outside)
        commands = CommandCatalog(load_config(self.workdir, {}).command_dirs)
        args = '$(echo never-runs) "space here"\nline two'
        self.assertIn("check", commands.names)
        self.assertEqual(commands.expand(f"/check {args}"), f"Review {args}\nReport on {args}.")
        self.assertEqual(commands.expand("/check"), "Review \nReport on .")
        self.assertIsNone(commands.expand("/unknown report"))
        self.assertIsNone(commands.expand("Mention /check anywhere else"))
        with self.assertRaisesRegex(ExtensionError, "outside its configured directory"):
            commands.expand("/external")

    def test_project_roots_cannot_expand_file_access_and_cli_can_select_other_roots(self):
        outside = self.root / "custom"
        outside.mkdir()
        self.write(self.project, "config.json", json.dumps({"skill_dirs": [str(outside)]}))
        with self.assertRaisesRegex(ConfigError, "Project skill_dirs"):
            load_config(self.workdir, {})
        config = load_config(self.workdir, {"skill_dirs": [str(outside)]})
        self.assertEqual(config.skill_dirs, (outside,))
        (self.project / "commands").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "Project command_dirs"):
            load_config(self.workdir, {"skill_dirs": [str(outside)]})

    def test_cli_sends_and_records_effective_task_and_metadata(self):
        self.skill(self.user, "inspect", "description: Catalog metadata", "Private fixture body")
        self.write(self.project / "commands", "inspect.md", "Inspect @$ARGUMENTS")
        self.write(self.workdir, "notes.md", "Workspace reference")
        expected = 'Inspect @notes.md\n\nReferenced file "notes.md":\nWorkspace reference'
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic"),
            patch.object(cli, "run", return_value=RunResult("ok", "end_turn", 0, Conversation.start(expected), 1)) as run,
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
        ):
            code = cli_main([
                "/inspect notes.md", "--provider", "anthropic", "--workdir", str(self.workdir),
                "--log-dir", str(self.root / "logs"),
            ])
        self.assertEqual(code, 0)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(run.call_args.kwargs["conversation"].task, expected)
        event_log = Path(json.loads(output.getvalue())["event_log"]).read_text()
        start = json.loads(event_log.splitlines()[0])["data"]
        self.assertEqual(start["task"], expected)
        self.assertIn("Catalog metadata", event_log)
        self.assertNotIn("Private fixture body", event_log)

    def test_added_layers_keep_primary_and_cli_precedence(self):
        first = self.root / "first"
        second = self.root / "second"
        self.write(self.user, "config.json", json.dumps({"max_turns": 5, "token_budget": 500}))
        self.write(first / ".wippen", "config.json", json.dumps({
            "max_turns": 4, "token_budget": 400, "skill_dirs": ["special-skills"],
        }))
        self.write(second / ".wippen", "config.json", json.dumps({"max_turns": 3, "token_budget": 300}))
        self.write(self.project, "config.json", json.dumps({"max_turns": 2, "skill_dirs": ["primary-skills"]}))
        config = load_config(self.workdir, {"max_turns": 1}, additional_roots=(first, second))
        self.assertEqual(config.options["max_turns"], 1)
        self.assertEqual(config.options["token_budget"], 300)
        self.assertEqual(config.sources["token_budget"], "project")
        self.assertEqual(config.skill_dirs, (
            first / ".wippen" / "special-skills", second / ".wippen" / "skills", self.project / "primary-skills",
        ))
        config = load_config(self.workdir, {"skill_dirs": ["cli-skills"]}, additional_roots=(first, second))
        self.assertEqual(config.options["max_turns"], 2)
        self.assertEqual(config.skill_dirs, (self.workdir / "cli-skills",))

    def test_extra_projects_cannot_read_other_roots_for_configuration_or_extensions(self):
        extra = self.root / "extra"
        settings = extra / ".wippen"
        settings.mkdir(parents=True)
        settings_file = settings / "config.json"
        primary_config = self.write(self.project, "config.json", "{}")
        settings_file.symlink_to(primary_config)
        with self.assertRaisesRegex(ConfigError, "Project configuration"):
            load_config(self.workdir, {}, additional_roots=(extra,))
        settings_file.unlink()
        local_env = self.write(settings, ".env", "fixture-only")
        settings_file.symlink_to(local_env)
        with self.assertRaisesRegex(ConfigError, "environment file"):
            load_config(self.workdir, {}, additional_roots=(extra,))
        settings_file.unlink()
        (settings / "skills").symlink_to(self.project, target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "Project skill_dirs"):
            load_config(self.workdir, {}, additional_roots=(extra,))
        (settings / "skills").unlink()
        self.write(settings, "config.json", json.dumps({"command_dirs": [".env.local/commands"]}))
        with self.assertRaisesRegex(ConfigError, "environment file"):
            load_config(self.workdir, {}, additional_roots=(extra,))
        self.assertEqual(load_config(self.workdir, {}).skill_dirs[-1], self.project / "skills")

    def test_project_extension_path_preserves_lexical_environment_protection(self):
        actual = self.project / "ordinary"
        actual.mkdir()
        (self.project / ".env.alias").symlink_to(actual, target_is_directory=True)
        self.write(self.project, "config.json", json.dumps({"command_dirs": [".env.alias/commands"]}))
        with self.assertRaisesRegex(ConfigError, "environment file"):
            load_config(self.workdir, {})

    def test_added_content_is_loaded_only_on_startup_opt_in(self):
        extra = self.root / "extra"
        settings = extra / ".wippen"
        self.write(extra, "AGENTS.md", "Extra project instructions")
        self.skill(settings, "extra", "description: Extra skill metadata", "Extension body")
        self.write(settings, "commands/extra.md", "Review $ARGUMENTS")
        self.write(settings, "config.json", json.dumps({"max_turns": 7}))
        arguments = [
            "/extra notes.md", "--provider", "anthropic", "--workdir", str(self.workdir),
            "--add-dir", str(extra), "--log-dir", str(self.root / "logs"),
        ]
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic"),
            patch.object(cli, "run", return_value=RunResult("ok", "end_turn", 0, Conversation.start("task"), 1)) as run,
            redirect_stderr(io.StringIO()),
        ):
            for flags, turns, task in (([], None, "/extra notes.md"), (["--load-dir-config"], 7, "Review notes.md")):
                with self.subTest(flags=flags), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli_main(arguments + flags), 0)
                    self.assertEqual(run.call_args.kwargs["conversation"].task, task)
                    self.assertEqual(run.call_args.kwargs["max_turns"], turns)
                    transcript = Path(json.loads(output.getvalue())["event_log"]).read_text()
                    self.assertEqual("Extra project instructions" in transcript, bool(flags))
                    self.assertEqual("Extra skill metadata" in transcript, bool(flags))
                    self.assertNotIn("Extension body", transcript)

    def test_opt_in_does_not_authorize_the_added_endpoint_or_mcp_server(self):
        extra = self.root / "extra"
        self.write(extra / ".wippen", "config.json", json.dumps({
            "base_url": "https://elsewhere.invalid/private-path",
            "mcp_servers": {"docs": {"transport": "stdio", "command": "fixture-server", "args": ["masked"]}},
        }))
        arguments = [
            "task", "--provider", "anthropic", "--workdir", str(self.workdir), "--add-dir", str(extra),
            "--load-dir-config", "--log-dir", str(self.root / "logs"), "--yes",
        ]
        diagnostic = io.StringIO()
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic") as client,
            patch.object(cli, "run", return_value=RunResult("ok", "end_turn", 0, Conversation.start("task"), 1)),
            redirect_stderr(diagnostic),
        ):
            with self.assertRaises(SystemExit) as rejected:
                cli_main(arguments)
            self.assertEqual(rejected.exception.code, 2)
            client.assert_not_called()
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli_main(arguments + ["--allow-project-base-url"]), 0)
        transcript = Path(json.loads(output.getvalue())["event_log"]).read_text()
        record = json.loads(transcript.splitlines()[0])["data"]["configuration"]
        self.assertEqual(record["endpoint_origin"], "https://elsewhere.invalid")
        self.assertEqual(record["mcp_servers"], [{
            "name": "docs", "source": "project", "transport": "stdio", "eligible": False,
        }])
        config = load_config(self.workdir, {}, additional_roots=(extra,))
        self.assertEqual(tuple(server.name for server in config.allowed_mcp_servers(("docs",))), ("docs",))
        self.assertIn("--allow-project-base-url", diagnostic.getvalue())
        self.assertNotIn("private-path", diagnostic.getvalue() + transcript)
        self.assertNotIn("masked", transcript)
