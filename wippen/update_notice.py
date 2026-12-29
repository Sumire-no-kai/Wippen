"""Tell an interactive session that PyPI has a newer Wippen, without delaying its start.

A start shows what the last check found. If that check is a day old, the next
one runs in the background for the start after it. Nothing is installed here:
`wippen update` does that.
"""

import json
import os
import re
import sys
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from threading import Thread
from time import time
from urllib.request import Request, urlopen

from .paths import user_directory
from .release import installer_requirement

INDEX = "https://pypi.org/simple/wippen/"
CHECK_SECONDS = 24 * 60 * 60
ANSWER_LIMIT = 4 * 1024 * 1024
_VERSION = re.compile(r"([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})(?:(a|b|rc)([0-9]{1,6}))?")
_WHEEL = re.compile(r"wippen-([^-]+)-py3-none-any\.whl")
_PYTHON = re.compile(r">=3\.([0-9]{1,3})")


def newer_version(*, root: Path | None = None) -> str | None:
    """The version to suggest, as of the last check, or None."""
    current = _updatable_version()
    if current is None:
        return None
    cache = (root or user_directory("cache")) / "versions.json"
    try:
        with cache.open("rb") as source:
            published = json.loads(source.read(ANSWER_LIMIT))
            age = time() - os.fstat(source.fileno()).st_mtime
        if not isinstance(published, list) or not all(isinstance(item, str) for item in published):
            raise ValueError("Expected a list of versions.")
    except (OSError, ValueError):
        published, age = [], CHECK_SECONDS
    if not 0 <= age < CHECK_SECONDS:
        Thread(target=_check, args=(cache,), name="update-check", daemon=True).start()
    return _suggestion(current, published)


def _updatable_version() -> str | None:
    """The installed version, unless this copy follows a checkout, a local file or a pin."""
    try:
        package = distribution("wippen")
    except PackageNotFoundError:
        return None
    if package.read_text("direct_url.json") is not None:
        return None
    if installer_requirement(Path(sys.prefix)) not in (None, "wippen"):
        return None
    return package.version


def _suggestion(current: str, published: list[str]) -> str | None:
    """Prefer a stable version, and offer a preview only to someone who already runs one."""
    installed = _order(current)
    if installed is None:
        return None
    newer = [version for version in published if (order := _order(version)) is not None and order > installed]
    stable = [version for version in newer if not _is_preview(version)]
    return max(stable or (newer if _is_preview(current) else []), key=_order, default=None)


def _order(version: str) -> tuple[int, int, int, str, int] | None:
    """A sort key for the version forms Wippen publishes. Any other form is never suggested."""
    match = _VERSION.fullmatch(version)
    if match is None:
        return None
    major, minor, patch, phase, number = match.groups()
    # "a", "b" and "rc" sort before "z", which stands for the finished release.
    return int(major), int(minor), int(patch), phase or "z", int(number or 0)


def _is_preview(version: str) -> bool:
    match = _VERSION.fullmatch(version)
    return match is not None and match[4] is not None


def _check(cache: Path) -> None:
    """Save the versions this Python can install. The request names the package and nothing about the user."""
    request = Request(INDEX, headers={"Accept": "application/vnd.pypi.simple.v1+json", "User-Agent": "wippen"})
    try:
        with urlopen(request, timeout=8) as response:
            raw = response.read(ANSWER_LIMIT + 1)
        if len(raw) > ANSWER_LIMIT:
            raise ValueError("The package index exceeds the size limit.")
        published = _installable(json.loads(raw))
        cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The process can end at any time. A half-written file is not valid
        # JSON, so the next start ignores it and checks again.
        cache.write_text(json.dumps(published), encoding="utf-8")
    except (OSError, ValueError, HTTPException):
        # Only the suggestion is lost, and the next start tries again.
        # `wippen update` reports the reason when PyPI cannot be reached.
        pass


def _installable(index: object) -> list[str]:
    """The versions `wippen update` could install: wheels that are not yanked and accept this Python."""
    files = index.get("files") if isinstance(index, dict) else None
    if not isinstance(files, list):
        raise ValueError("Expected a list of files.")
    versions = []
    for item in files:
        if not isinstance(item, dict) or item.get("yanked"):
            continue
        wheel = _WHEEL.fullmatch(str(item.get("filename")))
        python = _PYTHON.fullmatch(str(item.get("requires-python")))
        if wheel and python and int(python[1]) <= sys.version_info.minor:
            versions.append(wheel[1])
    return versions
