"""Immutable settings for the pre-tool hook trust boundary."""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class PreToolHook:
    """A literal tool name (or wildcard) and a command argument vector."""

    tool: str
    argv: tuple[str, ...]
    name: str | None = None


def choose_hooks(
    user: tuple[PreToolHook, ...],
    project: tuple[PreToolHook, ...],
    confirm: Callable[[tuple[PreToolHook, ...]], bool] | None,
) -> tuple[PreToolHook, ...]:
    """Take a live snapshot. Reopening a log cannot authorize a project hook."""
    if project and confirm is not None and confirm(project):
        return (*user, *project)
    return user
