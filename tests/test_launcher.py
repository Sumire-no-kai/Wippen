import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from wippen import launcher

ROOT = Path(__file__).resolve().parents[1]

class LauncherTests(unittest.TestCase):
    def test_imports_and_runs_the_cli_in_a_fresh_interpreter(self):
        result = subprocess.run([sys.executable, "-m", "wippen", "--fake", "hello"], cwd=ROOT,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Offline smoke test", result.stdout)

    def test_other_platforms_run_the_cli_with_the_same_arguments(self):
        with patch("sys.platform", "linux"), patch("wippen.cli.main", return_value=7) as run:
            self.assertEqual(launcher.main(["--version"]), 7)
        run.assert_called_once_with(["--version"])


if __name__ == "__main__":
    unittest.main()
