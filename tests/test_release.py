import argparse
import asyncio
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from wippen import cli, credentials, release
from wippen.repl import provider_dialog

FIXTURE_KEY = "synthetic-key-for-release-tests"


def private_environment(directory: str) -> dict[str, str]:
    """Keep configuration, session logs and caches out of the account's home."""
    return {"XDG_CONFIG_HOME": directory, "XDG_STATE_HOME": str(Path(directory, "state")),
            "XDG_CACHE_HOME": str(Path(directory, "cache"))}


class ReleaseTests(unittest.TestCase):
    def test_version_and_setup_help_exit_before_loading_project_config(self):
        for arguments, expected in ((["--version"], "wippen "), (["setup", "--help"], "wippen setup"),
                                    (["update", "--help"], "wippen update")):
            with self.subTest(arguments=arguments), patch.object(cli, "load_config") as load:
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit) as error:
                    cli.main(arguments)
                self.assertEqual(error.exception.code, 0)
                self.assertIn(expected, output.getvalue())
                load.assert_not_called()

    def test_update_uses_own_pip_and_includes_new_betas(self):
        package = Mock(version="0.1.0b1")
        package.read_text.side_effect = {"direct_url.json": None, "INSTALLER": "pip\n"}.__getitem__
        with (
            TemporaryDirectory() as directory,
            patch.object(release, "distribution", return_value=package),
            patch.object(sys, "prefix", directory),
            patch.object(sys, "platform", "linux"),
            patch.object(release.subprocess, "run", return_value=Mock(returncode=0)) as process,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(["update"]), 0)
        command = process.call_args.args[0]
        self.assertEqual(command[:4], [sys.executable, "-I", "-m", "pip"])
        self.assertIn("https://pypi.org/simple", command)
        self.assertIn("--pre", command)
        self.assertEqual(command[-1], "wippen>=0.1.0b1")
        self.assertEqual(process.call_args.kwargs["env"]["PIP_CONFIG_FILE"], os.devnull)

    def test_update_upgrades_a_shared_pip_install_in_place(self):
        for user_site in (False, True):
            package = Mock(version="0.1.0b2")
            package.read_text.side_effect = {"direct_url.json": None, "INSTALLER": "pip\n"}.__getitem__
            with TemporaryDirectory() as directory:
                package.locate_file.return_value = directory if user_site else str(Path(directory) / "elsewhere")
                with (
                    self.subTest(user_site=user_site),
                    patch.object(release, "distribution", return_value=package),
                    patch.object(sys, "prefix", sys.base_prefix),
                    patch.object(sys, "platform", "linux"),
                    patch.object(release.site, "getusersitepackages", return_value=directory),
                    patch.object(release.subprocess, "run", return_value=Mock(returncode=0)) as process,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    self.assertEqual(cli.main(["update"]), 0)
            command = process.call_args.args[0]
            self.assertEqual(command[:4], [sys.executable, "-I", "-m", "pip"])
            self.assertEqual("--user" in command, user_site)
            self.assertEqual(command[-2:], ["--pre", "wippen>=0.1.0b2"])
            self.assertIn("shared Python", output.getvalue())

    def test_update_on_windows_waits_for_wippen_to_exit(self):
        package = Mock(version="0.1.0b2")
        package.read_text.side_effect = {"direct_url.json": None, "INSTALLER": "pip\n"}.__getitem__
        handoff = Mock()
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"XDG_STATE_HOME": directory}),
            patch.dict(sys.modules, {"wippen.windows_update": handoff}),
            patch.object(release, "distribution", return_value=package),
            patch.object(sys, "prefix", sys.base_prefix),
            patch.object(sys, "platform", "win32"),
            patch.object(release.subprocess, "run") as process,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(cli.main(["update"]), 0)
        process.assert_not_called()
        command, _environment, log = handoff.start_after_exit.call_args.args
        self.assertEqual(command[-1], "wippen>=0.1.0b2")
        # pip leaves the running interpreter in place, so it can wait for the launcher.
        self.assertEqual(handoff.start_after_exit.call_args.kwargs, {"python": Path(sys.executable)})
        self.assertEqual(log.name, "update.log")
        self.assertIn("after this command exits", output.getvalue())

    def test_update_declines_checkout_install(self):
        package = Mock(version="0.1.0b1")
        package.read_text.return_value = '{"dir_info": {"editable": true}}'
        with (
            TemporaryDirectory() as directory,
            patch.object(release, "distribution", return_value=package),
            patch.object(sys, "prefix", directory),
            patch.object(release.subprocess, "run") as process,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["update"])
        self.assertEqual(error.exception.code, 2)
        process.assert_not_called()


