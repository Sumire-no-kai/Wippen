"""Record the content identity an agent observed at a canonical workspace path."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class FileVersion:
    path: str
    sha256: str | None
    operation: str | None = None

    @classmethod
    def from_record(cls, data: object) -> "FileVersion":
        if not isinstance(data, dict):
            raise ValueError("Invalid tool file version.")
        path = data.get("path")
        if "sha256" not in data:
            raise ValueError("Invalid tool file version.")
        digest = data["sha256"]
        if (not isinstance(path, str) or "\0" in path or not Path(path).is_absolute()
                or (digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)))):
            raise ValueError("Invalid tool file version.")
        return cls(path, digest, data.get("operation"))


@dataclass(frozen=True)
class FileTracking:
    """Give one file operation a read-only view and a place to report an observation."""

    last_seen: Mapping[str, str | None]
    report: Callable[[FileVersion], None]
    capture: Callable[[str, int | None, Callable[[], bytes]], None] | None = None
