"""Versioned append-only JSONL written by one run."""

import json
import os
from datetime import datetime, timezone
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO
from uuid import uuid4

LOG_VERSION = 1


class EventLog:
    """A private JSONL file and its single in-process writer."""

    def __init__(self, directory: Path, listeners: Sequence[Callable[[str, dict], None]] = ()):
        """Allocate an independent session ID without touching the filesystem.

        Each listener receives every event after it is written, which is how
        an interface shows a run without reaching into the loop.
        """
        self.session_id = uuid4().hex
        self.path = directory / f"{self.session_id}.jsonl"
        self._sequence = 0
        self._file: TextIO | None = None
        self._listeners = tuple(listeners)

    def __enter__(self) -> "EventLog":
        """Create the run's new file exclusively with owner-only permissions."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self._file = os.fdopen(fd, "w", encoding="utf-8")
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the log on completion or error without suppressing exceptions."""
        if self._file is not None:
            self._file.close()
            self._file = None

    def append(self, event: str, **data: object) -> None:
        """Flush one complete record and then advance the in-memory sequence."""
        if self._file is None:
            raise RuntimeError("Event log is not open")
        record = {
            "version": LOG_VERSION,
            "session_id": self.session_id,
            "sequence": self._sequence + 1,
            "event": event,
            "time": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        self._file.write(json.dumps(record, allow_nan=False) + "\n")
        self._file.flush()
        self._sequence += 1
        for listener in self._listeners:
            listener(event, data)
