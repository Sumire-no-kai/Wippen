"""Start the CLI, or explain why this platform cannot run it.

The CLI imports modules that exist only on Unix: session logs lock files with fcntl, and the shell sandbox uses
Seatbelt or bubblewrap. On native Windows that import fails with a traceback, so the platform is checked here first,
before anything from the CLI is imported.
"""

import sys
from collections.abc import Sequence

WINDOWS_MESSAGE = (
    "wippen: Wippen runs on macOS and Linux, not on native Windows. On Windows, install it inside WSL "
    "(Windows Subsystem for Linux) with Python 3.13 or newer: https://learn.microsoft.com/en-us/windows/wsl/install"
)


def main(argv: Sequence[str] | None = None) -> int:
    if sys.platform == "win32":
        print(WINDOWS_MESSAGE, file=sys.stderr)
        return 1
    from .cli import main as run_cli

    return run_cli(argv)