class SetupTests(unittest.TestCase):
    def setUp(self):
        # An editable checkout loads its real .env, whose keys would replace the
        # test's and could reach the network.
        dotenv = patch.object(cli, "load_dotenv")
        dotenv.start()
        self.addCleanup(dotenv.stop)

    def test_setup_stores_key_separately_and_keeps_unrelated_settings(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"provider": "anthropic", "max_turns": 5}), encoding="utf-8")
            store, output = Mock(), io.StringIO()
            with (
                patch.object(credentials, "_user_directory", return_value=Path(directory)),
                patch.object(credentials, "_credential_store", return_value=store),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(credentials, "load_saved_key", return_value=None),
                patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                    "deepseek", FIXTURE_KEY, "deepseek-v4-pro", True,
                )),
                redirect_stdout(output),
            ):
                self.assertEqual(cli.main(["setup"]), 0)
            store.set_password.assert_called_once_with("wippen", "DEEPSEEK_API_KEY", FIXTURE_KEY)
            saved = config.read_text(encoding="utf-8")
            self.assertEqual(json.loads(saved), {"preset": "deepseek", "model": "deepseek-v4-pro", "max_turns": 5})
            self.assertNotIn(FIXTURE_KEY, output.getvalue() + saved)

    def test_saved_key_never_applies_to_custom_origin(self):
        output = io.StringIO()
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(credentials, "load_saved_key", return_value=FIXTURE_KEY) as key,
            redirect_stderr(output),
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["--workdir", directory, "--provider", "openai",
                      "--base-url", "https://example.invalid/v1", "task"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("requires OPENAI_API_KEY", output.getvalue())
        key.assert_not_called()

    def test_official_sdk_receives_saved_key_without_redirects(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(credentials, "load_saved_key", return_value=FIXTURE_KEY) as key,
            patch.object(cli, "configure_model_catalog", return_value=None),
            patch("anthropic.DefaultHttpxClient") as http,
            patch("anthropic.Anthropic", side_effect=RuntimeError("stop before network")) as client,
            self.assertRaisesRegex(RuntimeError, "stop before network"),
        ):
            cli.main(["--workdir", directory, "--provider", "anthropic", "task"])
        key.assert_called_once_with("ANTHROPIC_API_KEY")
        http.assert_called_once_with(follow_redirects=False)
        self.assertEqual(client.call_args.kwargs["api_key"], FIXTURE_KEY)
        self.assertEqual(client.call_args.kwargs["base_url"], "https://api.anthropic.com")


    def test_interactive_start_opens_settings_without_a_model_key(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(credentials, "load_saved_key", return_value=None),
            patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                "openai", FIXTURE_KEY, "gpt-6.2-sol", True,
            )) as choose,
            patch.object(credentials, "_credential_store", return_value=Mock()) as store,
            patch.object(cli, "_run_provider", return_value=0) as start,
            redirect_stdout(io.StringIO()) as terminal,
            redirect_stderr(io.StringIO()),
        ):
            log_dir = Path(directory) / "session-logs"
            self.assertEqual(cli.main(["--workdir", directory, "--log-dir", str(log_dir), "--token-budget", "500"]), 0)
        choose.assert_called_once()
        self.assertNotIn(FIXTURE_KEY, terminal.getvalue())
        store.return_value.set_password.assert_called_once_with("wippen", "OPENAI_API_KEY", FIXTURE_KEY)
        args = start.call_args.args[0]
        self.assertEqual(args.provider, "openai")
        self.assertEqual(args.log_dir, log_dir)
        self.assertEqual(args.token_budget, 500)

    def test_adding_another_key_can_keep_the_existing_default(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            original = '{"provider": "anthropic", "model": "my-model"}'
            config.write_text(original, encoding="utf-8")
            with (
                patch.object(credentials, "_user_directory", return_value=Path(directory)),
                patch.object(credentials, "_credential_store", return_value=Mock()) as store,
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(credentials, "load_saved_key", return_value=None),
                patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                    "openai", FIXTURE_KEY, "gpt-6.2-sol", False,
                )),
                redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(credentials.edit_settings(cli._connection_choices()))
            store.return_value.set_password.assert_called_once_with("wippen", "OPENAI_API_KEY", FIXTURE_KEY)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_in_session_key_without_keyring_stays_in_process_memory(self):
        session_keys = {}
        with TemporaryDirectory() as directory:
            with (
                patch.object(credentials, "_user_directory", return_value=Path(directory)),
                patch.object(credentials, "_credential_store", side_effect=credentials.CredentialStoreError),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(credentials, "load_saved_key", return_value=None),
                patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                    "gemini", FIXTURE_KEY, "gemini-3.8-flash", True,
                )),
                patch.object(provider_dialog, "confirm", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(credentials.edit_settings(cli._connection_choices(), session_keys))
            self.assertNotIn(FIXTURE_KEY, (Path(directory) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(session_keys, {"GEMINI_API_KEY": FIXTURE_KEY})

    def test_settings_can_start_new_chat_with_a_saved_key_and_unchanged_defaults(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            original = '{"provider": "anthropic", "model": "claude-haiku-5-5"}'
            config.write_text(original, encoding="utf-8")
            output = io.StringIO()
            with (
                patch.object(credentials, "_user_directory", return_value=root),
                patch.object(credentials, "_credential_store") as store,
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(credentials, "load_saved_key", return_value=FIXTURE_KEY),
                patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                    "openai", "", "gpt-6.2-sol", False, True,
                )),
                redirect_stdout(output),
            ):
                change = credentials.edit_settings(cli._connection_choices(), ask_new_chat=True)
            self.assertEqual(change, credentials.SettingsChange("provider", "openai", "gpt-6.2-sol", False, True))
            self.assertEqual(config.read_text(encoding="utf-8"), original)
            self.assertEqual(output.getvalue(), "")
            store.assert_not_called()


    def test_missing_key_keeps_the_requested_connection_and_other_flags(self):
        real_run = cli._run_provider
        runs = []

        def run_provider(args, *rest, **options):
            runs.append(argparse.Namespace(**vars(args)))
            return real_run(args, *rest, **options) if len(runs) == 1 else 0

        with (
            TemporaryDirectory() as directory, TemporaryDirectory() as added,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(credentials, "load_saved_key", return_value=None),
            patch.object(credentials, "_credential_store", return_value=Mock()),
            patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                "deepseek", FIXTURE_KEY, "deepseek-v4-flash", False,
            )) as connection,
            patch.object(cli, "_run_provider", side_effect=run_provider),
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(cli.main(["--workdir", directory, "--preset", "deepseek", "--model", "deepseek-v4-flash",
                                       "--add-dir", added, "--yes", "--max-output-tokens", "4000"]), 0)
        self.assertIn("requires DEEPSEEK_API_KEY", errors.getvalue())
        # The model named on the command line is preselected once the key lists it.
        check = connection.call_args.kwargs["check"]
        with patch("wippen.providers.model_list.list_models", return_value=("deepseek-v4-pro", "deepseek-v4-flash")):
            self.assertEqual(check("deepseek", FIXTURE_KEY).selected, "deepseek-v4-flash")
        restarted = runs[1]
        self.assertEqual((restarted.preset, restarted.model), ("deepseek", "deepseek-v4-flash"))
        self.assertEqual(restarted.add_dir, [Path(added)])
        self.assertTrue(restarted.yes)
        self.assertEqual(restarted.max_output_tokens, 4000)

    def test_custom_origin_without_an_environment_key_explains_instead_of_opening_settings(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(credentials, "load_saved_key", return_value=FIXTURE_KEY) as key,
            patch.object(provider_dialog, "connection_settings") as choose,
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["--workdir", directory, "--provider", "openai", "--base-url", "https://example.invalid/v1"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("Saved API keys are used only with the provider's official endpoint", errors.getvalue())
        key.assert_not_called()
        choose.assert_not_called()

    def test_relaunch_drops_only_flags_tied_to_a_different_connection(self):
        def parsed(**values):
            fields = dict(provider="anthropic", preset=None, model="claude-haiku-5-5", base_url="https://proxy.invalid",
                          clear_old_at=9000, anthropic_prompt_cache=True, context_window=50000, max_output_tokens=4000,
                          workdir=Path("start"), continue_session=True, resume=None, max_turns=5)
            return argparse.Namespace(**(fields | values))

        same = parsed()
        cli._apply_relaunch(same, cli._Relaunch("provider", "anthropic", "claude-haiku-5-5", "anthropic",
                                                "claude-haiku-5-5"))
        self.assertEqual(vars(same), vars(parsed(provider="anthropic")))

        other = parsed()
        cli._apply_relaunch(other, cli._Relaunch("preset", "kimi", "kimi-k3.1-pro", "anthropic", "claude-haiku-5-5",
                                                 workdir=Path("session"), new_chat=True))
        self.assertEqual(vars(other), vars(parsed(
            provider=None, preset="kimi", model="kimi-k3.1-pro", base_url=None, clear_old_at=None,
            anthropic_prompt_cache=None, context_window=None, max_output_tokens=None, workdir=Path("session"),
            continue_session=False,
        )))

    def test_new_default_removes_settings_for_the_previous_provider(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "dotfiles.json"
            target.write_text(json.dumps({
                "provider": "anthropic", "model": "claude-haiku-5-5", "anthropic_prompt_cache": True,
                "max_output_tokens": 4000, "max_turns": 5,
            }), encoding="utf-8")
            config = Path(directory) / "config.json"
            config.symlink_to(target)
            output = io.StringIO()
            with (
                patch.dict(os.environ, {"OPENAI_API_KEY": "environment-key"}),
                patch.object(credentials, "_user_directory", return_value=Path(directory)),
                patch.object(credentials, "_credential_store", return_value=Mock()),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(provider_dialog, "connection_settings", return_value=provider_dialog.ConnectionInput(
                    "openai", FIXTURE_KEY, "gpt-6.2-sol", True,
                )),
                redirect_stdout(output),
            ):
                change = credentials.edit_settings(cli._connection_choices())
            self.assertEqual(change, credentials.SettingsChange("provider", "openai", "gpt-6.2-sol", True))
            self.assertTrue(config.is_symlink())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                             {"provider": "openai", "model": "gpt-6.2-sol", "max_turns": 5})
            self.assertIn("anthropic_prompt_cache, max_output_tokens", output.getvalue())
            self.assertIn("OPENAI_API_KEY is set in the environment", output.getvalue())

    def test_only_a_saved_key_is_sent_when_the_field_is_left_blank(self):
        for saved in (None, "saved-key"):
            with self.subTest(saved=saved), TemporaryDirectory() as directory:
                with (
                    patch.dict(os.environ, {"OPENAI_API_KEY": "environment-key"}),
                    patch.object(credentials, "_user_directory", return_value=Path(directory)),
                    patch.object(sys.stdin, "isatty", return_value=True),
                    patch.object(credentials, "load_saved_key", return_value=saved),
                    patch.object(provider_dialog, "connection_settings", return_value=None) as screen,
                ):
                    self.assertIsNone(credentials.edit_settings(cli._connection_choices()))
                    step = screen.call_args.kwargs["prepare"]("openai")
                    with patch("wippen.providers.model_list.list_models", return_value=("gpt-6.2-sol",)) as listed:
                        screen.call_args.kwargs["check"]("openai", "")
                # The environment key may belong to a custom endpoint, so it never reaches the official one.
                self.assertIs(step.needs_key, saved is None)
                self.assertIn("OPENAI_API_KEY from the environment is not sent", step.note)
                self.assertEqual(listed.call_args.args, ("openai", "https://api.openai.com/v1", saved or ""))

    def test_a_locked_store_is_reported_without_the_key(self):
        from keyring.errors import KeyringLocked

        store = Mock()
        store.get_password.side_effect = KeyringLocked("locked")
        with patch.object(credentials, "_credential_store", return_value=store), redirect_stderr(io.StringIO()) as errors:
            self.assertIsNone(credentials.load_saved_key("OPENAI_API_KEY"))
        self.assertIn("could not read the saved OPENAI_API_KEY (KeyringLocked)", errors.getvalue())


class ProviderDialogTests(unittest.TestCase):
    MODELS = provider_dialog.ModelChoice(("gpt-6.2-sol", "gpt-6.2-terra"), "gpt-6.2-sol", 3, "gpt-6.2-sol")

    def drive(self, steps, *, check, ask_new_chat=False):
        """Run the settings screen once, sending each step's keys after the previous step settled."""
        screen = provider_dialog._SettingsScreen(
            ("anthropic", "openai"), None, prepare=lambda _name: provider_dialog.ProviderStep(True, True),
            check=check, first_connection=True, replaces_endpoint=False, ask_new_chat=ask_new_chat,
        )

        async def run():
            with create_pipe_input() as input_pipe, create_app_session(input=input_pipe, output=DummyOutput()):
                application = screen.application()
                finished = asyncio.ensure_future(application.run_async())
                for keys, settled in steps:
                    input_pipe.send_text(keys)
                    for _ in range(500):
                        if finished.done() or settled(screen):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        self.fail(f"the screen did not settle after {keys!r}")
                return await finished

        return asyncio.run(run()), screen

    def test_one_screen_chooses_provider_checks_key_and_picks_a_model(self):
        checked = []

        def check(name, key):
            checked.append((name, key))
            return self.MODELS

        result, _screen = self.drive([
            ("\x1b[B\r", lambda screen: screen.dialog_kind == "key"),
            # A bracketed paste, as terminals deliver a pasted key.
            (f"\x1b[200~{FIXTURE_KEY}\x1b[201~\r", lambda screen: screen.dialog_kind == "models"),
            ("\x1b[B\r", lambda screen: False),
        ], check=check)
        self.assertEqual(checked, [("openai", FIXTURE_KEY)])
        self.assertEqual(result, provider_dialog.ConnectionInput("openai", FIXTURE_KEY, "gpt-6.2-terra", True))
        self.assertNotIn(FIXTURE_KEY, repr(result))

    def test_a_rejected_key_stays_on_the_key_step(self):
        def check(_name, _key):
            raise provider_dialog.KeyCheckError("HTTP 401", rejected=True)

        result, screen = self.drive([
            ("\r", lambda screen: screen.dialog_kind == "key"),
            (f"{FIXTURE_KEY}\r", lambda screen: "rejected" in screen.error.text),
            ("\x1b", lambda screen: False),
        ], check=check)
        self.assertIsNone(result)
        self.assertEqual(screen.dialog_kind, "key")
        self.assertIn("Anthropic rejected this key (HTTP 401)", screen.error.text)

    def test_an_unreachable_provider_saves_nothing(self):
        def check(_name, _key):
            raise provider_dialog.KeyCheckError("could not connect", rejected=False)

        result, screen = self.drive([
            ("\r", lambda screen: screen.dialog_kind == "key"),
            (f"{FIXTURE_KEY}\r", lambda screen: "Could not check" in screen.error.text),
            ("\x1b", lambda screen: False),
        ], check=check)
        self.assertIsNone(result)
        self.assertIn("could not connect", screen.error.text)

    def test_the_new_chat_question_is_the_last_step_of_the_same_screen(self):
        for keys, start_new in (("\r", True), ("\x1b", False)):
            with self.subTest(keys=keys):
                result, _screen = self.drive([
                    ("\x1b[B\r", lambda screen: screen.dialog_kind == "key"),
                    (f"{FIXTURE_KEY}\r", lambda screen: screen.dialog_kind == "models"),
                    ("\r", lambda screen: screen.dialog_kind == "new_chat"),
                    (keys, lambda screen: False),
                ], check=lambda _name, _key: self.MODELS, ask_new_chat=True)
                # Esc declines only the new conversation; the settings are still saved.
                self.assertEqual(result, provider_dialog.ConnectionInput(
                    "openai", FIXTURE_KEY, "gpt-6.2-sol", True, start_new,
                ))

    def test_model_choice_offers_startable_models_with_the_suggestion_first(self):
        choice = credentials._model_choice(
            "openai", "https://api.openai.com/v1", ("unknown-model-x", "my-model", "gpt-6.2-sol", "gpt-6.2-sol"),
            "my-model", "gpt-6.2-sol",
        )
        # The current model stays available although Wippen does not know its limits.
        self.assertEqual(choice, provider_dialog.ModelChoice(("gpt-6.2-sol", "my-model"), "my-model", 1, "gpt-6.2-sol"))

    def test_cancelling_first_time_settings_exits(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, private_environment(directory), clear=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(credentials, "load_saved_key", return_value=None),
            patch.object(provider_dialog, "connection_settings", return_value=None),
            patch("builtins.input") as typed,
            redirect_stdout(io.StringIO()) as terminal,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["--workdir", directory]), 0)
        typed.assert_not_called()
        self.assertIn("No provider connected", terminal.getvalue())

    def test_confirm_accepts_only_the_first_button(self):
        for keys, expected in (("\r", True), ("\t\r", False), ("\x03", False), ("\x1b", False)):
            with (self.subTest(keys=keys), create_pipe_input() as input_pipe,
                  create_app_session(input=input_pipe, output=DummyOutput())):
                input_pipe.send_text(keys)
                self.assertIs(provider_dialog.confirm("Apply", "Start a new conversation?", "New chat", "Keep chat"),
                              expected)
