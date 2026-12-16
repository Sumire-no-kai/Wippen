"""Start the CLI from an installed command or python -m wippen."""

from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    from .cli import main as run_cli

    return run_cli(argv)
