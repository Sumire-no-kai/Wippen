"""User directories for configuration, session state and caches, and how a message shows a path."""

import os
import sys
from pathlib import Path


def home_directory() -> Path:
    try:
        return Path.home()
    except RuntimeError:
        if sys.platform != "win32":
            raise
    # Service and child-process environments can omit USERPROFILE even though
    # the signed-in account still has a Windows profile directory.
    import ctypes as C
    from ctypes import wintypes as W
    from uuid import UUID

    profile = (C.c_byte * 16).from_buffer_copy(UUID("5e6c858f-0e22-4760-9afe-ea3317b67173").bytes_le)
    name = W.LPWSTR()
    known_folder = C.WinDLL("shell32").SHGetKnownFolderPath
    known_folder.argtypes = W.LPVOID, W.DWORD, W.HANDLE, C.POINTER(W.LPWSTR)
    known_folder.restype = W.LONG
    if known_folder(profile, 0, None, C.byref(name)) < 0:
        raise RuntimeError("Could not determine the Windows profile directory.")
    try:
        return Path(name.value)
    finally:
        free = C.WinDLL("ole32").CoTaskMemFree
        free.argtypes = (W.LPVOID,)
        free.restype = None
        free(name)


def quoted_path(path: str | Path) -> str:
    """Quote a path for a message and escape characters that could control the terminal."""
    quoted = repr(str(path))
    # repr doubles every backslash. In a Windows path each one is a separator, so show it once.
    return quoted.replace("\\\\", "\\") if sys.platform == "win32" else quoted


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
            root = home_directory() / windows
        return root / "wippen"
    return home_directory() / unix / "wippen"
