"""Names and local visibility markers for sessions in one log directory."""

import os
import re
from pathlib import Path

SESSION_ID = re.compile(r"[0-9a-f]{32}")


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
