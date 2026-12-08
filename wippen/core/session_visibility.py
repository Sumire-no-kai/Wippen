"""Names and local visibility markers for sessions in one log directory."""

import re
from pathlib import Path

SESSION_ID = re.compile(r"[0-9a-f]{32}")


def archive_marker(path: Path) -> Path:
    return path.parent / ".archived" / path.name


def is_archived(path: Path) -> bool:
    return archive_marker(path).exists()
