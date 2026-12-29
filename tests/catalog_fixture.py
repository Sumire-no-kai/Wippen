"""Use fixed offline catalog data when exercising real CLI wiring."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wippen import cli

_WINDOWS_RUNTIME = {name: os.environ[name] for name in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR")
                    if os.name == "nt" and name in os.environ}


def private_user_directories(root: str) -> dict[str, str]:
    """Name temporary user directories for each one the environment leaves unset.

    Many fixtures clear the environment. Without an absolute XDG variable,
    Wippen falls back to the account's home, so a run would read the
    developer's configuration and memory and write session logs beside theirs.
    """
    kinds = (("XDG_CONFIG_HOME", "config"), ("XDG_STATE_HOME", "state"), ("XDG_CACHE_HOME", "cache"))
    return {name: str(Path(root) / kind) for name, kind in kinds if not Path(os.environ.get(name) or ".").is_absolute()}


def cli_main(*args, **kwargs):
    # Fixtures clear provider settings without stripping the OS locations
    # required by native SDKs, certificates and subprocesses on Windows.
    missing = {name: value for name, value in _WINDOWS_RUNTIME.items() if name not in os.environ}
    with (
        TemporaryDirectory() as root,
        patch.dict(os.environ, missing | private_user_directories(root)),
        patch("wippen.cli.configure_model_catalog", return_value=None),
        patch("wippen.update_notice.newer_version", return_value=None),
    ):
        return cli.main(*args, **kwargs)
