"""Recognize runtime-created Linux container markers for an explicit one-shot opt-in."""

import stat
import sys
from collections.abc import Callable
from pathlib import Path
from os import stat_result

MARKERS = (("podman", Path("/run/.containerenv")), ("docker", Path("/.dockerenv")))


def container_requested(flag: bool, value: str | None) -> bool:
    """Only the operator's flag or exact environment opt-in selects this mode."""
    return flag or value == "1"


def container_runtime(platform: str, read_marker: Callable[[Path], stat_result]) -> str | None:
    """Accept only fixed, root-owned runtime files on Linux.

    Environment variables and cgroup names are insufficient. A filesystem
    marker is an operational check, so the caller still owns container setup.
    """
    if platform != "linux":
        return None
    for runtime, path in MARKERS:
        try:
            info = read_marker(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022:
            return runtime
    return None


def detect_container() -> str | None:
    return container_runtime(sys.platform, Path.lstat)
