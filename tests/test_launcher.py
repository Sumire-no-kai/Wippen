import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from wippen import launcher

ROOT = Path(__file__).resolve().parents[1]

# A fresh interpreter that looks like native Windows: the platform says win32 and fcntl cannot be imported, as on the
# two machines where the beta first crashed with ModuleNotFoundError.
WINDOWS_PROBE = """
import sys
sys.platform = "win32"
sys.modules["fcntl"] = None
from wippen.launcher import main
code = main([])
print("cli imported" if "wippen.cli" in sys.modules else "cli not imported")
raise SystemExit(code)
"""


class LauncherTests(unittest.TestCase):
    def test_native_windows_gets_a_message_instead_of_a_traceback(self):
        result = subprocess.run([sys.executable, "-c", WINDOWS_PROBE], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout.strip(), "cli not imported")
        self.assertIn("inside WSL", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_other_platforms_run_the_cli_with_the_same_arguments(self):
        with patch("sys.platform", "linux"), patch("wippen.cli.main", return_value=7) as run:
            self.assertEqual(launcher.main(["--version"]), 7)
        run.assert_called_once_with(["--version"])


if __name__ == "__main__":
    unittest.main()
