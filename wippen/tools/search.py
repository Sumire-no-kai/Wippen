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
LINE_SCAN_LIMIT = 64 * 1024
TEXT_SCAN_LIMIT = 16 * 1024 * 1024
FILE_SCAN_LIMIT = 10_000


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
            with open_text(workspace.resolve(str(ignore)), errors="surrogateescape") as stream:
                spec += ((directory, _ignore_spec(stream)),)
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


def _ignore_spec(lines: Iterator[str]) -> GitIgnoreSpec:
    """Compile each line alone, so one invalid pattern cannot hide or break the walk.

    PathSpec rejects some patterns, such as `[z-a]` or one ending in a
    backslash. Git 2.55.0 matched nothing with them and still applied the
    file's other lines (observed 2026-12-08). Kept patterns stay in file
    order for negation.
    """
    patterns = []
    for line in lines:
        try:
            patterns.extend(GitIgnoreSpec.from_lines((line,)).patterns)
        except (ValueError, re.error):
            continue
    return GitIgnoreSpec(patterns)


def search(workspace: Workspace, args: dict) -> str:
    """Report matches and say when the regex scan did not reach all text."""
    pattern, mode = args["pattern"], args["mode"]
    try:
        expression = re.compile(pattern) if mode == "regex" else None
    except re.error as exc:
        raise ToolError(f"Invalid regular expression: {exc.msg}.") from exc
    matches = []
    count = 0
    size = 0
    remaining = TEXT_SCAN_LIMIT
    files = long_lines = 0
    limited = False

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
        if files >= FILE_SCAN_LIMIT:
            limited = True
            break
        files += 1
        try:
            with open_text(path) as stream:
                number = 1
                skipping = False
                while remaining:
                    limit = min(LINE_SCAN_LIMIT + 1, remaining)
                    line = stream.readline(limit)
                    if not line:
                        break
                    remaining -= len(line)
                    complete = line.endswith("\n") or len(line) < limit
                    if not skipping and len(line) > LINE_SCAN_LIMIT:
                        long_lines += 1
                        skipping = True
                    if not skipping and complete and expression.search(line):
                        text = line.rstrip("\n")
                        excerpt = text[:MATCH_TEXT_LIMIT]
                        if len(text) > MATCH_TEXT_LIMIT:
                            excerpt += " [line shortened; use read_file]"
                        add_match(f"{quoted_label}:{number}: {excerpt}")
                    if complete:
                        number += 1
                        skipping = False
        except (ReadError, OSError, UnicodeError):
            pass
        if not remaining:
            limited = True
            break
    if count == 0:
        matches.append("No matches in scanned text." if limited or long_lines else "No matches.")
    if count > len(matches):
        matches.append(f"[{count - len(matches)} more matches. Narrow the pattern to see them.]")
    if long_lines:
        matches.append(f"[Skipped {long_lines} lines above the regex line limit. Use read_file to inspect them.]")
    if limited:
        matches.append("[Regex search reached its scan limit. Results may be incomplete.]")
    return "\n".join(matches)
