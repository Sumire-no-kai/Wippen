"""Walk selected workspaces using nested Git ignore rules."""

import fnmatch
import json
import re
from collections.abc import Iterator
from pathlib import Path

from pathspec import GitIgnoreSpec

from ..core.tool_registry import ToolError
from .workspace import ReadError, TEXT_LIMIT, Workspace, open_text

SEARCH_LIMIT = 100
MATCH_TEXT_LIMIT = 300


def visible_paths(workspace: Workspace, *, include_directories: bool = False) -> Iterator[tuple[Path, Path]]:
    """Yield each visible path and its selected root, with no link traversal."""
    seen: set[Path] = set()
    for root in workspace.roots:
        if any(part.casefold() == ".git" for part in root.path.parts):
            continue
        for path in _walk(workspace, root.path, (), include_directories=include_directories):
            if path not in seen:
                seen.add(path)
                yield root.path, path


def _walk(
    workspace: Workspace,
    directory: Path,
    inherited: tuple[tuple[Path, GitIgnoreSpec], ...],
    *,
    include_directories: bool,
) -> Iterator[Path]:
    """Apply each .gitignore relative to its directory and prune ignored trees."""
    spec = inherited
    try:
        ignore = directory / ".gitignore"
        if not ignore.is_symlink() and ignore.is_file():
            # check_file().include is tri-state, which preserves nested
            # negation rules when applying parent specifications in order.
            # PathSpec 0.12.1 and gitignore(5), checked 2026-12-01.
            with open_text(workspace.resolve(str(ignore))) as stream:
                spec += ((directory, GitIgnoreSpec.from_lines(stream)),)
        children = sorted(directory.iterdir(), key=lambda candidate: candidate.name)
    except (ReadError, OSError, UnicodeError, ValueError):
        return
    for child in children:
        if child.name.casefold() == ".git" or child.is_symlink():
            continue
        try:
            path = workspace.resolve(str(child))
            is_dir = path.is_dir()
        except (ReadError, OSError):
            continue
        ignored = False
        for parent, rules in spec:
            name = child.relative_to(parent).as_posix()
            result = rules.check_file(name + "/" if is_dir else name).include
            if result is not None:
                ignored = result
        if ignored:
            continue
        if is_dir:
            if include_directories:
                yield path
            yield from _walk(workspace, path, spec, include_directories=include_directories)
        elif path.is_file():
            yield path


def search(workspace: Workspace, args: dict) -> str:
    """Return a bounded glob or line-matching search with the exact omitted count."""
    pattern, mode = args["pattern"], args["mode"]
    try:
        expression = re.compile(pattern) if mode == "regex" else None
    except re.error as exc:
        raise ToolError(f"Invalid regular expression: {exc.msg}.") from exc
    matches = []
    count = 0
    size = 0

    def add_match(value: str) -> None:
        nonlocal count, size
        count += 1
        if len(matches) == count - 1 and len(matches) < SEARCH_LIMIT and size + len(value) + 1 <= TEXT_LIMIT:
            matches.append(value)
            size += len(value) + 1

    for root, path in visible_paths(workspace):
        label = path.relative_to(root).as_posix() if root == workspace.primary else str(path)
        quoted_label = json.dumps(label, ensure_ascii=False)
        if expression is None:
            if not fnmatch.fnmatchcase(path.relative_to(root).as_posix(), pattern):
                continue
            add_match(quoted_label)
            continue
        try:
            with open_text(path) as stream:
                for number, line in enumerate(stream, 1):
                    if expression.search(line):
                        text = line.rstrip("\n")
                        excerpt = text[:MATCH_TEXT_LIMIT]
                        if len(text) > MATCH_TEXT_LIMIT:
                            excerpt += " [line shortened; use read_file]"
                        add_match(f"{quoted_label}:{number}: {excerpt}")
        except (ReadError, OSError, UnicodeError):
            continue
    if count == 0:
        return "No matches."
    if count > len(matches):
        matches.append(f"[{count - len(matches)} more matches. Narrow the pattern to see them.]")
    return "\n".join(matches)
