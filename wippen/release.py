"""Report the installed version and update an isolated pip installation."""

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

_PREVIEW = re.compile(r"(?:a|b|rc|\.dev)\d+")


def installed_version() -> str:
    try:
        return version("wippen")
    except PackageNotFoundError:
        return "uninstalled"


def update(argv: Sequence[str]) -> int:
    """Use the Python that owns Wippen, without updating a shared environment."""
    parser = argparse.ArgumentParser(prog="wippen update", description=__doc__)
    parser.parse_args(argv)
    try:
        package = distribution("wippen")
    except PackageNotFoundError:
        parser.error("Install Wippen from PyPI before updating.")
    current = package.version
    preview = bool(_PREVIEW.search(current))
    prefix = Path(sys.prefix)
    if (prefix / "pipx_metadata.json").is_file():
        args = " --pip-args=--pre" if preview else ""
        print(f"This installation is managed by pipx. Run: pipx upgrade wippen{args}")
        return 2
    if (prefix / "uv-receipt.toml").is_file():
        args = " --prerelease allow" if preview else ""
        print(f"This installation is managed by uv. Run: uv tool upgrade wippen{args}")
        return 2
    if package.read_text("direct_url.json") is not None:
        parser.error("Update your checkout or reinstall Wippen from PyPI.")
    if sys.prefix == sys.base_prefix or (package.read_text("INSTALLER") or "").strip() != "pip":
        parser.error("Use the package manager that installed Wippen, or install it with pip in a virtual environment.")

    # The lower bound prevents an unavailable or yanked current version from
    # silently downgrading a user. Beta installations can discover newer betas.
    command = [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--upgrade",
               "--index-url", "https://pypi.org/simple", "--only-binary", ":all:"]
    if preview:
        command.append("--pre")
    command.append(f"wippen>={current}")
    print(f"Checking for Wippen updates (installed: {current}).", flush=True)
    try:
        result = subprocess.run(command, check=False, env={**os.environ, "PIP_CONFIG_FILE": os.devnull})
    except OSError:
        print("Could not start pip in this environment.", file=sys.stderr)
        return 1
    return result.returncode
