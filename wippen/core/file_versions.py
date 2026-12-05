"""Record the content identity an agent observed at a canonical workspace path."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class FileVersion:
    path: str
    sha256: str

    @classmethod
    def from_record(cls, data: object) -> "FileVersion":
        if not isinstance(data, dict):
            raise ValueError("Invalid tool file version.")
        path = data.get("path")
        digest = data.get("sha256")
        if (not isinstance(path, str) or "\0" in path or not Path(path).is_absolute()
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("Invalid tool file version.")
        return cls(path, digest)


@dataclass(frozen=True)
class FileTracking:
    """Give one file operation a read-only view and a place to report success."""

    last_seen: Mapping[str, str]
    report: Callable[[FileVersion], None]
