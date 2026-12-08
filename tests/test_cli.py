import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from catalog_fixture import cli_main
from wippen import cli
from wippen.tools.workspace import TEXT_LIMIT


class CliTests(unittest.TestCase):
    def test_module_entry_point_runs_cli_and_returns_its_exit_status(self):
        command = [sys.executable, "-m", "wippen"]
        run = subprocess.run([*command, "--fake", "hello"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {"answer": cli._fake_adapter.complete("hello")})
        self.assertEqual(run.stderr, "")

        invalid = subprocess.run([*command, "--unknown-option"], capture_output=True, text=True)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("--unknown-option", invalid.stderr)

    def test_fake_mode_returns_one_json_object_and_passes_task_to_adapter(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "load_dotenv"),
            patch.object(cli._fake_adapter, "complete", return_value="离线答复") as complete,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = cli_main(["--fake", "读一下 scores.csv"])

        self.assertEqual(exit_code, 0)
        complete.assert_called_once_with("读一下 scores.csv")
        self.assertEqual(json.loads(stdout.getvalue()), {"answer": "离线答复"})
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertEqual(stderr.getvalue(), "")

    def test_loads_checkout_env_before_adapter_without_overriding_shell(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "wippen").mkdir()
            (root / "pyproject.toml").touch()
            (root / ".env").write_text(
                "WIPPEN_TEST_FROM_FILE=loaded\nWIPPEN_TEST_SHELL=from-file\n",
                encoding="utf-8",
            )

            def answer_from_environment(_task: str) -> str:
                return f"{os.environ['WIPPEN_TEST_FROM_FILE']} {os.environ['WIPPEN_TEST_SHELL']}"

            stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"WIPPEN_TEST_SHELL": "from-shell"}, clear=True),
                patch.object(cli, "__file__", str(root / "wippen" / "cli.py")),
                patch.object(cli._fake_adapter, "complete", side_effect=answer_from_environment),
                redirect_stdout(stdout),
            ):
                self.assertEqual(cli_main(["--fake", "test"]), 0)

        self.assertEqual(json.loads(stdout.getvalue()), {"answer": "loaded from-shell"})

    def test_bare_task_exits_with_diagnostic(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli._fake_adapter, "complete") as complete,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exit_error,
        ):
            cli_main(["Read scores.csv"])

        self.assertEqual(exit_error.exception.code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Use --fake", stderr.getvalue())
        complete.assert_not_called()

    def test_context_flag_validation(self):
        cases = [
            ("anthropic", ["--compact-after-turn", "0"], "must be positive"),
            ("anthropic", ["--compact-at", "0"], "must be positive"),
            ("anthropic", ["--clear-old-at", "0"], "must be positive"),
            ("anthropic", ["--compact-after-turn", "2", "--max-turns", "2"], "subsequent generation"),
            ("openai", ["--clear-old-at", "10"], "require --provider anthropic"),
            ("openai", ["--anthropic-prompt-cache"], "require --provider anthropic"),
        ]
        for provider, flags, message in cases:
            with self.subTest(flags=flags):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    cli_main(["--provider", provider, *flags, "test"])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, stderr.getvalue())

    def test_added_roots_inside_the_state_directory_are_refused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "project").mkdir()
            (root / "state" / "inside").mkdir(parents=True)
            for flag in ("--add-dir", "--add-write-dir"):
                with self.subTest(flag=flag):
                    stderr = io.StringIO()
                    with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                        cli_main(["--provider", "anthropic", "--workdir", str(root / "project"),
                                  "--log-dir", str(root / "state"), flag, str(root / "state" / "inside"), "test"])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn("Invalid --workdir or --add-dir: Wippen configuration and session state are protected.",
                                  stderr.getvalue())
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                cli_main(["--provider", "anthropic", "--workdir", str(root / "state" / "inside"),
                          "--log-dir", str(root / "state"), "test"])
            self.assertEqual(error.exception.code, 2)
            self.assertIn("Invalid --workdir or --add-dir: Wippen configuration and session state are protected.",
                          stderr.getvalue())

    def test_chat_configuration_requires_compatible_settings(self):
        base = ["--model", "example", "--context-window", "16000"]
        cases = (
            (["--preset", "deepseek"], "requires --model"),
            (["--provider", "chat-completions", *base], "Use --base-url"),
        )
        for flags, message in cases:
            with self.subTest(flags=flags):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    cli_main([*flags, "Read scores.csv."])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, stderr.getvalue())

    def test_handoff_providers_accept_compaction_flags(self):
        for flags in (["--provider", "gemini"], ["--preset", "kimi", "--model", "example", "--context-window", "16000"]):
            with self.subTest(flags=flags), patch.object(cli, "load_dotenv"), patch.object(cli, "_run_provider", return_value=0) as run:
                self.assertEqual(cli_main([*flags, "--compact-at", "100", "--compact-after-turn", "2", "test"]), 0)
                self.assertEqual((run.call_args.args[0].compact_at, run.call_args.args[0].compact_after_turn), (100, 2))

    def test_oversized_workspace_instructions_fail_before_provider_requests(self):
        with TemporaryDirectory() as directory:
            Path(directory, "AGENTS.md").write_text("x" * (TEXT_LIMIT + 1))
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch("anthropic.Anthropic") as client,
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as error,
            ):
                cli_main(["--provider", "anthropic", "--workdir", directory, "test"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("AGENTS.md exceeds", stderr.getvalue())
        self.assertNotIn("next_offset", stderr.getvalue())
        client.assert_not_called()

    def test_gemini_requires_its_own_key_and_checks_model_limits_before_connecting(self):
        for env, flags, expected in (
            ({"GOOGLE_API_KEY": "unrelated"}, [], "requires GEMINI_API_KEY"),
            ({"GEMINI_API_KEY": "test"}, ["--max-output-tokens", "65537"], "cap of 65536"),
            ({"GEMINI_API_KEY": "test"}, ["--model", "custom"], "Use --context-window"),
        ):
            with self.subTest(flags=flags), TemporaryDirectory() as directory:
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, {**env, "XDG_CONFIG_HOME": directory}, clear=True),
                    patch.object(cli, "load_dotenv"), patch("httpx2.Client") as client,
                    # Keep the user's real credential store out of the test.
                    patch("wippen.credentials.load_saved_key", return_value=None),
                    redirect_stderr(stderr), self.assertRaises(SystemExit) as error,
                ):
                    cli_main(["--provider", "gemini", "--workdir", directory, *flags, "test"])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(expected, stderr.getvalue())
                client.assert_not_called()


class FixtureIsolationTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "Needs POSIX permissions that bind the current user")
    def test_cli_fixture_never_reaches_the_account_home(self):
        import anthropic
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from prompt_toolkit.output.plain_text import PlainTextOutput

        from test_repl import MockAnthropic, sse
        from wippen.repl.session import Repl

        # Fixtures often clear the environment. Without XDG variables Wippen
        # would fall back to the account's home, here an unreadable stand-in.
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        home, work = root / "home", root / "work"
        home.mkdir(mode=0o000)
        self.addCleanup(home.chmod, 0o700)
        work.mkdir()
        for keys, task in ((None, ["Run once."]), ("Hello.\r/quit\r", [])):
            with self.subTest(interactive=keys is not None):
                mock = MockAnthropic(sse("end_turn", text="Done."))
                with (
                    create_pipe_input() as keyboard,
                    patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture-key"}, clear=True),
                    patch("pathlib.Path.home", return_value=home),
                    patch.object(cli, "load_dotenv"), patch.object(anthropic, "Anthropic", return_value=mock.client),
                    patch("wippen.repl.session.Repl", side_effect=lambda settings: Repl(
                        settings, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(io.StringIO()))),
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr,
                ):
                    if keys is not None:
                        keyboard.send_text(keys)
                    code = cli_main(["--provider", "anthropic", "--workdir", str(work), *task])
                self.assertEqual(code, 0, stderr.getvalue())
                self.assertEqual(len(mock.requests), 1)
                home.chmod(0o700)
                self.assertEqual(list(home.iterdir()), [])
                home.chmod(0o000)
