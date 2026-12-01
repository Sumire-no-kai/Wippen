"""Versioned append-only JSONL, written by one process at a time."""

import fcntl
import json
import os
import shutil
from datetime import datetime, timezone
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from .attachments import AttachmentStore
from .cost import CostLedger, SessionCost

LOG_VERSION = 1


class LogUnavailable(Exception):
    """A session log cannot be written now; the message says why."""


def log_in_use(path: Path) -> bool:
    """Whether another process holds the session's lock."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def block_locations(event: str, data: dict) -> Iterator[tuple[dict, str, str]]:
    """Visit only specified Wippen fields; opaque provider JSON can use the same keys."""
    if event == "session.started" and "task_blocks" in data:
        yield data, "task_blocks", "task"
    elif event in {"user.message", "tool.finished"} and "content_blocks" in data:
        yield data, "content_blocks", "text"
    elif event == "tool.result_replaced":
        result = data["result"]
        if "content_blocks" in result:
            yield result, "content_blocks", "text"
    elif event == "context.compacted" and data.get("window") is not None:
        for message in data["window"]["messages"]:
            if message["role"] == "user" and "content_blocks" in message:
                yield message, "content_blocks", "text"
            elif message["role"] == "tool":
                for result in message["results"]:
                    if "content_blocks" in result:
                        yield result, "content_blocks", "text"


def delete_session(path: Path) -> None:
    """Remove a closed log under its writer lock, then discard its independent archive."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LogUnavailable("The session is open in another Wippen process.") from exc
        path.unlink()
        directory = path.with_suffix(".attachments")
        if directory.is_symlink():
            directory.unlink()
        elif directory.exists():
            shutil.rmtree(directory)
    finally:
        os.close(fd)


class EventLog:
    """A private JSONL file and its single in-process writer."""

    def __init__(self, directory: Path, listeners: Sequence[Callable[[str, dict], None]] = ()):
        """Allocate an independent session ID without touching the filesystem.

        Each listener receives every event after it is written, which is how
        an interface shows a run without reaching into the loop.
        """
        self.session_id = uuid4().hex
        self.path = directory / f"{self.session_id}.jsonl"
        self.version = LOG_VERSION
        self._costs = CostLedger()
        self._sequence = 0
        self._file: TextIO | None = None
        self._listeners = tuple(listeners)
        self._read_size: int | None = None

    @classmethod
    def reopen(
        cls, path: Path, session_id: str, sequence: int, read_size: int,
        listeners: Sequence[Callable[[str, dict], None]] = (), *, version: int | None = None,
        cost: SessionCost = SessionCost(),
    ) -> "EventLog":
        """Continue a session's own log after it was read up to `read_size` bytes."""
        log = cls(path.parent, listeners)
        log.session_id = session_id
        log.path = path
        log.version = version
        log._sequence = sequence
        log._read_size = read_size
        log._costs = CostLedger(total=cost)
        return log

    @property
    def attachments(self) -> AttachmentStore:
        return AttachmentStore(self.path)

    @property
    def sequence(self) -> int:
        return self._sequence

    def __enter__(self) -> "EventLog":
        """Open the log and hold its lock, so one session has one writer at a time.

        A new log is created exclusively with owner-only permissions. A
        reopened log must still end where it was read, or appending would
        follow records the reader never saw.
        """
        if self._read_size is None:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        else:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self._read_size is not None and os.fstat(fd).st_size != self._read_size:
                raise LogUnavailable("The session log changed after it was read.")
            if self.version is None:
                # Older callers only supply a byte boundary. Read the version while
                # holding the lock rather than appending a v1 record to a v2 session.
                with self.path.open("rb") as stream:
                    last = deque(stream, maxlen=1)
                self.version = json.loads(last[0])["version"] if last else LOG_VERSION
        except BlockingIOError as exc:
            os.close(fd)
            raise LogUnavailable("The session is open in another Wippen process.") from exc
        except BaseException:
            os.close(fd)
            raise
        self._file = os.fdopen(fd, "a", encoding="utf-8")
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the log on completion or error without suppressing exceptions."""
        if self._file is not None:
            self._file.close()
            self._file = None

    @property
    def cost(self) -> SessionCost:
        return self._costs.cost

    def append(self, event: str, **data: object) -> None:
        """Flush one complete record and then advance the in-memory sequence."""
        if self._file is None:
            raise RuntimeError("Event log is not open")
        version = 2 if next(block_locations(event, data), None) is not None else self.version
        now = datetime.now(timezone.utc)
        costs, charge = self._costs.advance(event, data, now)
        if charge is not None:
            data["cost"] = charge.record()
        record = {
            "version": version,
            "session_id": self.session_id,
            "sequence": self._sequence + 1,
            "event": event,
            "time": now.isoformat(),
            "data": data,
        }
        self._file.write(json.dumps(record, allow_nan=False) + "\n")
        self._file.flush()
        self._sequence += 1
        self.version = version
        self._costs = costs
        for listener in self._listeners:
            listener(event, data)
