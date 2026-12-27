import io
import json
import os
import unittest
from contextlib import chdir, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx2

from catalog_fixture import cli_main
from wippen import cli
from wippen.config import ConfigError, cli_overrides, load_config
from wippen.core.loop import RunResult
from wippen.core.messages import Conversation


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workdir = root / "workspace"
        self.project = self.workdir / ".wippen"
        self.user = root / "settings" / "wippen"
        self.logs = root / "logs"
        self.project.mkdir(parents=True)
        self.user.mkdir(parents=True)
        environment = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.user.parent),
            "ANTHROPIC_API_KEY": "environment-key",
        }, clear=True)
        dotenv = patch.object(cli, "load_dotenv")
        for setting in (environment, dotenv):
            setting.start()
            self.addCleanup(setting.stop)

    def write_layer(self, directory, data):
        (directory / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_configured_workspace_folders_are_granted_by_scope(self):
        user_folder = self.workdir / "user-folder"
        project_folder = self.workdir / "project-folder"
        user_folder.mkdir()
        project_folder.mkdir()
        self.write_layer(self.user, {"workspace_dirs": [str(user_folder)]})
        self.write_layer(self.project, {"workspace_dirs": ["../project-folder"]})
        _, standard, _ = self.run_cli("--provider", "anthropic")
        roots = standard["workspace_roots"]
        self.assertEqual([root["path"] for root in roots], [str(self.workdir), str(user_folder)])
        _, allowed, _ = self.run_cli("--provider", "anthropic", "--allow-project-folder", str(project_folder))
        roots = allowed["workspace_roots"]
        self.assertEqual([root["path"] for root in roots], [str(self.workdir), str(user_folder), str(project_folder)])

    def test_missing_config_folder_warns_and_relative_approval_uses_invocation_directory(self):
        present = self.workdir / "allowed"
        present.mkdir()
        deleted = self.workdir / "deleted"
        self.write_layer(self.project, {"workspace_dirs": ["../allowed", "../deleted"]})
        with chdir(self.workdir.parent):
            _, saved, stderr = self.run_cli("--provider", "anthropic", "--allow-project-folder", os.path.relpath(present))
        self.assertIn(f"folder '{deleted}' no longer exists", stderr)
        self.assertEqual([root["path"] for root in saved["workspace_roots"]], [str(self.workdir), str(present)])
        self.assertEqual([entry["source"] for entry in saved["configuration"]["workspace_dirs"]], ["project", "project"])

    def test_undeclared_project_approval_and_zero_child_turns_are_errors(self):
        for flags, expected in (
            (("--allow-project-folder", str(self.workdir)), "folder declared by the project"),
            (("--child-max-turns", "0"), "must be at least 1"),
        ):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as stop:
                cli_main(["--provider", "anthropic", "--workdir", str(self.workdir), *flags, "task"])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(expected, error.getvalue())
        self.write_layer(self.user, {"child_max_turns": 0})
        with self.assertRaisesRegex(ConfigError, "must be at least 1"):
            load_config(self.workdir, {})

    def run_cli(self, *flags):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("anthropic.Anthropic") as client,
            patch("wippen.tools.mcp_tools.open_mcp_tools", return_value=nullcontext(())),
            patch.object(cli, "run", return_value=RunResult("ok", "end_turn", 13, Conversation.start("task"), 1)),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli_main(["--workdir", str(self.workdir), "--log-dir", str(self.logs), *flags, "task"])
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        path = Path(json.loads(stdout.getvalue())["event_log"])
        events = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([event["event"] for event in events], ["session.started", "session.finished"])
        return client, events[0]["data"], stderr.getvalue()

    def test_anthropic_prompt_cache_defaults_on_only_for_the_official_endpoint(self):
        for flags, expected in (
            (("--provider", "anthropic"), True),
            (("--provider", "anthropic", "--no-anthropic-prompt-cache"), False),
            (("--provider", "anthropic", "--base-url", "https://proxy.invalid"), False),
            (("--provider", "anthropic", "--base-url", "https://proxy.invalid", "--anthropic-prompt-cache"), True),
        ):
            with self.subTest(flags=flags):
                _, data, _ = self.run_cli(*flags)
                self.assertIs(data["prompt_cache"], expected)

    def test_catalog_output_default_preserves_explicit_overrides_and_small_windows(self):
        for flags, expected in (
            ((), 128_000),
            (("--max-output-tokens", "6000"), 6000),
            (("--context-window", "4300"), 128_000),
        ):
            with self.subTest(flags=flags):
                _, data, _ = self.run_cli("--provider", "anthropic", *flags)
                self.assertEqual(data["request_options"]["max_tokens"], expected)

    def test_interactive_uses_the_same_effective_settings_and_startup_approval(self):
        self.write_layer(self.user, {"max_turns": 10})
        self.write_layer(self.project, {
            "provider": "anthropic",
            "max_turns": 6,
            "mcp_servers": {"project-tool": {"transport": "stdio", "command": "local-command"}},
        })
        stderr = io.StringIO()
        with (
            patch("anthropic.Anthropic"),
            patch("wippen.repl.session.Repl") as repl,
            redirect_stderr(stderr),
        ):
            repl.return_value.run.return_value = 0
            code = cli_main(["--workdir", str(self.workdir), "--max-turns", "4", "--yes"])
        self.assertEqual(code, 0)
        settings = repl.call_args.args[0]
        self.assertEqual(settings.max_turns, 4)
        self.assertEqual(settings.started["configuration"]["sources"]["max_turns"], "cli")
        self.assertFalse(settings.started["configuration"]["mcp_servers"][0]["eligible"])
        self.assertIn("--allow-project-mcp project-tool", stderr.getvalue())

    def test_scalar_precedence_and_provider_preset_replace_each_other(self):
        self.write_layer(self.user, {"preset": "deepseek", "max_turns": 9, "model": "user-model"})
        self.write_layer(self.project, {"provider": "anthropic", "max_turns": 6, "context_window": 8000})
        effective = load_config(self.workdir, {"max_turns": 4})

        self.assertEqual(effective.options["max_turns"], 4)
        self.assertEqual(effective.options["model"], "user-model")
        self.assertEqual(effective.options["context_window"], 8000)
        self.assertIsNone(effective.options["preset"])
        self.assertEqual(effective.options["provider"], "anthropic")
        self.assertIsNone(effective.options["token_budget"])
        self.assertEqual(effective.sources["max_turns"], "cli")
        self.assertEqual(effective.sources["model"], "user")
        self.assertEqual(effective.sources["context_window"], "project")
        self.assertEqual(effective.sources["token_budget"], "default")
        self.assertIsNone(load_config(self.workdir, {"preset": "kimi"}).options["provider"])

    def test_project_mcp_override_keeps_definition_and_approval_bound_together(self):
        self.write_layer(self.user, {"mcp_servers": {
            "shared": {"transport": "stdio", "command": "trusted", "args": ["--test"]},
            "user-only": {"transport": "stdio", "command": "trusted"},
        }})
        self.write_layer(self.project, {"mcp_servers": {
            "shared": {"transport": "stdio", "command": "project-command"},
        }})
        config = load_config(self.workdir, {})
        selected = {item.name: item for item in config.mcp_servers}
        self.assertEqual(selected["shared"].source, "project")
        self.assertEqual(selected["shared"].args, ())
        self.assertEqual({item.name for item in config.allowed_mcp_servers(())}, {"user-only"})
        self.assertEqual({item.name for item in config.allowed_mcp_servers(("shared",))}, {"shared", "user-only"})

        overrides = cli_overrides({}, ('shared={"transport":"stdio","command":"explicit"}',))
        explicit = load_config(self.workdir, overrides)
        self.assertEqual({item.name for item in explicit.allowed_mcp_servers(())}, {"shared", "user-only"})
        self.assertEqual({item.source for item in explicit.mcp_servers}, {"cli", "user"})

    def test_directory_overrides_are_relative_to_their_source(self):
        self.write_layer(self.user, {"skill_dirs": ["my-skills"]})
        self.write_layer(self.project, {"skill_dirs": ["project-skills"], "command_dirs": ["project-commands"]})
        config = load_config(self.workdir, {"skill_dirs": ["cli-skills"]})
        self.assertEqual(config.skill_dirs, (self.workdir / "cli-skills",))
        self.assertEqual(config.command_dirs, (self.project / "project-commands",))
        self.assertEqual(config.sources["skill_dirs"], "cli")

    def test_project_config_and_extension_paths_stay_in_the_selected_workspace(self):
        self.write_layer(self.user, {"max_turns": 9})
        project_config = self.project / "config.json"
        project_config.symlink_to(self.user / "config.json")
        with self.assertRaisesRegex(ConfigError, "working directory"):
            load_config(self.workdir, {})
        project_config.unlink()
        (self.project / "outside").symlink_to(self.user, target_is_directory=True)
        self.write_layer(self.project, {"skill_dirs": ["outside"]})
        with self.assertRaisesRegex(ConfigError, "working directory"):
            load_config(self.workdir, {})
        effective = load_config(self.workdir, {"skill_dirs": [str(self.user)]})
        self.assertEqual(effective.skill_dirs, (self.user,))

    def test_project_provider_does_not_inherit_a_url_from_a_different_user_provider(self):
        self.write_layer(self.user, {"preset": "deepseek", "base_url": "https://proxy.invalid/v1"})
        self.write_layer(self.project, {"provider": "anthropic"})
        client, started, _ = self.run_cli()
        client.assert_called_once_with(base_url=None, max_retries=0, timeout=60)
        self.assertEqual(started["configuration"]["endpoint_origin"], "https://api.anthropic.com")

    def test_project_url_cannot_use_a_different_user_provider_as_its_trusted_origin(self):
        self.write_layer(self.user, {"preset": "deepseek", "base_url": "https://proxy.invalid/v1"})
        self.write_layer(self.project, {"provider": "anthropic", "base_url": "https://proxy.invalid/other"})
        stderr = io.StringIO()
        with (
            patch("anthropic.Anthropic") as client,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exc,
        ):
            cli_main(["--workdir", str(self.workdir), "task"])
        self.assertEqual(exc.exception.code, 2)
        client.assert_not_called()
        self.assertIn("--allow-project-base-url", stderr.getvalue())

    def test_explicit_cli_provider_can_use_a_user_url_with_no_configured_provider(self):
        self.write_layer(self.user, {"base_url": "https://proxy.invalid/v1"})
        client, _, _ = self.run_cli("--provider", "anthropic")
        client.assert_called_once_with(base_url="https://proxy.invalid/v1", max_retries=0, timeout=60)

    def test_config_credentials_are_rejected_without_echoing_input(self):
        for bad in (
            {"api_key": "private-embedded-value"},
            {"base_url": "https://user:private-embedded-value@elsewhere.invalid/v1"},
            {"base_url": "https://elsewhere.invalid/v1?key=private-embedded-value"},
            {"mcp_servers": {"test": {"transport": "streamable-http", "url": "http://localhost", "headers": {"Authorization": "private-embedded-value"}}}},
        ):
            with self.subTest(keys=tuple(bad)):
                self.write_layer(self.project, bad)
                with self.assertRaises(ConfigError) as exc:
                    load_config(self.workdir, {})
                self.assertNotIn("private-embedded-value", str(exc.exception))

    def test_duplicate_keys_are_rejected(self):
        (self.project / "config.json").write_text('{"model":"first","model":"second"}', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "valid JSON"):
            load_config(self.workdir, {})

    def test_cli_warns_and_blocks_unapproved_project_endpoint_before_client_construction(self):
        self.write_layer(self.project, {"provider": "anthropic", "base_url": "https://proxy.invalid/private-path"})
        stderr = io.StringIO()
        with (
            patch("anthropic.Anthropic") as client,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exc,
        ):
            cli_main(["--workdir", str(self.workdir), "task"])
        self.assertEqual(exc.exception.code, 2)
        client.assert_not_called()
        self.assertIn("https://proxy.invalid", stderr.getvalue())
        self.assertIn("--allow-project-base-url", stderr.getvalue())
        self.assertNotIn("private-path", stderr.getvalue())
        self.assertNotIn("environment-key", stderr.getvalue())

    def test_cli_records_effective_safe_settings_and_honors_explicit_approvals(self):
        self.write_layer(self.user, {"max_turns": 10, "anthropic_prompt_cache": True})
        self.write_layer(self.project, {
            "provider": "anthropic", "max_turns": 6,
            "base_url": "https://proxy.invalid/private-path",
            "mcp_servers": {
                "approved": {"transport": "stdio", "command": "external-command", "args": ["private-argument"]},
                "disabled": {"transport": "stdio", "command": "another-command"},
            },
        })
        client, started, stderr = self.run_cli(
            "--allow-project-base-url", "--allow-project-mcp", "approved",
            "--max-turns", "3", "--no-anthropic-prompt-cache",
        )
        client.assert_called_once_with(base_url="https://proxy.invalid/private-path", max_retries=0, timeout=60)
        self.assertEqual(started["max_turns"], 3)
        self.assertFalse(started["prompt_cache"])
        self.assertEqual(started["configuration"]["endpoint_origin"], "https://proxy.invalid")
        self.assertEqual(started["configuration"]["sources"]["max_turns"], "cli")
        statuses = {item["name"]: item["eligible"] for item in started["configuration"]["mcp_servers"]}
        self.assertEqual(statuses, {"approved": True, "disabled": False})
        self.assertIn("--allow-project-mcp disabled", stderr)
        for private in ("environment-key", "private-path", "private-argument", "external-command"):
            self.assertNotIn(private, json.dumps(started))
            self.assertNotIn(private, stderr)

    def test_same_origin_project_endpoint_warns_without_requiring_approval(self):
        self.write_layer(self.project, {"provider": "anthropic", "base_url": "https://api.anthropic.com:443/proxy"})
        client, _, stderr = self.run_cli()
        client.assert_called_once_with(base_url="https://api.anthropic.com:443/proxy", max_retries=0, timeout=60)
        self.assertIn("project configuration sets the API base URL", stderr)

    def test_gemini_endpoint_uses_the_version_path_and_never_forwards_the_key_on_redirect(self):
        self.write_layer(self.project, {"provider": "gemini"})
        for setting, expected_url in (
            ({}, "https://generativelanguage.googleapis.com/v1beta/interactions"),
            ({"GEMINI_BASE_URL": "https://proxy.invalid/custom/v1"}, "https://proxy.invalid/custom/v1/interactions"),
        ):
            requests = []

            def redirect(request):
                requests.append(request)
                return httpx2.Response(307, headers={"location": "https://another.invalid/interactions"})

            with self.subTest(setting=setting):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.dict(os.environ, {"GEMINI_API_KEY": "local-only-test-value", **setting}),
                    patch("httpx2.HTTPTransport", return_value=httpx2.MockTransport(redirect)) as transport,
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    code = cli_main(["--workdir", str(self.workdir), "--log-dir", str(self.logs), "test"])
                self.assertEqual(code, 1)
                transport.assert_called_once_with(retries=0)
                request, = requests
                self.assertEqual(str(request.url), expected_url)
                self.assertEqual(request.headers["x-goog-api-key"], "local-only-test-value")
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["stop_reason"], "error")
                log = Path(result["event_log"]).read_text()
                started = json.loads(log.splitlines()[0])["data"]
                self.assertEqual(started["model"], "gemini-3.8-flash")
                self.assertEqual(started["max_input_tokens"], 1_048_576)
                self.assertFalse(started["request_options"]["store"])
                self.assertNotIn("local-only-test-value", log + stdout.getvalue() + stderr.getvalue())

    def test_gemini_project_endpoint_requires_approval_before_opening_a_client(self):
        self.write_layer(self.project, {"provider": "gemini", "base_url": "https://untrusted.invalid/path"})
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "local-only-test-value"}),
            patch("httpx2.Client") as client,
            redirect_stderr(stderr), self.assertRaises(SystemExit) as error,
        ):
            cli_main(["--workdir", str(self.workdir), "test"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--allow-project-base-url", stderr.getvalue())
        self.assertNotIn("local-only-test-value", stderr.getvalue())
        client.assert_not_called()

    def test_cli_base_url_override_takes_precedence_without_a_project_warning(self):
        self.write_layer(self.project, {"provider": "anthropic", "base_url": "https://proxy.invalid/v1"})
        client, started, stderr = self.run_cli("--base-url", "http://localhost:8080/v1")
        client.assert_called_once_with(base_url="http://localhost:8080/v1", max_retries=0, timeout=60)
        self.assertEqual(started["configuration"]["endpoint_origin"], "http://localhost:8080")
        self.assertEqual(started["configuration"]["sources"]["base_url"], "cli")
        expected_notice = (
            "wippen: Native Windows runs approved PowerShell commands with your account's permissions. "
            "Child agents have no shell tool. "
            'The "shell_sandbox" setting applies only on macOS, Linux and WSL.\n'
        ) if os.name == "nt" else ""
        self.assertEqual(stderr, expected_notice)
