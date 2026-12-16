"""Names and local visibility markers for sessions in one log directory."""

import os
import re
from pathlib import Path

SESSION_ID = re.compile(r"[0-9a-f]{32}")


def shorten(text: str, limit: int = 60) -> str:
    """One printable line for a dialog, cut with an ellipsis."""
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def project_label(identity: str | None) -> str:
    """Show a project by its work tree, with the home directory as `~`."""
    if not identity:
        return "unknown project"
    path = Path(identity)
    if path.name == ".git":
        path = path.parent
    home, text = str(Path.home()), str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def archive_marker(path: Path) -> Path:
    return path.parent / ".archived" / path.name


def is_archived(path: Path) -> bool:
    return os.path.lexists(archive_marker(path))


def deletion_marker(path: Path) -> Path:
    return path.parent / ".deleting" / path.name


def is_hidden(path: Path, session_id: str | None = None) -> bool:
    """An archive or deletion also hides other filenames for that same log ID."""
    if is_archived(path) or os.path.lexists(deletion_marker(path)):
        return True
    if session_id is not None and session_id != path.stem and SESSION_ID.fullmatch(session_id):
        canonical = path.with_name(f"{session_id}.jsonl")
        return is_archived(canonical) or os.path.lexists(deletion_marker(canonical))
    return False
