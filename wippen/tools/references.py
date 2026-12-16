"""Resolve explicit workspace references and expose candidates to the interface."""

import json
import re
from dataclasses import dataclass
from heapq import nsmallest
from pathlib import Path

from ..core.attachments import MediaBlock, TextBlock
from ..core.media_submission import UnreadyAttachmentInput
from ..core.messages import ModelError, UserMessage
from .attachments import ATTACHMENT_SUFFIXES, read_attachment
from .search import visible_paths
from .workspace import ReadError, Workspace, open_text

INLINE_LIMIT = 256 * 1024
REFERENCE_LIMIT = 20
_MENTION = re.compile(r'(?<![\w@])@(?:"(?P<quoted>[^"\r\n]+)"(?P<suffix>#[0-9]+-[0-9]+)?|(?P<plain>\S+))')
_RANGE = re.compile(r'#([0-9]+)-([0-9]+)$')


@dataclass(frozen=True)
class _Reference:
    path: Path
    lines: tuple[int, int] | None = None


def reference_candidates(workspace: Workspace, query: str) -> list[str]:
    """Fuzzy-match visible workspace paths without depending on an input widget."""
    def ranked():
        needle = query.casefold()
        for _, path in visible_paths(workspace, include_directories=True):
            label = _label(workspace, path)
            name, display = path.name.casefold(), label.casefold()
            if name.startswith(needle):
                tier = 0
            elif needle in display:
                tier = 1
            else:
                remaining = iter(display)
                if not all(character in remaining for character in needle):
                    continue
                tier = 2
            yield (tier, len(label), label)

    return [label for _, _, label in nsmallest(REFERENCE_LIMIT, ranked())]


def expand_references(workspace: Workspace, task: str) -> str | UserMessage:
    """Append selected file content to the initial user task before its first send."""
    sections = []
    attachments: list[MediaBlock] = []
    seen: set[_Reference] = set()
    for match in _MENTION.finditer(task):
        reference = _resolve_reference(workspace, match)
        if reference is not None and reference not in seen:
            seen.add(reference)
            path = reference.path
            if reference.lines is None and path.is_file() and path.suffix.casefold() in ATTACHMENT_SUFFIXES:
                try:
                    attachments.append(read_attachment(path))
                except ModelError as exc:
                    return UnreadyAttachmentInput(task, attachment_error=f"{path.name!r}: {exc}")
            else:
                sections.append(_render(workspace, reference))
    text = task + "".join(f"\n\n{section}" for section in sections)
    if not attachments:
        return text
    return UserMessage.from_blocks((TextBlock(text), *attachments))


def _resolve_reference(workspace: Workspace, match: re.Match[str]) -> _Reference | None:
    quoted = match["quoted"]
    if quoted is not None:
        candidates = [(quoted, _RANGE.search(match["suffix"] or ""))]
    else:
        token = match["plain"]
        stripped = token.rstrip(".,!?;:)]}'\"" + chr(96))
        candidates = []
        for candidate in dict.fromkeys((token, stripped)):
            span = _RANGE.search(candidate)
            candidates.append((candidate[:span.start()] if span else candidate, span))
    for name, span in candidates:
        try:
            path = workspace.resolve(name)
        except ReadError:
            continue
        if _git_path(path):
            continue
        try:
            lines = (int(span[1]), int(span[2])) if span else None
        except ValueError:
            continue
        if lines is not None and (lines[0] < 1 or lines[1] < lines[0] or not path.is_file()):
            continue
        if path.is_file() or path.is_dir():
            return _Reference(path, lines)
    return None


def _render(workspace: Workspace, reference: _Reference) -> str:
    path = reference.path
    label = json.dumps(_label(workspace, path), ensure_ascii=False)
    if path.is_dir():
        return _render_directory(workspace, path, label)
    if path.suffix.casefold() in ATTACHMENT_SUFFIXES:
        return f"Referenced path {label}."
    try:
        with open_text(path, newline="") as stream:
            raw = stream.buffer.read(INLINE_LIMIT + 1)
        if len(raw) > INLINE_LIMIT or b"\0" in raw:
            return f"Referenced path {label}."
        text = raw.decode("utf-8")
    except (OSError, UnicodeError, ReadError):
        return f"Referenced path {label}."
    if reference.lines is not None:
        first, last = reference.lines
        text = "".join(text.splitlines(keepends=True)[first - 1:last])
        label += f" (lines {first}-{last})"
    return f"Referenced file {label}:\n{text}"


def _render_directory(workspace: Workspace, path: Path, label: str) -> str:
    entries = []
    size = 0
    try:
        children = sorted(path.iterdir())
    except OSError:
        return f"Referenced directory {label}."
    for child in children:
        if child.is_symlink() or _git_path(child):
            continue
        try:
            checked = workspace.resolve(str(child))
        except ReadError:
            continue
        name = json.dumps(child.name + ("/" if checked.is_dir() else ""), ensure_ascii=False)
        size += len(name.encode("utf-8")) + 1
        if size > INLINE_LIMIT:
            entries.append("[Directory listing shortened.]")
            break
        entries.append(name)
    return f"Referenced directory {label}:\n" + "\n".join(entries)


def _label(workspace: Workspace, path: Path) -> str:
    return path.relative_to(workspace.primary).as_posix() if path.is_relative_to(workspace.primary) else str(path)


def _git_path(path: Path) -> bool:
    return any(part.casefold() == ".git" for part in path.parts)
