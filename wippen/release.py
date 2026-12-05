"""Report the installed version and update supported isolated installations."""

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

from .paths import home_directory, user_directory

_PREVIEW = re.compile(r"(?:a|b|rc|\.dev)\d+")
_INSTALLER_PIN = re.compile(r"wippen==([0-9][0-9A-Za-z.+!_-]*)\Z")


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
        managed = _installer_requirement(prefix)
        if managed is not None:
            return _update_installed_tool(prefix, current, managed)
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


def _installer_requirement(prefix: Path) -> str | None:
    """Recognize our marker next to uv's environment, outside the upgrade."""
    if prefix.name.lower() != "wippen":
        return None
    try:
        with (prefix.parent / ".wippen-install").open(encoding="ascii") as marker:
            lines = marker.read(512).splitlines()
    except (OSError, UnicodeError):
        return None
    if len(lines) != 2 or lines[0] != "wippen-installer-v1":
        return None
    requirement = lines[1]
    return requirement if requirement == "wippen" or _INSTALLER_PIN.fullmatch(requirement) else None


def _update_installed_tool(prefix: Path, current: str, requirement: str) -> int:
    if (pin := _INSTALLER_PIN.fullmatch(requirement)) is not None:
        print(f"Wippen is pinned to {pin[1]}. Rerun the installer without WIPPEN_VERSION to unpin it.")
        return 0
    uv = shutil.which("uv")
    if uv is None:
        home = home_directory() / ".local" / "bin"
        binary_directory = Path(os.environ.get("XDG_BIN_HOME") or home) if sys.platform != "win32" else home
        candidate = binary_directory / ("uv.exe" if sys.platform == "win32" else "uv")
        if candidate.is_file():
            uv = str(candidate)
    if uv is None:
        print("Could not find uv. Open a new terminal or rerun the Wippen installer.", file=sys.stderr)
        return 1
    # Target the environment that owns this CLI even if the invoking shell
    # has a different UV_TOOL_DIR or a project-local uv configuration.
    command = [uv, "tool", "upgrade", "--no-config", "--default-index", "https://pypi.org/simple",
               "--prerelease", "if-necessary", "wippen"]
    environment = {**os.environ, "UV_TOOL_DIR": str(prefix.parent)}
    print(f"Checking for Wippen updates (installed: {current}).", flush=True)
    try:
        if sys.platform == "win32":
            from .windows_update import start_after_exit

            log = user_directory("state") / "update.log"
            start_after_exit(command, environment, log)
            print(f"Wippen will update after this command exits. Follow the result in {log}.")
            return 0
        return subprocess.run(command, check=False, env=environment).returncode
    except OSError:
        print("Could not start the Wippen updater.", file=sys.stderr)
        return 1
