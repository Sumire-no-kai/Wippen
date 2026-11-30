import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wippen import cli


class CliTests(unittest.TestCase):
    def test_fake_mode_returns_one_json_object_and_passes_task_to_adapter(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "load_dotenv"),
            patch.object(cli._fake_adapter, "complete", return_value="离线答复") as complete,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = cli.main(["--fake", "读一下 scores.csv"])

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
                self.assertEqual(cli.main(["--fake", "test"]), 0)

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
            cli.main(["Read scores.csv"])

        self.assertEqual(exit_error.exception.code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Use --fake", stderr.getvalue())
        complete.assert_not_called()
