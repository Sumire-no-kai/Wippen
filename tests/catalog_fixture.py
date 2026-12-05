"""Use fixed offline catalog data when exercising real CLI wiring."""

import os
from unittest.mock import patch

from wippen import cli

_WINDOWS_RUNTIME = {name: os.environ[name] for name in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR")
                    if os.name == "nt" and name in os.environ}


def cli_main(*args, **kwargs):
    # Fixtures clear provider settings without stripping the OS locations
    # required by native SDKs, certificates and subprocesses on Windows.
    missing = {name: value for name, value in _WINDOWS_RUNTIME.items() if name not in os.environ}
    with patch.dict(os.environ, missing), patch("wippen.cli.configure_model_catalog", return_value=None):
        return cli.main(*args, **kwargs)
