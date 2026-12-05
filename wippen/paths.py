"""User directories for configuration, session state and caches."""

import os
import sys
from pathlib import Path


def user_directory(kind: str) -> Path:
    """Apply explicit XDG overrides and otherwise use the platform defaults."""
    xdg, unix, variable, windows = {
        "config": ("XDG_CONFIG_HOME", ".config", "APPDATA", "AppData/Roaming"),
        "state": ("XDG_STATE_HOME", ".local/state", "LOCALAPPDATA", "AppData/Local"),
        "cache": ("XDG_CACHE_HOME", ".cache", "LOCALAPPDATA", "AppData/Local"),
    }[kind]
    root = Path(os.environ.get(xdg) or ".")
    if root.is_absolute():
        return root / "wippen"
    if sys.platform == "win32":
        root = Path(os.environ.get(variable) or ".")
        if not root.is_absolute():
            root = Path.home() / windows
        return root / "wippen"
    return Path.home() / unix / "wippen"
